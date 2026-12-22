from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from config import Settings
from db import count_applied_today, init_db, record_run, update_job
from mailer import send_summary_email
from .executor_agent import ExecutorAgent
from .qa_agent import QAAgent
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
        errors: int,
        rows: list[dict],
    ) -> Path:
        self.settings.reports_dir.mkdir(parents=True, exist_ok=True)
        report_path = self.settings.reports_dir / f"report_{run_date}.md"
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
            f"- Errors: {errors}",
            "",
            "## Processed Jobs",
            "| ID | Company | Role | Score | Status | QA Notes / Target |",
            "|---:|---|---|---:|---|---|",
        ]
        for r in rows:
            note = r.get("qa_notes") or r.get("hr_email") or r.get("url")
            lines.append(
                f"| {r['id']} | {r.get('company', '')} | {r.get('role', '')} | {r.get('score', '-')} | {r['status']} | {note} |"
            )
        report_path.write_text("\n".join(lines), encoding="utf-8")
        return report_path

    def run(self, *, dry_run: bool = False, discover_only: bool = False, limit: int | None = None) -> Path | None:
        init_db(self.settings.db_path)
        run_date = datetime.now().strftime("%Y-%m-%d")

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

        already_applied = count_applied_today(self.settings.db_path)
        cap = limit if limit is not None else max(0, self.settings.max_daily_applications - already_applied)
        pending = self.scout.fetch_pending(limit=cap)

        qa_approved = qa_rejected = applied_form = applied_email = needs_captcha = errors = 0
        processed_rows: list[dict] = []

        for job in pending:
            try:
                draft = self.tailor.draft(company=job.company, role=job.role, job_url=job.url)
                if not draft.should_apply or draft.match_score < 5:
                    update_job(
                        self.settings.db_path,
                        job.id,
                        status="SKIPPED",
                        match_score=draft.match_score,
                        error=draft.skip_reason or "Low match score",
                    )
                    processed_rows.append(
                        {"id": job.id, "company": job.company, "role": job.role, "url": job.url, "hr_email": job.hr_email, "score": draft.match_score, "status": "SKIPPED"}
                    )
                    continue

                qa_res = self.qa.review(
                    url=job.url,
                    company=job.company,
                    hr_email=job.hr_email,
                    draft=draft,
                    resume_text=self.tailor.resume_text,
                )

                if not qa_res.approved:
                    logger.info("QA flagged job %s (%s). Retrying once with feedback.", job.id, qa_res.errors)
                    draft = self.tailor.retry_with_feedback(
                        company=job.company,
                        role=job.role,
                        job_url=job.url,
                        draft=draft,
                        qa_errors=qa_res.errors,
                    )
                    qa_res = self.qa.review(
                        url=job.url,
                        company=job.company,
                        hr_email=job.hr_email,
                        draft=draft,
                        resume_text=self.tailor.resume_text,
                    )

                if not qa_res.approved:
                    qa_rejected += 1
                    notes = "; ".join(qa_res.errors)
                    update_job(
                        self.settings.db_path,
                        job.id,
                        status="QA_REJECTED",
                        match_score=draft.match_score,
                        qa_notes=notes,
                    )
                    processed_rows.append(
                        {"id": job.id, "company": job.company, "role": job.role, "url": job.url, "hr_email": job.hr_email, "score": draft.match_score, "status": "QA_REJECTED", "qa_notes": notes}
                    )
                    continue

                qa_approved += 1
                update_job(
                    self.settings.db_path,
                    job.id,
                    status="QA_APPROVED",
                    match_score=draft.match_score,
                    qa_notes="QA passed",
                )

                final_status = self.executor.execute(
                    job_id=job.id,
                    url=job.url,
                    hr_email=job.hr_email,
                    draft=draft,
                    dry_run=dry_run,
                )
                if final_status == "APPLIED_EMAIL":
                    applied_email += 1
                elif final_status == "APPLIED_FORM":
                    applied_form += 1
                elif final_status == "NEEDS_CAPTCHA":
                    needs_captcha += 1
                elif final_status == "ERROR":
                    errors += 1

                processed_rows.append(
                    {"id": job.id, "company": job.company, "role": job.role, "url": job.url, "hr_email": job.hr_email, "score": draft.match_score, "status": final_status}
                )
            except Exception as exc:
                errors += 1
                update_job(self.settings.db_path, job.id, status="ERROR", error=str(exc))
                processed_rows.append(
                    {"id": job.id, "company": job.company, "role": job.role, "url": job.url, "hr_email": job.hr_email, "score": "-", "status": "ERROR", "qa_notes": str(exc)}
                )
                logger.error("Manager failed on job %s: %s", job.id, exc)

        record_run(
            self.settings.db_path,
            run_date=run_date,
            found=found,
            applied_form=applied_form,
            applied_email=applied_email,
            qa_approved=qa_approved,
            qa_rejected=qa_rejected,
            needs_captcha=needs_captcha,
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
            errors=errors,
            rows=processed_rows,
        )
        if not dry_run:
            try:
                send_summary_email(
                    self.settings,
                    subject=f"[Auto-Apply {run_date}] Applied: {applied_email + applied_form} | Found: {found} | Errors: {errors}",
                    body=report_path.read_text(encoding="utf-8"),
                )
            except Exception as exc:
                logger.warning("Failed to send summary email: %s", exc)
        logger.info("Manager run complete. Report: %s", report_path)
        return report_path
