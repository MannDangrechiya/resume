from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from agents.executor_agent import ExecutorAgent
from agents.qa_agent import QAAgent
from config import Settings
from dashboard import generate_dashboard
from db import (
    cancel_approval_request,
    decide_approval_request,
    get_conn,
    init_db,
    list_approval_requests,
    update_job,
)
from discover import ingest_vacancies
from discovery_providers import DiscoveredVacancy
from email_verifier import clear_dns_cache
from sync_gmail_applications import sync_gmail_events
from tailor import TailoredApplication


def _make_settings(tmp_dir: Path) -> Settings:
    pdf = tmp_dir / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 mock")
    return Settings(
        gemini_api_key="",
        gmail_address="sender@example.com",
        gmail_app_password="mock",
        resume_pdf_path=pdf,
        tracker_xlsx_path=tmp_dir / "none.xlsx",
        companies_xlsx_path=tmp_dir / "none2.xlsx",
        db_path=tmp_dir / "e2e_state.db",
        proofs_dir=tmp_dir / "proofs",
        reports_dir=tmp_dir / "reports",
        exports_dir=tmp_dir / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad"],
        max_daily_applications=10,
        auto_send_emails=True,
        auto_submit_forms=True,
        require_explicit_approval=True,
        applicant_name="Test User",
        applicant_phone="+91 9999999999",
        applicant_email="sender@example.com",
        github_url="https://github.com/test",
        linkedin_url="https://linkedin.com/in/test",
        portfolio_url="https://test.dev",
        notice_period="Immediate",
        experience_years="1",
    )


def _mock_mx() -> MagicMock:
    m = MagicMock()
    rec = MagicMock()
    rec.exchange = "aspmx.l.google.com."
    m.resolve.return_value = [rec]
    return m


class TestEndToEndPipeline(unittest.TestCase):
    def setUp(self) -> None:
        clear_dns_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.settings = _make_settings(self.tmp_dir)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        clear_dns_cache()
        self.tmp.cleanup()

    def test_full_pipeline_discover_verify_qa_approve_cancel_execute_sync_dashboard(self) -> None:
        # 1. Discovery + Verification + Deduplication + Matching
        vac = DiscoveredVacancy(
            company="AhmFlutter Labs",
            title="Junior Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/ahmflutter/jobs/101",
            application_url="https://boards.greenhouse.io/ahmflutter/jobs/101",
            official_company_url="https://ahmflutter.in",
            career_page_url="https://boards.greenhouse.io/ahmflutter",
            company_domain="ahmflutter.in",
            ats_provider="greenhouse",
            ats_job_id="101",
            location="Ahmedabad, Gujarat, India",
            description="0-1 years experience in Flutter, Dart, Provider, Firebase, REST API, Git.",
            hr_email="careers@ahmflutter.in",
            is_open=True,
            source_evidence="greenhouse_public_api:ahmflutter",
        )
        ing = ingest_vacancies(self.settings.db_path, [vac, vac])
        self.assertEqual(ing["inserted"], 1)
        self.assertEqual(ing["duplicates"], 1)
        self.assertEqual(ing["verified_active"], 1)

        with get_conn(self.settings.db_path) as conn:
            row = conn.execute("SELECT * FROM jobs LIMIT 1").fetchone()
        jid = int(row["id"])
        self.assertEqual(row["verification_status"], "VERIFIED_ACTIVE")
        self.assertEqual(row["match_category"], "HIGH_MATCH")

        # 2. QA verification (mocked MX, deterministic rules)
        draft = TailoredApplication(
            match_score=9,
            should_apply=True,
            skip_reason="",
            application_message="Flutter developer with 1 year experience shipping production apps.",
            email_subject="Junior Flutter Developer - Test User",
            email_body=(
                "Hi Hiring Team,\n\n"
                "I am a Flutter developer with 1 year of experience and available from 1 January 2027.\n\n"
                "- Built Flutter apps with Provider and Firebase\n"
                "- Integrated REST APIs and Git workflows\n"
                "- Published 6 pub.dev packages\n\n"
                "GitHub: https://github.com/test\n"
                "Best regards,\nTest User"
            ),
        )
        qa = QAAgent(self.settings)
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            qa_res = qa.review(
                url=row["url"],
                company=row["company"],
                hr_email=row["hr_email"],
                draft=draft,
                resume_text="Flutter developer 1 year experience Provider Firebase REST API Git",
                run_llm_audit=False,
            )
        self.assertTrue(qa_res.approved, qa_res.errors)
        update_job(self.settings.db_path, jid, status="QA_APPROVED")

        # 3. Executor queues AWAITING_APPROVAL (no email sent!)
        executor = ExecutorAgent(self.settings)
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send:
            st = executor.execute(
                job_id=jid,
                url=row["url"],
                hr_email=row["hr_email"],
                draft=draft,
                dry_run=False,
            )
        self.assertEqual(st, "AWAITING_APPROVAL")
        mock_send.assert_not_called()

        # 4. Cancellation works and prevents execution
        pending = list_approval_requests(self.settings.db_path, status="PENDING")
        self.assertEqual(len(pending), 1)
        self.assertTrue(cancel_approval_request(self.settings.db_path, pending[0]["id"], note="Testing cancel"))
        self.assertEqual(len(list_approval_requests(self.settings.db_path, status="CANCELLED")), 1)

        # 5. Re-queue, explicitly approve, then execute (still mocked SMTP — zero real email)
        update_job(self.settings.db_path, jid, status="QA_APPROVED")
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send:
            st2 = executor.execute(job_id=jid, url=row["url"], hr_email=row["hr_email"], draft=draft, dry_run=False)
        self.assertEqual(st2, "AWAITING_APPROVAL")
        new_req = list_approval_requests(self.settings.db_path, status="PENDING")[0]["id"]
        self.assertTrue(decide_approval_request(self.settings.db_path, new_req, approved=True, note="Approved"))

        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "agents.executor_agent.send_cold_email", return_value=True
        ) as mock_send:
            st3 = executor.execute(job_id=jid, url=row["url"], hr_email=row["hr_email"], draft=draft, dry_run=False)
        self.assertEqual(st3, "APPLIED_EMAIL")
        mock_send.assert_called_once()

        # 6. Gmail sync tracks interview invite idempotently
        gmail_msgs = [
            {
                "message_id": "<iv-1@ahmflutter.in>",
                "thread_id": "thr-1",
                "sender": "careers@ahmflutter.in",
                "subject": "Interview invitation - Junior Flutter Developer",
                "body": "We would like to schedule an interview next round.",
                "date": "2026-12-26",
            }
        ]
        s1 = sync_gmail_events(self.settings, messages=gmail_msgs, apply_changes=True)
        s2 = sync_gmail_events(self.settings, messages=gmail_msgs, apply_changes=True)
        self.assertEqual(s1["inserted"], 1)
        self.assertEqual(s1["updated_status"], 1)
        self.assertEqual(s2["duplicates"], 1)
        self.assertEqual(s2["inserted"], 0)

        with get_conn(self.settings.db_path) as conn:
            final_status = conn.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()["status"]
        self.assertEqual(final_status, "INTERVIEW")

        # 7. Dashboard renders real data cleanly
        out_html = self.settings.exports_dir / "dashboard.html"
        generate_dashboard(self.settings.db_path, out_html, self.settings.proofs_dir)
        html = out_html.read_text(encoding="utf-8")
        self.assertIn("AhmFlutter Labs", html)
        self.assertIn("INTERVIEW", html)


if __name__ == "__main__":
    unittest.main()
