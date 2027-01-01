from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from agents.manager_agent import ManagerAgent
from config import Settings
from db import get_conn, init_db, update_job
from discover import ingest_vacancies
from discovery_providers import DiscoveredVacancy
from tailor import TailoredApplication


def _mock_mx() -> MagicMock:
    m = MagicMock()
    rec = MagicMock()
    rec.exchange = "aspmx.l.google.com."
    m.resolve.return_value = [rec]
    return m


def _make_settings(tmp: Path) -> Settings:
    resume = tmp / "Mann_Dangrechiya_Resume_2027.pdf"
    resume.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
    tracker = tmp / "tracker.xlsx"
    comp = tmp / "companies.xlsx"
    return Settings(
        gemini_api_key="test-key",
        gmail_address="test@example.com",
        gmail_app_password="",
        resume_pdf_path=resume,
        tracker_xlsx_path=tracker,
        companies_xlsx_path=comp,
        db_path=tmp / "state.db",
        proofs_dir=tmp / "proofs",
        reports_dir=tmp / "reports",
        exports_dir=tmp / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad"],
        max_daily_applications=25,
        auto_send_emails=False,
        auto_submit_forms=False,
        require_explicit_approval=True,
        applicant_name="Mann Dangrechiya",
        applicant_phone="+91 8866945433",
        applicant_email="manndangrechiya@gmail.com",
        github_url="https://github.com/MannDangrechiya",
        linkedin_url="https://linkedin.com/in/mann-dangrechiya-b00276254",
        portfolio_url="https://devportfolio.manndangrechiya.workers.dev",
        notice_period="Available from 1 January 2027",
        experience_years="1",
    )


def _draft() -> TailoredApplication:
    return TailoredApplication(
        match_score=9,
        should_apply=True,
        skip_reason="",
        application_message="Flutter developer with 1 year experience shipping production apps.",
        email_subject="Junior Flutter Developer - Mann Dangrechiya",
        email_body=(
            "Hi Hiring Team,\n\n"
            "I am a Flutter developer with 1 year of experience and available from 1 January 2027.\n\n"
            "- Built Flutter apps with Provider and Firebase\n"
            "- Integrated REST APIs and Git workflows\n"
            "- Published 6 pub.dev packages\n\n"
            "GitHub: https://github.com/MannDangrechiya\n"
            "Best regards,\nMann Dangrechiya"
        ),
    )


class TestAutoProgressionLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auto_prog_"))
        self.settings = _make_settings(self.tmp)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_automatic_progression_from_discovery_to_awaiting_approval(self) -> None:
        vac = DiscoveredVacancy(
            company="AhmFlutter Tech",
            title="Junior Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/ahmflutter/jobs/1",
            application_url="https://boards.greenhouse.io/ahmflutter/jobs/1",
            official_company_url="https://ahmflutter.in",
            career_page_url="https://boards.greenhouse.io/ahmflutter",
            company_domain="ahmflutter.in",
            ats_provider="greenhouse",
            ats_job_id="1",
            location="Ahmedabad, Gujarat, India",
            description="0-1 years Flutter, Dart, Firebase, REST API, Git.",
            hr_email="careers@ahmflutter.in",
            is_open=True,
            source_evidence="greenhouse_public_api:ahmflutter",
        )
        ingest_vacancies(self.settings.db_path, [vac])

        mgr = ManagerAgent(self.settings)
        with patch.object(mgr.scout, "discover", return_value=0), patch.object(
            mgr.tailor, "draft", return_value=_draft()
        ), patch.object(mgr.tailor, "retry_with_feedback", return_value=_draft()), patch(
            "agents.qa_agent.call_gemini_with_retry", return_value='{"is_factual": true, "issues": []}'
        ), patch(
            "agents.tailor_agent.extract_resume_text", return_value="Flutter Dart Firebase REST API Git 1 year"
        ), patch(
            "email_verifier.dns.resolver.Resolver", return_value=_mock_mx()
        ), patch("agents.manager_agent.check_bounces", return_value=[]), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send:
            mgr.tailor._resume_text = "Flutter Dart Firebase REST API Git 1 year"
            report = mgr.run(prepare_only=True)
            self.assertIsNotNone(report)
            # Re-run must not create duplicate approval requests
            mgr.run(prepare_only=True)

        mock_send.assert_not_called()
        with get_conn(self.settings.db_path) as conn:
            job = conn.execute("SELECT * FROM jobs").fetchone()
            reqs = conn.execute("SELECT * FROM approval_requests").fetchall()
        self.assertEqual(job["status"], "AWAITING_APPROVAL")
        self.assertTrue(Path(job["cover_letter_pdf_path"]).exists())
        self.assertIn("Available from 1 January 2027", job["application_answers_json"])
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["status"], "PENDING")
        self.assertEqual(reqs[0]["channel"], "EMAIL")

    def test_error_retry_resumes_and_respects_max_retry_limit(self) -> None:
        vac = DiscoveredVacancy(
            company="RetryCo",
            title="Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/retryco/jobs/2",
            application_url="https://boards.greenhouse.io/retryco/jobs/2",
            official_company_url="https://retryco.in",
            company_domain="retryco.in",
            location="Ahmedabad, Gujarat, India",
            description="0-2 years Flutter, Dart, Firebase.",
            hr_email="hr@retryco.in",
            is_open=True,
            source_evidence="mailto:https://retryco.in/careers",
        )
        ingest_vacancies(self.settings.db_path, [vac])

        mgr = ManagerAgent(self.settings)
        mgr.tailor._resume_text = "Flutter Dart Firebase 1 year"

        # 1st run fails -> status=ERROR, retry_count=1
        with patch.object(mgr.scout, "discover", return_value=0), patch.object(
            mgr.tailor, "draft", side_effect=RuntimeError("Transient parse glitch")
        ), patch("agents.manager_agent.check_bounces", return_value=[]):
            mgr.run(prepare_only=True)

        with get_conn(self.settings.db_path) as conn:
            j1 = conn.execute("SELECT id, status, retry_count FROM jobs").fetchone()
        self.assertEqual(j1["status"], "ERROR")
        self.assertEqual(j1["retry_count"], 1)

        # 2nd run succeeds -> automatically recovers ERROR -> AWAITING_APPROVAL
        with patch.object(mgr.scout, "discover", return_value=0), patch.object(
            mgr.tailor, "draft", return_value=_draft()
        ), patch.object(mgr.tailor, "retry_with_feedback", return_value=_draft()), patch(
            "agents.qa_agent.call_gemini_with_retry", return_value='{"is_factual": true, "issues": []}'
        ), patch(
            "email_verifier.dns.resolver.Resolver", return_value=_mock_mx()
        ), patch(
            "agents.manager_agent.check_bounces", return_value=[]
        ):
            mgr.run(prepare_only=True)

        with get_conn(self.settings.db_path) as conn:
            j2 = conn.execute("SELECT status FROM jobs WHERE id = ?", (j1["id"],)).fetchone()
        self.assertEqual(j2["status"], "AWAITING_APPROVAL")

        # Job with retry_count=3 is NOT retried endlessly
        update_job(self.settings.db_path, int(j1["id"]), status="ERROR", retry_count=3)
        pending = mgr.scout.fetch_pending(limit=10)
        self.assertEqual(len(pending), 0)

    def test_generic_email_without_form_routes_to_manual_review_never_applied(self) -> None:
        vac = DiscoveredVacancy(
            company="GenericCo",
            title="Flutter Developer",
            source="simplyhired_in",
            listing_url="https://www.simplyhired.co.in/job/abc123",
            application_url="https://www.simplyhired.co.in/job/abc123",
            official_company_url="https://genericco.in",
            company_domain="genericco.in",
            location="Ahmedabad, Gujarat, India",
            description="0-2 years Flutter, Dart.",
            hr_email="info@genericco.in",
            is_open=True,
        )
        ingest_vacancies(self.settings.db_path, [vac])

        mgr = ManagerAgent(self.settings)
        mgr.tailor._resume_text = "Flutter Dart 1 year"
        with patch.object(mgr.scout, "discover", return_value=0), patch.object(
            mgr.tailor, "draft", return_value=_draft()
        ), patch.object(mgr.tailor, "retry_with_feedback", return_value=_draft()), patch(
            "agents.qa_agent.call_gemini_with_retry", return_value='{"is_factual": true, "issues": []}'
        ), patch(
            "email_verifier.dns.resolver.Resolver", return_value=_mock_mx()
        ), patch(
            "agents.manager_agent.check_bounces", return_value=[]
        ):
            mgr.run(prepare_only=True)

        with get_conn(self.settings.db_path) as conn:
            job = conn.execute("SELECT status FROM jobs").fetchone()
            reqs = conn.execute("SELECT * FROM approval_requests").fetchall()
        self.assertEqual(job["status"], "MANUAL_REVIEW")
        self.assertEqual(len(reqs), 0)
