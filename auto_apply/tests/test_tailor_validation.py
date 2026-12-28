from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from config import Settings
from tailor import TailoredApplication, fallback_email_subject, tailor_job


def _make_settings(tmp_dir: Path) -> Settings:
    pdf = tmp_dir / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 mock")
    return Settings(
        gemini_api_key="test-key",
        gmail_address="sender@example.com",
        gmail_app_password="mock-password",
        resume_pdf_path=pdf,
        tracker_xlsx_path=tmp_dir / "missing_tracker.xlsx",
        companies_xlsx_path=tmp_dir / "missing_companies.xlsx",
        db_path=tmp_dir / "test_state.db",
        proofs_dir=tmp_dir / "proofs",
        reports_dir=tmp_dir / "reports",
        exports_dir=tmp_dir / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad"],
        max_daily_applications=10,
        auto_send_emails=True,
        auto_submit_forms=True,
        require_explicit_approval=True,
        applicant_name="Dipak Test",
        applicant_phone="+91 9999999999",
        applicant_email="sender@example.com",
        github_url="https://github.com/test",
        linkedin_url="https://linkedin.com/in/test",
        portfolio_url="https://test.dev",
        notice_period="Immediate",
        experience_years="1",
    )


class TestTailorValidation(unittest.TestCase):
    def test_tailored_application_validates_when_email_subject_omitted(self) -> None:
        draft = TailoredApplication(
            match_score=8,
            should_apply=True,
            application_message="Experienced Flutter developer available from 1 January 2027.",
            email_body="Hi Hiring Team,\n\nLooking forward to connecting.",
        )
        self.assertEqual(draft.email_subject, "")

    def test_tailored_application_validates_when_email_subject_none(self) -> None:
        draft = TailoredApplication(
            match_score=8,
            should_apply=True,
            application_message="Experienced Flutter developer available from 1 January 2027.",
            email_subject=None,  # type: ignore[arg-type]
            email_body="Hi Hiring Team,\n\nLooking forward to connecting.",
        )
        self.assertEqual(draft.email_subject, "")

    def test_tailored_application_synthesizes_fallback_from_application_answers(self) -> None:
        draft = TailoredApplication(
            match_score=8,
            should_apply=True,
            application_message="Experienced Flutter developer available from 1 January 2027.",
            email_body="Hi Hiring Team,\n\nLooking forward to connecting.",
            application_answers={
                "role": "Fresher Flutter Developer",
                "applicant_name": "Dipak Test",
            },
        )
        self.assertEqual(
            draft.email_subject,
            "Application for Fresher Flutter Developer - Dipak Test",
        )

    def test_fallback_email_subject_helper(self) -> None:
        self.assertEqual(
            fallback_email_subject("Fresher Flutter Developer", "Dipak Test"),
            "Application for Fresher Flutter Developer - Dipak Test",
        )
        self.assertEqual(
            fallback_email_subject("Flutter Developer", ""),
            "Application for Flutter Developer",
        )
        self.assertEqual(
            fallback_email_subject("", "Dipak Test"),
            "Job Application - Dipak Test",
        )

    def test_tailor_job_synthesizes_fallback_when_gemini_omits_email_subject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = _make_settings(Path(tmp))
            gemini_payload = {
                "match_score": 8,
                "should_apply": True,
                "skip_reason": "",
                "application_message": "Available from 1 January 2027.",
                "email_body": "Hi KBA Systems Team,\n\n- Built Flutter apps\n\nBest regards,\nDipak Test",
            }
            with (
                patch("tailor.genai.Client"),
                patch("tailor.call_gemini_with_retry", return_value=json.dumps(gemini_payload)),
                self.assertLogs("tailor", level="WARNING") as logs,
            ):
                draft = tailor_job(
                    settings,
                    resume_text="Flutter Developer resume",
                    company="KBA Systems",
                    role="Fresher Flutter Developer",
                    job_url="https://example.com/jobs/5038",
                )

            self.assertEqual(
                draft.email_subject,
                "Application for Fresher Flutter Developer - Dipak Test",
            )
            self.assertTrue(any("omitted email_subject" in msg for msg in logs.output))

    def test_tailor_job_preserves_non_empty_email_subject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = _make_settings(Path(tmp))
            gemini_payload = {
                "match_score": 9,
                "should_apply": True,
                "skip_reason": "",
                "application_message": "Available from 1 January 2027.",
                "email_subject": "Fresher Flutter Developer Application - Dipak Test",
                "email_body": "Hi KBA Systems Team,\n\n- Built Flutter apps\n\nBest regards,\nDipak Test",
            }
            with (
                patch("tailor.genai.Client"),
                patch("tailor.call_gemini_with_retry", return_value=json.dumps(gemini_payload)),
            ):
                draft = tailor_job(
                    settings,
                    resume_text="Flutter Developer resume",
                    company="KBA Systems",
                    role="Fresher Flutter Developer",
                    job_url="https://example.com/jobs/5038",
                )

            self.assertEqual(
                draft.email_subject,
                "Fresher Flutter Developer Application - Dipak Test",
            )


if __name__ == "__main__":
    unittest.main()
