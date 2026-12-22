from __future__ import annotations

import logging

from config import Settings
from db import get_conn, is_domain_in_cooldown, is_low_value_listing, update_job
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

    def execute(
        self,
        *,
        job_id: int,
        url: str,
        hr_email: str,
        draft: TailoredApplication,
        dry_run: bool = False,
    ) -> str:
        if not self._is_qa_approved(job_id):
            raise PermissionError(f"Refusing execution: job {job_id} is not QA_APPROVED.")
        if is_low_value_listing(url, hr_email):
            update_job(self.settings.db_path, job_id, status="SKIPPED", error="Low-value search/homepage URL skipped")
            return "SKIPPED"

        if hr_email and self.settings.auto_send_emails:
            send_cold_email(
                self.settings,
                to_email=hr_email,
                subject=draft.email_subject,
                body=draft.email_body,
                dry_run=dry_run,
            )
            if not dry_run:
                update_job(
                    self.settings.db_path,
                    job_id,
                    status="APPLIED_EMAIL",
                    match_score=draft.match_score,
                    pitch=draft.email_body,
                )
            return "APPLIED_EMAIL"

        if url.startswith("http"):
            res = apply_via_form(
                self.settings,
                job_id=job_id,
                url=url,
                message=draft.application_message,
                dry_run=dry_run,
            )
            if res.status == "FALLBACK_EMAIL" and res.fallback_email:
                if is_domain_in_cooldown(self.settings.db_path, hr_email=res.fallback_email, days=30):
                    reason = f"30-day cooldown active for fallback email {res.fallback_email}"
                    update_job(
                        self.settings.db_path,
                        job_id,
                        status="MANUAL_REVIEW",
                        match_score=draft.match_score,
                        hr_email=res.fallback_email,
                        pitch=f"Subject: {draft.email_subject}\n\n{draft.email_body}",
                        error=reason,
                    )
                    return "MANUAL_REVIEW"
                if self.settings.auto_send_emails:
                    send_cold_email(
                        self.settings,
                        to_email=res.fallback_email,
                        subject=draft.email_subject,
                        body=draft.email_body,
                        dry_run=dry_run,
                    )
                    if not dry_run:
                        update_job(
                            self.settings.db_path,
                            job_id,
                            status="APPLIED_EMAIL",
                            match_score=draft.match_score,
                            hr_email=res.fallback_email,
                            pitch=draft.email_body,
                            error=res.error,
                        )
                    return "APPLIED_EMAIL"
                update_job(
                    self.settings.db_path,
                    job_id,
                    status="MANUAL_REVIEW",
                    match_score=draft.match_score,
                    hr_email=res.fallback_email,
                    pitch=f"Subject: {draft.email_subject}\n\n{draft.email_body}",
                    error=res.error,
                )
                return "MANUAL_REVIEW"

            final_form_status = res.status
            if res.status == "SKIPPED" and res.error_code in ("ERR_AUTH_WALL", "ERR_NO_FORM"):
                final_form_status = "MANUAL_REVIEW"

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
