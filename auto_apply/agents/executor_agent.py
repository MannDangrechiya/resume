from __future__ import annotations

import logging

from config import Settings
from db import (
    create_approval_request,
    get_conn,
    is_domain_in_cooldown,
    is_job_approved,
    is_low_value_listing,
    mark_approval_executed,
    update_job,
)
from email_verifier import CLASS_VERIFIED_RECRUITING, verify_email
from form_applier import apply_via_form
from mailer import send_cold_email
from tailor import TailoredApplication

logger = logging.getLogger(__name__)


class ExecutorAgent:
    """Executes email/form submission ONLY for jobs with status='QA_APPROVED'."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _is_qa_approved(self, job_id: int) -> bool:
        with get_conn(self.settings.db_path) as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return row is not None and row["status"] == "QA_APPROVED"

    def _queue_for_approval(
        self,
        *,
        job_id: int,
        channel: str,
        target: str,
        draft: TailoredApplication,
        extra_db_kwargs: dict[str, object] | None = None,
        hr_email: str | None = None,
    ) -> str:
        req_id = create_approval_request(
            self.settings.db_path,
            job_id=job_id,
            channel=channel,
            target=target,
            subject=draft.email_subject if channel == "EMAIL" else "",
            preview_text=draft.email_body if channel == "EMAIL" else draft.application_message,
            note="Awaiting explicit user approval before real submission/send",
        )
        kwargs: dict[str, object] = {
            "status": "AWAITING_APPROVAL",
            "match_score": draft.match_score,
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
    ) -> str:
        if not self._is_qa_approved(job_id):
            raise PermissionError(f"Refusing execution: job {job_id} is not QA_APPROVED.")
        if is_low_value_listing(url, hr_email):
            update_job(self.settings.db_path, job_id, status="SKIPPED", error="Low-value search/homepage URL skipped")
            return "SKIPPED"

        has_approval = approved or is_job_approved(self.settings.db_path, job_id)
        needs_approval = (not dry_run) and self.settings.require_explicit_approval and (not has_approval)

        if hr_email and self.settings.auto_send_emails:
            # 1. Verify email & cooldown BEFORE creating any approval request or sending.
            # Approval alone must NEVER override failed verification/QA.
            verification = verify_email(
                hr_email,
                source_url=url or "",
                evidence="qa_approved_job",
                db_path=self.settings.db_path,
                check_mx=True,
            )
            if verification.classification != CLASS_VERIFIED_RECRUITING or not verification.send_allowed:
                reason = f"Blocked by central email verifier ({verification.classification}, mx={verification.mx_status}): {verification.error}"
                update_job(
                    self.settings.db_path,
                    job_id,
                    status="MANUAL_REVIEW",
                    match_score=draft.match_score,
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
                )
            # 3. Explicitly approved (or dry-run) -> execute via central send gate
            send_cold_email(
                self.settings,
                to_email=verification.email,
                subject=draft.email_subject,
                body=draft.email_body,
                source_url=url or "",
                evidence="qa_approved_job",
                dry_run=dry_run,
            )
            if not dry_run:
                mark_approval_executed(self.settings.db_path, job_id)
                update_job(
                    self.settings.db_path,
                    job_id,
                    status="APPLIED_EMAIL",
                    match_score=draft.match_score,
                    pitch=draft.email_body,
                    **verification.to_db_kwargs(),
                )
            return "APPLIED_EMAIL"

        if url.startswith("http"):
            # Never submit a real form without explicit approval: preview safely when needs_approval=True
            res = apply_via_form(
                self.settings,
                job_id=job_id,
                url=url,
                message=draft.application_message,
                dry_run=dry_run or needs_approval,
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
                        hr_email=fb_check.email,
                        pitch=f"Subject: {draft.email_subject}\n\n{draft.email_body}",
                        error=reason,
                        **fb_check.to_db_kwargs(),
                    )
                    return "MANUAL_REVIEW"
                if self.settings.auto_send_emails:
                    # 2. Verified fallback email must still pass explicit approval gate before sending
                    if needs_approval:
                        return self._queue_for_approval(
                            job_id=job_id,
                            channel="EMAIL",
                            target=fb_check.email,
                            draft=draft,
                            hr_email=fb_check.email,
                            extra_db_kwargs=fb_check.to_db_kwargs(),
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
                        mark_approval_executed(self.settings.db_path, job_id)
                        update_job(
                            self.settings.db_path,
                            job_id,
                            status="APPLIED_EMAIL",
                            match_score=draft.match_score,
                            hr_email=fb_check.email,
                            pitch=draft.email_body,
                            error=res.error,
                            **fb_check.to_db_kwargs(),
                        )
                    return "APPLIED_EMAIL"
                update_job(
                    self.settings.db_path,
                    job_id,
                    status="MANUAL_REVIEW",
                    match_score=draft.match_score,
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
                )

            final_form_status = res.status
            if res.status == "SKIPPED" and res.error_code in ("ERR_AUTH_WALL", "ERR_NO_FORM"):
                final_form_status = "MANUAL_REVIEW"

            if not dry_run and final_form_status == "APPLIED_FORM":
                mark_approval_executed(self.settings.db_path, job_id)
            if not (dry_run and final_form_status == "APPLIED_FORM"):
                update_job(
                    self.settings.db_path,
                    job_id,
                    status=final_form_status,
                    match_score=draft.match_score,
                    pitch=draft.application_message,
                    error=res.error,
                )
            return final_form_status

        update_job(self.settings.db_path, job_id, status="SKIPPED", error="No valid URL or HR email")
        return "SKIPPED"
