from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import time

from config import Settings
from db import (
    _ist_now,
    compute_application_hash,
    create_approval_request,
    get_conn,
    is_approval_claimed_for_execution,
    is_domain_in_cooldown,
    is_job_approved,
    is_low_value_listing,
    mark_approval_executed,
    mark_approval_manual_review,
    record_application_event,
    update_job,
)
from email_verifier import CLASS_VERIFIED_RECRUITING, verify_email
from followup_scheduler import schedule_followup_draft
from form_applier import apply_via_form
from mailer import send_cold_email
from tailor import TailoredApplication

logger = logging.getLogger(__name__)


class ExecutorAgent:
    """Executes email/form submission ONLY for jobs with status='QA_APPROVED' or claimed AWAITING_APPROVAL."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _is_qa_approved(
        self,
        job_id: int,
        *,
        claimed_request_id: int | None = None,
        expected_hash: str = "",
    ) -> bool:
        with get_conn(self.settings.db_path) as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return False
        if row["status"] == "QA_APPROVED":
            return True
        if row["status"] == "AWAITING_APPROVAL":
            if claimed_request_id is not None:
                return is_approval_claimed_for_execution(
                    self.settings.db_path,
                    claimed_request_id,
                    job_id,
                    expected_hash=expected_hash,
                )
            return is_job_approved(self.settings.db_path, job_id)
        return False

    def _queue_for_approval(
        self,
        *,
        job_id: int,
        channel: str,
        target: str,
        draft: TailoredApplication,
        extra_db_kwargs: dict[str, object] | None = None,
        hr_email: str | None = None,
        cover_letter: str = "",
        answers_json: str = "",
        content_hash: str = "",
    ) -> str:
        subject = draft.email_subject if channel == "EMAIL" else ""
        preview = draft.email_body if channel == "EMAIL" else draft.application_message
        resume_str = str(self.settings.resume_pdf_path)
        req_id = create_approval_request(
            self.settings.db_path,
            job_id=job_id,
            channel=channel,
            target=target,
            subject=subject,
            preview_text=preview,
            note="Awaiting explicit user approval before real submission/send",
            content_hash=content_hash,
            resume_path=resume_str,
            cover_letter=cover_letter,
            answers_json=answers_json,
        )
        kwargs: dict[str, object] = {
            "status": "AWAITING_APPROVAL",
            "match_score": draft.match_score,
            "tailor_score": draft.match_score,
            "pitch": (f"Subject: {draft.email_subject}\n\n{draft.email_body}" if channel == "EMAIL" else draft.application_message),
            "qa_notes": f"Queued for explicit approval (request #{req_id})",
        }
        if hr_email is not None:
            kwargs["hr_email"] = hr_email
        if extra_db_kwargs:
            kwargs.update(extra_db_kwargs)
        update_job(self.settings.db_path, job_id, **kwargs)
        return "AWAITING_APPROVAL"

    def execute(
        self,
        *,
        job_id: int,
        url: str,
        hr_email: str,
        draft: TailoredApplication,
        dry_run: bool = False,
        approved: bool = False,
        prepare_only: bool = False,
        cover_letter: str = "",
        answers_json: str = "",
        claimed_request_id: int | None = None,
        expected_hash: str = "",
    ) -> str:
        if not self._is_qa_approved(job_id, claimed_request_id=claimed_request_id, expected_hash=expected_hash):
            raise PermissionError(f"Refusing execution: job {job_id} is not QA_APPROVED or claimed.")
        if is_low_value_listing(url, hr_email):
            update_job(self.settings.db_path, job_id, status="SKIPPED", error="Low-value search/homepage URL skipped")
            return "SKIPPED"

        resume_str = str(self.settings.resume_pdf_path)
        if hr_email and (self.settings.auto_send_emails or prepare_only or (not dry_run and self.settings.require_explicit_approval)):
            current_hash = compute_application_hash(
                channel="EMAIL",
                target=hr_email.strip().lower(),
                subject=draft.email_subject,
                preview_text=draft.email_body,
                cover_letter=cover_letter,
                resume_path=resume_str,
                answers_json=answers_json,
            )
            has_claimed = claimed_request_id is not None and is_approval_claimed_for_execution(
                self.settings.db_path, claimed_request_id, job_id, expected_hash=current_hash
            )
            has_approval = has_claimed or approved or is_job_approved(self.settings.db_path, job_id, expected_hash=current_hash)
            needs_approval = prepare_only or ((not dry_run) and self.settings.require_explicit_approval and (not has_approval)) or (not self.settings.auto_send_emails and not dry_run)
            # 1. Verify email & cooldown BEFORE creating any approval request or sending.
            # Approval alone must NEVER override failed verification/QA.
            with get_conn(self.settings.db_path) as conn:
                prov_row = conn.execute(
                    "SELECT email_source_url, email_evidence, email_confidence FROM jobs WHERE id = ?",
                    (int(job_id),),
                ).fetchone()
            stored_src = str(prov_row["email_source_url"] or "") if prov_row else ""
            stored_ev = str(prov_row["email_evidence"] or "") if prov_row else ""
            stored_conf = str(prov_row["email_confidence"] or "") if prov_row else ""
            is_manual_verified = stored_conf.strip().upper() == "MANUAL_VERIFIED"
            verification = verify_email(
                hr_email,
                source_url=stored_src or url or "",
                evidence=stored_ev,
                db_path=self.settings.db_path,
                check_mx=True,
                manual_verified=is_manual_verified,
            )
            if verification.classification != CLASS_VERIFIED_RECRUITING or not verification.send_allowed:
                reason = f"Blocked by central email verifier ({verification.classification}, mx={verification.mx_status}): {verification.error}"
                update_job(
                    self.settings.db_path,
                    job_id,
                    status="MANUAL_REVIEW",
                    match_score=draft.match_score,
                    tailor_score=draft.match_score,
                    pitch=f"Subject: {draft.email_subject}\n\n{draft.email_body}",
                    error=reason,
                    **verification.to_db_kwargs(),
                )
                return "MANUAL_REVIEW"
            if is_domain_in_cooldown(self.settings.db_path, hr_email=verification.email, days=30):
                reason = f"30-day cooldown active for {verification.email}"
                update_job(
                    self.settings.db_path,
                    job_id,
                    status="MANUAL_REVIEW",
                    match_score=draft.match_score,
                    tailor_score=draft.match_score,
                    pitch=f"Subject: {draft.email_subject}\n\n{draft.email_body}",
                    error=reason,
                    **verification.to_db_kwargs(),
                )
                return "MANUAL_REVIEW"
            # 2. Only verified, QA-passed emails may enter AWAITING_APPROVAL
            if needs_approval:
                return self._queue_for_approval(
                    job_id=job_id,
                    channel="EMAIL",
                    target=verification.email,
                    draft=draft,
                    extra_db_kwargs=verification.to_db_kwargs(),
                    cover_letter=cover_letter,
                    answers_json=answers_json,
                    content_hash=current_hash,
                )
            # 3. Explicitly approved (or dry-run) -> execute via central send gate
            try:
                send_cold_email(
                    self.settings,
                    to_email=verification.email,
                    subject=draft.email_subject,
                    body=draft.email_body,
                    source_url=stored_src or url or "",
                    evidence=stored_ev,
                    dry_run=dry_run,
                    manual_verified=is_manual_verified,
                )
            except Exception as exc:
                if claimed_request_id is not None and not dry_run:
                    mark_approval_manual_review(
                        self.settings.db_path,
                        claimed_request_id,
                        job_id,
                        reason=f"SMTP send failed or uncertain: {exc}",
                    )
                    return "MANUAL_REVIEW"
                raise
            if not dry_run:
                mark_approval_executed(self.settings.db_path, job_id, request_id=claimed_request_id)
                applied_ts = _ist_now()
                update_job(
                    self.settings.db_path,
                    job_id,
                    status="APPLIED_EMAIL",
                    match_score=draft.match_score,
                    tailor_score=draft.match_score,
                    pitch=draft.email_body,
                    **verification.to_db_kwargs(),
                )
                record_application_event(
                    self.settings.db_path,
                    job_id=job_id,
                    event_type="SYSTEM_EMAIL_SEND_CONFIRMED",
                    channel="EMAIL",
                    target=verification.email,
                    approval_request_id=claimed_request_id,
                    content_hash=current_hash,
                    applied_at=applied_ts,
                    evidence=f"smtp_ssl_accepted; recipient={verification.email}; request_id={claimed_request_id or ''}",
                )
                schedule_followup_draft(
                    self.settings.db_path,
                    job_id,
                    candidate_name=self.settings.applicant_name,
                )
            return "APPLIED_EMAIL"

        if url.startswith("http"):
            form_hash = compute_application_hash(
                channel="FORM",
                target=url.strip(),
                subject="",
                preview_text=draft.application_message,
                cover_letter=cover_letter,
                resume_path=resume_str,
                answers_json=answers_json,
            )
            has_claimed_form = claimed_request_id is not None and is_approval_claimed_for_execution(
                self.settings.db_path, claimed_request_id, job_id, expected_hash=form_hash
            )
            has_form_approval = has_claimed_form or approved or is_job_approved(self.settings.db_path, job_id, expected_hash=form_hash)
            needs_approval = prepare_only or ((not dry_run) and self.settings.require_explicit_approval and (not has_form_approval)) or (not self.settings.auto_submit_forms and not dry_run)
            # Never submit a real form without explicit approval: preview safely when needs_approval=True
            res = apply_via_form(
                self.settings,
                job_id=job_id,
                url=url,
                message=draft.application_message,
                dry_run=dry_run or needs_approval or prepare_only,
            )
            if res.status == "FALLBACK_EMAIL" and res.fallback_email:
                # 1. Verify fallback email BEFORE creating any approval request or sending.
                fb_check = verify_email(
                    res.fallback_email,
                    source_url=url,
                    evidence="form_fallback_visible_dom",
                    db_path=self.settings.db_path,
                    check_mx=True,
                )
                if fb_check.classification != CLASS_VERIFIED_RECRUITING or not fb_check.send_allowed:
                    reason = (
                        f"Fallback email blocked by central QA gate ({fb_check.classification}, "
                        f"mx={fb_check.mx_status}): {fb_check.error}"
                    )
                    update_job(
                        self.settings.db_path,
                        job_id,
                        status="MANUAL_REVIEW",
                        match_score=draft.match_score,
                        tailor_score=draft.match_score,
                        hr_email=fb_check.email,
                        pitch=f"Subject: {draft.email_subject}\n\n{draft.email_body}",
                        error=reason,
                        **fb_check.to_db_kwargs(),
                    )
                    return "MANUAL_REVIEW"
                if is_domain_in_cooldown(self.settings.db_path, hr_email=fb_check.email, days=30):
                    reason = f"30-day cooldown active for fallback email {fb_check.email}"
                    update_job(
                        self.settings.db_path,
                        job_id,
                        status="MANUAL_REVIEW",
                        match_score=draft.match_score,
                        tailor_score=draft.match_score,
                        hr_email=fb_check.email,
                        pitch=f"Subject: {draft.email_subject}\n\n{draft.email_body}",
                        error=reason,
                        **fb_check.to_db_kwargs(),
                    )
                    return "MANUAL_REVIEW"
                if self.settings.auto_send_emails or prepare_only or (not dry_run and self.settings.require_explicit_approval):
                    fb_hash = compute_application_hash(
                        channel="EMAIL",
                        target=fb_check.email,
                        subject=draft.email_subject,
                        preview_text=draft.email_body,
                        cover_letter=cover_letter,
                        resume_path=resume_str,
                        answers_json=answers_json,
                    )
                    has_fb_approval = approved or is_job_approved(self.settings.db_path, job_id, expected_hash=fb_hash)
                    needs_fb_approval = prepare_only or ((not dry_run) and self.settings.require_explicit_approval and (not has_fb_approval)) or (not self.settings.auto_send_emails and not dry_run)
                    # 2. Verified fallback email must still pass explicit approval gate before sending
                    if needs_fb_approval:
                        return self._queue_for_approval(
                            job_id=job_id,
                            channel="EMAIL",
                            target=fb_check.email,
                            draft=draft,
                            hr_email=fb_check.email,
                            extra_db_kwargs=fb_check.to_db_kwargs(),
                            cover_letter=cover_letter,
                            answers_json=answers_json,
                            content_hash=fb_hash,
                        )
                    send_cold_email(
                        self.settings,
                        to_email=fb_check.email,
                        subject=draft.email_subject,
                        body=draft.email_body,
                        source_url=url,
                        evidence="form_fallback_visible_dom",
                        dry_run=dry_run,
                    )
                    if not dry_run:
                        mark_approval_executed(self.settings.db_path, job_id, request_id=claimed_request_id)
                        fb_applied_ts = _ist_now()
                        update_job(
                            self.settings.db_path,
                            job_id,
                            status="APPLIED_EMAIL",
                            match_score=draft.match_score,
                            tailor_score=draft.match_score,
                            hr_email=fb_check.email,
                            pitch=draft.email_body,
                            error=res.error,
                            **fb_check.to_db_kwargs(),
                        )
                        record_application_event(
                            self.settings.db_path,
                            job_id=job_id,
                            event_type="SYSTEM_EMAIL_SEND_CONFIRMED",
                            channel="EMAIL",
                            target=fb_check.email,
                            approval_request_id=claimed_request_id,
                            content_hash=fb_hash,
                            applied_at=fb_applied_ts,
                            evidence=f"smtp_ssl_accepted; recipient={fb_check.email}; request_id={claimed_request_id or ''}",
                        )
                        schedule_followup_draft(
                            self.settings.db_path,
                            job_id,
                            candidate_name=self.settings.applicant_name,
                        )
                    return "APPLIED_EMAIL"
                update_job(
                    self.settings.db_path,
                    job_id,
                    status="MANUAL_REVIEW",
                    match_score=draft.match_score,
                    tailor_score=draft.match_score,
                    hr_email=fb_check.email,
                    pitch=f"Subject: {draft.email_subject}\n\n{draft.email_body}",
                    error=res.error,
                    **fb_check.to_db_kwargs(),
                )
                return "MANUAL_REVIEW"

            if needs_approval and res.status == "APPLIED_FORM":
                return self._queue_for_approval(
                    job_id=job_id,
                    channel="FORM",
                    target=url,
                    draft=draft,
                    cover_letter=cover_letter,
                    answers_json=answers_json,
                    content_hash=form_hash,
                )

            final_form_status = res.status
            if res.status == "SKIPPED" and res.error_code in ("ERR_AUTH_WALL", "ERR_NO_FORM", "ERR_UNCERTAIN_SUBMISSION", "ERR_TIMEOUT"):
                final_form_status = "MANUAL_REVIEW"

            if not dry_run and final_form_status == "APPLIED_FORM":
                mark_approval_executed(self.settings.db_path, job_id, request_id=claimed_request_id)
                record_application_event(
                    self.settings.db_path,
                    job_id=job_id,
                    event_type="SYSTEM_FORM_SUBMISSION_CONFIRMED",
                    channel="FORM",
                    target=url,
                    approval_request_id=claimed_request_id,
                    content_hash=form_hash,
                    applied_at=_ist_now(),
                    evidence=f"playwright_confirmation_matched; target={url}; request_id={claimed_request_id or ''}",
                )
                schedule_followup_draft(
                    self.settings.db_path,
                    job_id,
                    candidate_name=self.settings.applicant_name,
                )
            elif not dry_run and claimed_request_id is not None:
                mark_approval_manual_review(
                    self.settings.db_path,
                    claimed_request_id,
                    job_id,
                    reason=res.error or f"Uncertain/non-confirmed form outcome ({final_form_status})",
                )
                final_form_status = "MANUAL_REVIEW"
            if not (dry_run and final_form_status == "APPLIED_FORM"):
                update_job(
                    self.settings.db_path,
                    job_id,
                    status=final_form_status,
                    match_score=draft.match_score,
                    tailor_score=draft.match_score,
                    pitch=draft.application_message,
                    error=res.error,
                )
            return final_form_status

        update_job(self.settings.db_path, job_id, status="SKIPPED", error="No valid URL or HR email")
        return "SKIPPED"

    _NON_TRANSIENT_EXCEPTIONS = (PermissionError, ValueError, TypeError, KeyError)

    def execute_with_retry(
        self,
        *,
        job_id: int,
        url: str,
        hr_email: str,
        draft: TailoredApplication,
        dry_run: bool = False,
        approved: bool = False,
        prepare_only: bool = False,
        cover_letter: str = "",
        answers_json: str = "",
        max_retries: int = 3,
        base_delay: float = 0.5,
        timeout_sec: float = 30.0,
    ) -> str:
        """Execute a single job submission with timeout enforcement and exponential backoff."""
        attempts = max(0, max_retries) + 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            pool = ThreadPoolExecutor(max_workers=1)
            future = pool.submit(
                self.execute,
                job_id=job_id,
                url=url,
                hr_email=hr_email,
                draft=draft,
                dry_run=dry_run,
                approved=approved,
                prepare_only=prepare_only,
                cover_letter=cover_letter,
                answers_json=answers_json,
            )
            try:
                return future.result(timeout=timeout_sec)
            except self._NON_TRANSIENT_EXCEPTIONS:
                raise
            except Exception as exc:
                if isinstance(exc, TimeoutError):
                    future.cancel()
                last_exc = exc
                if attempt >= attempts - 1:
                    raise
                delay = base_delay * (2**attempt)
                logger.warning(
                    "Execution attempt %d/%d failed for job_id=%s (%s); retrying in %.2fs",
                    attempt + 1,
                    attempts,
                    job_id,
                    exc,
                    delay,
                )
                if delay > 0:
                    time.sleep(delay)
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        assert last_exc is not None
        raise last_exc

    def execute_batch(
        self,
        items: list[dict],
        *,
        dry_run: bool = False,
        max_workers: int = 10,
        timeout_sec: float = 30.0,
    ) -> list[dict]:
        """Execute independent job submissions in parallel while preserving approval gates and dry-run safety."""
        if not items:
            return []

        worker_count = max(1, min(max_workers, len(items)))
        results: list[dict | None] = [None] * len(items)

        def _run_item(item: dict) -> dict:
            job_id = item["job_id"]
            effective_dry_run = dry_run or bool(item.get("dry_run", False))
            status = self.execute_with_retry(
                job_id=job_id,
                url=str(item.get("url", "")),
                hr_email=str(item.get("hr_email", "")),
                draft=item["draft"],
                dry_run=effective_dry_run,
                approved=bool(item.get("approved", False)),
                prepare_only=bool(item.get("prepare_only", False)),
                cover_letter=str(item.get("cover_letter", "")),
                answers_json=str(item.get("answers_json", "")),
                max_retries=int(item.get("max_retries", 3)),
                base_delay=float(item.get("base_delay", 0.5)),
                timeout_sec=float(item.get("timeout_sec", timeout_sec)),
            )
            return {
                "job_id": job_id,
                "status": status,
                "ok": True,
                "error": None,
            }

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [(idx, item.get("job_id"), pool.submit(_run_item, item)) for idx, item in enumerate(items)]
            for idx, job_id, future in futures:
                try:
                    results[idx] = future.result()
                except Exception as exc:
                    logger.warning("Batch execution failed for job_id=%s: %s", job_id, exc)
                    results[idx] = {
                        "job_id": job_id,
                        "status": "ERROR",
                        "ok": False,
                        "error": str(exc),
                    }

        return [res for res in results if res is not None]
