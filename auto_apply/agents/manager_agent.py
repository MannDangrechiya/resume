from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

from config import Settings
from dashboard import generate_dashboard
from db import IST, count_applied_today, count_invalid_emails, explain_discovery_run, export_manual_queues, init_db, is_low_value_listing, record_run, update_job
from discover import is_non_application_url, is_senior_role
from mailer import check_bounces, send_summary_email
from tailor import build_verified_application_answers, generate_cover_letter_pdf, generate_cover_letter_text
from .executor_agent import ExecutorAgent
from .qa_agent import QAAgent, is_generic_hr_email
from .scout_agent import ScoutAgent
from .tailor_agent import TailorAgent

logger = logging.getLogger(__name__)


class ManagerAgent:
    """Supervisor orchestrating Scout -> Tailor -> QA (with 1 retry) -> Executor -> Report."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.scout = ScoutAgent(settings)
        self.tailor = TailorAgent(settings)
        self.qa = QAAgent(settings)
        self.executor = ExecutorAgent(settings)

    def _write_report(
        self,
        *,
        run_date: str,
        dry_run: bool,
        found: int,
        qa_approved: int,
        qa_rejected: int,
        applied_form: int,
        applied_email: int,
        needs_captcha: int,
        manual_review: int,
        invalid_emails_total: int,
        bounces_detected: int,
        errors: int,
        manual_queue_csv: Path,
        manual_emails_csv: Path,
        rows: list[dict],
    ) -> Path:
        self.settings.reports_dir.mkdir(parents=True, exist_ok=True)
        prefix = "dry_run" if dry_run else "report"
        report_path = self.settings.reports_dir / f"{prefix}_{run_date}.md"
        lines = [
            f"# Daily Multi-Agent Auto-Apply Report ({run_date})",
            "",
            f"- Mode: {'DRY-RUN' if dry_run else 'LIVE'}",
            f"- Found: {found}",
            f"- QA Approved: {qa_approved}",
            f"- QA Rejected: {qa_rejected}",
            f"- Applied (Email): {applied_email}",
            f"- Applied (Form): {applied_form}",
            f"- Needs CAPTCHA: {needs_captcha}",
            f"- Manual Review: {manual_review}",
            f"- Invalid/Bounced Emails (DB): {invalid_emails_total}",
            f"- Bounces Detected This Run: {bounces_detected}",
            f"- Errors: {errors}",
            f"- Manual Queue CSV: {manual_queue_csv}",
            f"- Manual Review Emails CSV: {manual_emails_csv}",
            "",
            "## Processed Jobs",
            "| ID | Tier | Family | Company | Role | Tailor | Disc | Status | QA Notes / Target |",
            "|---:|---:|---|---|---|---:|---:|---|---|",
        ]
        for r in rows:
            note = r.get("qa_notes") or r.get("hr_email") or r.get("url")
            t_score = r.get("tailor_score")
            d_score = r.get("discovery_score")
            lines.append(
                f"| {r['id']} | {r.get('tier', 2)} | {r.get('family', 'flutter')} | {r.get('company', '')} | {r.get('role', '')} | {t_score if t_score is not None else '-'} | {d_score if d_score is not None else '-'} | {r['status']} | {note} |"
            )
        expl = explain_discovery_run(self.settings.db_path)
        if expl.get("providers"):
            lines.extend([
                "",
                "## Discovery Run Explanation",
                f"_{expl.get('note', '')}_",
                "",
                "| Provider | Outcome | Fetched | Already Known | Filtered | Inserted | Errors | Explanation |",
                "|---|---|---:|---:|---:|---:|---:|---|",
            ])
            for p in expl["providers"]:
                lines.append(
                    f"| {p['provider']} | {p['outcome']} | {p['fetched']} | {p['already_known']} | {p['filtered']} | {p['inserted']} | {p['errors']} | {p['zero_reason']} |"
                )
        report_path.write_text("\n".join(lines), encoding="utf-8")
        return report_path

    def run(self, *, dry_run: bool = False, discover_only: bool = False, prepare_only: bool = False, limit: int | None = None) -> Path | None:
        init_db(self.settings.db_path)
        run_date = datetime.now(IST).strftime("%Y-%m-%d")

        found = self.scout.discover()
        if discover_only:
            record_run(
                self.settings.db_path,
                run_date=run_date,
                found=found,
                applied_form=0,
                applied_email=0,
                qa_approved=0,
                qa_rejected=0,
                needs_captcha=0,
                errors=0,
            )
            logger.info("Discover-only finished. Found %d new jobs.", found)
            return None

        bounces = check_bounces(self.settings)
        already_applied = count_applied_today(self.settings.db_path)
        cap = limit if limit is not None else max(0, self.settings.max_daily_applications - already_applied)
        fetch_cap = max(cap * 5, 100) if cap > 0 else 0
        pending = self.scout.fetch_pending(limit=fetch_cap) if fetch_cap > 0 else []

        qa_approved = qa_rejected = applied_form = applied_email = needs_captcha = manual_review = errors = 0
        eligible_attempted = 0
        processed_rows: list[dict] = []

        from config import EXCLUDED_COMPANIES

        for job in pending:
            if eligible_attempted >= cap:
                break
            target_url = job.application_url or job.url
            try:
                if any(ex in (job.company or "").lower() for ex in EXCLUDED_COMPANIES):
                    reason = f"Excluded company by user preference: {job.company}"
                    update_job(self.settings.db_path, job.id, status="SKIPPED", error=reason)
                    processed_rows.append(
                        {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": target_url, "hr_email": job.hr_email, "score": "-", "status": "SKIPPED", "qa_notes": reason}
                    )
                    continue
                if is_low_value_listing(target_url, job.hr_email, job.source):
                    reason = "Low-value search listing or bare enterprise homepage without HR email"
                    update_job(self.settings.db_path, job.id, status="SKIPPED", error=reason)
                    processed_rows.append(
                        {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": target_url, "hr_email": job.hr_email, "score": "-", "status": "SKIPPED", "qa_notes": reason}
                    )
                    continue

                if is_senior_role(job.role) or job.experience_req in ("SENIOR", "2_PLUS_YEARS"):
                    reason = "Senior/Lead/Architect/2+ yr role excluded"
                    update_job(self.settings.db_path, job.id, status="SKIPPED", error=reason)
                    processed_rows.append(
                        {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": target_url, "hr_email": job.hr_email, "score": "-", "status": "SKIPPED", "qa_notes": reason}
                    )
                    continue

                url_block = is_non_application_url(target_url)
                if url_block and (not job.hr_email or is_generic_hr_email(job.hr_email)):
                    update_job(
                        self.settings.db_path,
                        job.id,
                        status="SKIPPED",
                        error=url_block,
                    )
                    processed_rows.append(
                        {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": target_url, "hr_email": job.hr_email, "score": "-", "status": "SKIPPED", "qa_notes": url_block}
                    )
                    continue

                effective_hr_email = (
                    ""
                    if (is_generic_hr_email(job.hr_email) and target_url.startswith(("http://", "https://")) and not url_block)
                    else job.hr_email
                )

                if job.verification_status == "VERIFIED_CLOSED":
                    reason = "Verified closed/expired listing excluded before preparation"
                    update_job(self.settings.db_path, job.id, status="SKIPPED", error=reason)
                    processed_rows.append(
                        {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": job.url, "hr_email": effective_hr_email, "score": "-", "status": "SKIPPED", "qa_notes": reason}
                    )
                    continue

                if job.match_category == "NOT_RELEVANT":
                    reason = "Verified non-Flutter / irrelevant job excluded before preparation"
                    update_job(self.settings.db_path, job.id, status="SKIPPED", error=reason)
                    processed_rows.append(
                        {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": job.url, "hr_email": effective_hr_email, "tailor_score": job.tailor_score, "discovery_score": job.discovery_score, "status": "SKIPPED", "qa_notes": reason}
                    )
                    continue

                # Configurable auto-processing policy gate. Tier-2 now includes
                # verified India-remote AND verified worldwide-remote roles.
                is_eligible_tier = int(job.priority_tier) in self.settings.auto_process_tiers
                is_eligible_remote = (
                    (
                        self.settings.auto_process_india_remote
                        or getattr(self.settings, "auto_process_worldwide_remote", True)
                    )
                    and str(job.india_remote_eligible or "").upper() == "YES"
                    and int(job.priority_tier) in (1, 2)
                )
                if not (is_eligible_tier or is_eligible_remote):
                    logger.info(
                        "Deferring job %s (%s, tier=%s, india_remote=%s) per auto-process policy",
                        job.id,
                        job.company,
                        job.priority_tier,
                        job.india_remote_eligible,
                    )
                    continue

                eligible_attempted += 1
                try:
                    draft = self.tailor.draft(
                        company=job.company,
                        role=job.role,
                        job_url=target_url,
                        job_snippet=job.jd_text,
                        job_id=job.id,
                    )
                except TypeError:
                    draft = self.tailor.draft(
                        company=job.company,
                        role=job.role,
                        job_url=target_url,
                        job_snippet=job.jd_text,
                    )
                if not draft.should_apply or draft.match_score < 5:
                    update_job(
                        self.settings.db_path,
                        job.id,
                        status="SKIPPED",
                        match_score=draft.match_score,
                        tailor_score=draft.match_score,
                        error=draft.skip_reason or "Low match score",
                    )
                    processed_rows.append(
                        {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": job.url, "hr_email": effective_hr_email, "tailor_score": draft.match_score, "discovery_score": job.discovery_score, "status": "SKIPPED"}
                    )
                    continue

                qa_res = self.qa.review(
                    url=target_url,
                    company=job.company,
                    hr_email=effective_hr_email,
                    draft=draft,
                    resume_text=self.tailor.resume_text,
                    role=job.role,
                    job_location=job.job_location,
                    ats_provider=job.ats_provider,
                    ats_job_id=job.ats_job_id,
                    email_evidence=job.email_evidence,
                    email_source_url=job.email_source_url,
                    manual_verified=(job.email_confidence == "MANUAL_VERIFIED"),
                )

                if not qa_res.approved and qa_res.severity != "HIGH":
                    logger.info("QA flagged job %s (%s). Retrying once with feedback.", job.id, qa_res.errors)
                    draft = self.tailor.retry_with_feedback(
                        company=job.company,
                        role=job.role,
                        job_url=target_url,
                        draft=draft,
                        qa_errors=qa_res.errors,
                    )
                    qa_res = self.qa.review(
                        url=target_url,
                        company=job.company,
                        hr_email=effective_hr_email,
                        draft=draft,
                        resume_text=self.tailor.resume_text,
                        role=job.role,
                        job_location=job.job_location,
                        ats_provider=job.ats_provider,
                        ats_job_id=job.ats_job_id,
                        email_evidence=job.email_evidence,
                        email_source_url=job.email_source_url,
                        manual_verified=(job.email_confidence == "MANUAL_VERIFIED"),
                    )

                if not qa_res.approved:
                    notes = "; ".join(qa_res.errors)
                    if qa_res.manual_review:
                        manual_review += 1
                        update_job(
                            self.settings.db_path,
                            job.id,
                            status="MANUAL_REVIEW",
                            match_score=draft.match_score,
                            tailor_score=draft.match_score,
                            pitch=f"Subject: {draft.email_subject}\n\n{draft.email_body}",
                            qa_notes=notes,
                            error=notes,
                        )
                        processed_rows.append(
                            {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": job.url, "hr_email": effective_hr_email, "tailor_score": draft.match_score, "discovery_score": job.discovery_score, "status": "MANUAL_REVIEW", "qa_notes": notes}
                        )
                        continue
                    qa_rejected += 1
                    update_job(
                        self.settings.db_path,
                        job.id,
                        status="QA_REJECTED",
                        match_score=draft.match_score,
                        tailor_score=draft.match_score,
                        qa_notes=notes,
                    )
                    processed_rows.append(
                        {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": job.url, "hr_email": effective_hr_email, "tailor_score": draft.match_score, "discovery_score": job.discovery_score, "status": "QA_REJECTED", "qa_notes": notes}
                    )
                    continue

                qa_approved += 1
                cover_letter_txt = generate_cover_letter_text(
                    self.settings, company=job.company, role=job.role, draft=draft
                )
                cover_pdf = generate_cover_letter_pdf(
                    cover_letter_txt,
                    self.settings.exports_dir / "cover_letters" / f"job_{job.id}.pdf",
                )
                answers_payload = dict(build_verified_application_answers(self.settings))
                if getattr(draft, "application_answers", None):
                    for k, v in draft.application_answers.items():
                        if k in answers_payload and v and str(v).strip().upper() != "UNKNOWN":
                            answers_payload[k] = str(v).strip()
                answers_json = json.dumps(answers_payload, sort_keys=True)
                prepared_ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")

                update_job(
                    self.settings.db_path,
                    job.id,
                    status="QA_APPROVED",
                    match_score=draft.match_score,
                    tailor_score=draft.match_score,
                    qa_notes="QA passed",
                    cover_letter_text=cover_letter_txt,
                    cover_letter_pdf_path=str(cover_pdf),
                    resume_path=str(self.settings.resume_pdf_path),
                    application_answers_json=answers_json,
                    prepared_at=prepared_ts,
                )

                final_status = self.executor.execute(
                    job_id=job.id,
                    url=target_url,
                    hr_email=effective_hr_email,
                    draft=draft,
                    dry_run=dry_run,
                    prepare_only=prepare_only,
                    cover_letter=cover_letter_txt,
                    answers_json=answers_json,
                )
                if dry_run and not prepare_only and final_status in ("APPLIED_EMAIL", "APPLIED_FORM"):
                    update_job(self.settings.db_path, job.id, status="DISCOVERED", qa_notes="Dry-run simulated")

                if final_status == "APPLIED_EMAIL":
                    applied_email += 1
                elif final_status == "APPLIED_FORM":
                    applied_form += 1
                elif final_status == "NEEDS_CAPTCHA":
                    needs_captcha += 1
                elif final_status in ("MANUAL_REVIEW", "AWAITING_APPROVAL"):
                    manual_review += 1
                elif final_status == "ERROR":
                    errors += 1

                processed_rows.append(
                    {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": job.url, "hr_email": effective_hr_email, "tailor_score": draft.match_score, "discovery_score": job.discovery_score, "status": final_status}
                )
            except Exception as exc:
                msg = str(exc)
                low = msg.lower()
                if any(k in low for k in ("429", "503", "resource_exhausted", "unavailable", "quota")):
                    logger.warning("Transient Gemini error on job %s; keeping DISCOVERED for retry: %s", job.id, msg[:120])
                    processed_rows.append(
                        {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": job.url, "hr_email": job.hr_email, "score": "-", "status": "RETRY_DEFERRED", "qa_notes": msg[:120]}
                    )
                    continue
                errors += 1
                err_ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
                update_job(
                    self.settings.db_path,
                    job.id,
                    status="ERROR",
                    error=msg,
                    retry_count=job.retry_count + 1,
                    last_error_at=err_ts,
                )
                processed_rows.append(
                    {"id": job.id, "tier": job.priority_tier, "family": job.role_family, "company": job.company, "role": job.role, "url": job.url, "hr_email": job.hr_email, "score": "-", "status": "ERROR", "qa_notes": msg}
                )
                logger.error("Manager failed on job %s: %s", job.id, exc)

        manual_queue_csv, manual_emails_csv = export_manual_queues(self.settings.db_path, self.settings.exports_dir)
        dashboard_path = generate_dashboard(
            db_path=self.settings.db_path,
            output_path=self.settings.exports_dir / "dashboard.html",
            proofs_dir=self.settings.proofs_dir,
        )
        invalid_emails_total = count_invalid_emails(self.settings.db_path)
        record_run(
            self.settings.db_path,
            run_date=run_date,
            found=found,
            applied_form=applied_form,
            applied_email=applied_email,
            qa_approved=qa_approved,
            qa_rejected=qa_rejected,
            needs_captcha=needs_captcha,
            manual_review=manual_review,
            errors=errors,
        )
        report_path = self._write_report(
            run_date=run_date,
            dry_run=dry_run,
            found=found,
            qa_approved=qa_approved,
            qa_rejected=qa_rejected,
            applied_form=applied_form,
            applied_email=applied_email,
            needs_captcha=needs_captcha,
            manual_review=manual_review,
            invalid_emails_total=invalid_emails_total,
            bounces_detected=len(bounces),
            errors=errors,
            manual_queue_csv=manual_queue_csv,
            manual_emails_csv=manual_emails_csv,
            rows=processed_rows,
        )
        if not dry_run and not prepare_only:
            try:
                send_summary_email(
                    self.settings,
                    subject=f"[Auto-Apply {run_date}] Applied: {applied_email + applied_form} | Found: {found} | Errors: {errors}",
                    body=report_path.read_text(encoding="utf-8"),
                    dashboard_path=dashboard_path,
                )
            except Exception as exc:
                logger.warning("Failed to send summary email: %s", exc)
        logger.info("Manager run complete. Report: %s | Dashboard: %s", report_path, dashboard_path)
        return report_path
