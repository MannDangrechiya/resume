from __future__ import annotations

import logging

from config import Settings
from db import get_conn, update_job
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

        if hr_email and self.settings.auto_send_emails:
            send_cold_email(
                self.settings,
                to_email=hr_email,
                subject=draft.email_subject,
                body=draft.email_body,
                dry_run=dry_run,
            )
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
            update_job(
                self.settings.db_path,
                job_id,
                status=res.status,
                match_score=draft.match_score,
                pitch=draft.application_message,
                error=res.error,
            )
            return res.status

        update_job(self.settings.db_path, job_id, status="SKIPPED", error="No valid URL or HR email")
        return "SKIPPED"
