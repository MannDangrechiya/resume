from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from agents.executor_agent import ExecutorAgent
from ats_adapters import detect_adapter, detect_text_barriers, is_confirmed_submission
from config import Settings
from db import (
    VALID_STATUSES,
    decide_approval_request,
    get_conn,
    init_db,
    insert_job_if_new,
    is_job_approved,
    record_gmail_event,
    update_job,
)
from discovery_providers import DiscoveredVacancy
from job_verifier import verify_vacancy
from run_lock import LockAlreadyHeldError, single_instance_lock
from sync_gmail_applications import classify_gmail_event, match_event_to_job
from tailor import TailoredApplication


def _settings(tmp_dir: Path, *, require_approval: bool = True) -> Settings:
    pdf = tmp_dir / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 mock")
    return Settings(
        gemini_api_key="",
        gmail_address="sender@example.com",
        gmail_app_password="mock",
        resume_pdf_path=pdf,
        tracker_xlsx_path=tmp_dir / "none.xlsx",
        companies_xlsx_path=tmp_dir / "none2.xlsx",
        db_path=tmp_dir / "state.db",
        proofs_dir=tmp_dir / "proofs",
        reports_dir=tmp_dir / "reports",
        exports_dir=tmp_dir / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad"],
        max_daily_applications=10,
        auto_send_emails=True,
        auto_submit_forms=True,
        require_explicit_approval=require_approval,
        applicant_name="Test User",
        applicant_phone="+91 9999999999",
        applicant_email="sender@example.com",
        github_url="https://github.com/test",
        linkedin_url="https://linkedin.com/in/test",
        portfolio_url="https://test.dev",
        notice_period="Immediate",
        experience_years="1",
    )


def _draft() -> TailoredApplication:
    return TailoredApplication(
        match_score=9,
        should_apply=True,
        skip_reason="",
        application_message="Flutter developer with 1 year experience.",
        email_subject="Flutter Application",
        email_body="Hi Hiring Team,\n\nI am applying for Flutter Developer.\n\nGitHub: https://github.com/test",
    )


class TestMasterSystem(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.settings = _settings(self.tmp_dir)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_valid_statuses_include_master_lifecycle_states(self) -> None:
        for st in ("DRAFT", "AWAITING_APPROVAL", "REPLIED", "INTERVIEW", "REJECTED", "BOUNCED"):
            self.assertIn(st, VALID_STATUSES)

    def test_smartrecruiters_verifies_active(self) -> None:
        vac = DiscoveredVacancy(
            company="Optimizely",
            title="Flutter Engineer",
            source="smartrecruiters_api",
            listing_url="https://jobs.smartrecruiters.com/Optimizely/123",
            ats_provider="smartrecruiters",
            ats_job_id="123",
            is_open=True,
        )
        res = verify_vacancy(vac)
        self.assertEqual(res.verification_status, "VERIFIED_ACTIVE")
        self.assertTrue(res.is_official)

    def test_approval_gate_blocks_send_until_explicitly_approved(self) -> None:
        insert_job_if_new(self.settings.db_path, url="https://real.in/careers", company="RealCo", role="Flutter", hr_email="careers@real.in")
        with get_conn(self.settings.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs WHERE url = 'https://real.in/careers'").fetchone()["id"]
        update_job(
            self.settings.db_path,
            jid,
            status="QA_APPROVED",
            email_source_url="https://real.in/careers",
            email_evidence="mailto:https://real.in/careers",
        )

        mock_mx = MagicMock()
        mx_rec = MagicMock()
        mx_rec.exchange = "aspmx.l.google.com."
        mock_mx.resolve.return_value = [mx_rec]

        executor = ExecutorAgent(self.settings)
        with patch("email_verifier.dns.resolver.Resolver", return_value=mock_mx), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send:
            st = executor.execute(job_id=jid, url="https://real.in/careers", hr_email="careers@real.in", draft=_draft(), dry_run=False)
        self.assertEqual(st, "AWAITING_APPROVAL")
        mock_send.assert_not_called()
        self.assertFalse(is_job_approved(self.settings.db_path, jid))

        with get_conn(self.settings.db_path) as conn:
            req_id = conn.execute("SELECT id FROM approval_requests WHERE job_id = ?", (jid,)).fetchone()["id"]
        self.assertTrue(decide_approval_request(self.settings.db_path, req_id, approved=True, note="User approved"))
        self.assertTrue(is_job_approved(self.settings.db_path, jid))

    def test_unverified_fallback_creates_no_approval_and_approval_cannot_override_failed_qa(self) -> None:
        from form_applier import FormResult

        insert_job_if_new(self.settings.db_path, url="https://fb.in/careers", company="FBCo", role="Flutter")
        with get_conn(self.settings.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs WHERE url = 'https://fb.in/careers'").fetchone()["id"]
        update_job(self.settings.db_path, jid, status="QA_APPROVED")

        mock_mx = MagicMock()
        mx_rec = MagicMock()
        mx_rec.exchange = "aspmx.l.google.com."
        mock_mx.resolve.return_value = [mx_rec]

        executor = ExecutorAgent(self.settings)
        fake_fb = FormResult(status="FALLBACK_EMAIL", fallback_email="johndoe@work.com", error="No form")
        with patch("agents.executor_agent.apply_via_form", return_value=fake_fb), patch(
            "email_verifier.dns.resolver.Resolver", return_value=mock_mx
        ), patch("agents.executor_agent.send_cold_email") as mock_send:
            st = executor.execute(job_id=jid, url="https://fb.in/careers", hr_email="", draft=_draft(), dry_run=False)
        self.assertEqual(st, "MANUAL_REVIEW")
        mock_send.assert_not_called()
        with get_conn(self.settings.db_path) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM approval_requests WHERE job_id = ?", (jid,)).fetchone()[0]
        self.assertEqual(cnt, 0)

        # Even explicit approved=True MUST NOT override failed verification/QA
        update_job(self.settings.db_path, jid, status="QA_APPROVED")
        with patch("agents.executor_agent.apply_via_form", return_value=fake_fb), patch(
            "email_verifier.dns.resolver.Resolver", return_value=mock_mx
        ), patch("agents.executor_agent.send_cold_email") as mock_send:
            st2 = executor.execute(job_id=jid, url="https://fb.in/careers", hr_email="", draft=_draft(), dry_run=False, approved=True)
        self.assertEqual(st2, "MANUAL_REVIEW")
        mock_send.assert_not_called()

        # Verified fallback email DOES enter AWAITING_APPROVAL without sending
        good_fb = FormResult(status="FALLBACK_EMAIL", fallback_email="careers@fb.in", error="No form")
        update_job(self.settings.db_path, jid, status="QA_APPROVED")
        with patch("agents.executor_agent.apply_via_form", return_value=good_fb), patch(
            "email_verifier.dns.resolver.Resolver", return_value=mock_mx
        ), patch("agents.executor_agent.send_cold_email") as mock_send:
            st3 = executor.execute(job_id=jid, url="https://fb.in/careers", hr_email="", draft=_draft(), dry_run=False)
        self.assertEqual(st3, "AWAITING_APPROVAL")
        mock_send.assert_not_called()
        with get_conn(self.settings.db_path) as conn:
            cnt2 = conn.execute("SELECT COUNT(*) FROM approval_requests WHERE job_id = ? AND status = 'PENDING'", (jid,)).fetchone()[0]
        self.assertEqual(cnt2, 1)

    def test_single_instance_lock_blocks_overlap_and_clears_stale(self) -> None:
        lock_file = self.tmp_dir / ".test.lock"
        with single_instance_lock(lock_file):
            with self.assertRaises(LockAlreadyHeldError):
                with single_instance_lock(lock_file):
                    pass
        self.assertFalse(lock_file.exists())

        # Stale lock with non-existent PID is recovered
        lock_file.write_text(json.dumps({"pid": 99999999, "started_at": 1.0}), encoding="utf-8")
        with single_instance_lock(lock_file):
            self.assertTrue(lock_file.exists())
        self.assertFalse(lock_file.exists())

    def test_ats_adapters_and_barriers_and_confirmation(self) -> None:
        self.assertEqual(detect_adapter("https://boards.greenhouse.io/acme/jobs/1").name, "greenhouse")
        self.assertEqual(detect_adapter("https://jobs.lever.co/acme/1").name, "lever")
        self.assertEqual(detect_adapter("https://jobs.ashbyhq.com/acme/1").name, "ashby")
        self.assertEqual(detect_adapter("https://jobs.smartrecruiters.com/acme/1").name, "smartrecruiters")
        self.assertEqual(detect_adapter("https://custom.in/apply").name, "generic")

        otp = detect_text_barriers("Please enter the 6-digit OTP verification code.")
        self.assertTrue(otp.blocked)
        self.assertEqual(otp.barrier_type, "OTP_MFA")

        legal = detect_text_barriers("Are you legally authorized to work without visa sponsorship?")
        self.assertTrue(legal.blocked)
        self.assertEqual(legal.barrier_type, "LEGAL_DECLARATION")

        conf_re = re.compile(r"(thank you|application submitted)", re.IGNORECASE)
        self.assertFalse(is_confirmed_submission("https://a.com/apply", "https://a.com/login", "Sign in", conf_re))
        self.assertTrue(is_confirmed_submission("https://a.com/apply", "https://a.com/thank-you", "Done", conf_re))
        self.assertTrue(is_confirmed_submission("https://a.com/apply", "https://a.com/apply", "Application submitted!", conf_re))

    def test_gmail_event_classification_and_matching_and_idempotency(self) -> None:
        self.assertEqual(classify_gmail_event(sender="me@gmail.com", subject="App", body="Hi", is_sent_folder=True), "SENT")
        self.assertEqual(classify_gmail_event(sender="mailer-daemon@googlemail.com", subject="Delivery Status Notification (Failure)", body="550 5.1.1"), "BOUNCED")
        self.assertEqual(classify_gmail_event(sender="hr@acme.in", subject="Update", body="Interview invitation for next round"), "INTERVIEW")
        self.assertEqual(classify_gmail_event(sender="hr@acme.in", subject="Update", body="We are not moving forward"), "REJECTED")
        self.assertEqual(classify_gmail_event(sender="hr@acme.in", subject="Re: Flutter", body="Please share your notice period"), "RECRUITER_REPLIED")

        jobs = [{"id": 10, "hr_email": "careers@acme.in", "company_domain": "acme.in", "company": "Acme"}]
        self.assertEqual(match_event_to_job(jobs, sender="careers@acme.in", subject="Hi"), (10, "exact_hr_email"))
        self.assertEqual(match_event_to_job(jobs, sender="recruiter@acme.in", subject="Hi"), (10, "company_domain"))
        self.assertEqual(match_event_to_job(jobs, sender="x@gmail.com", subject="Update from Acme"), (10, "company_name_in_text"))

        self.assertTrue(record_gmail_event(self.settings.db_path, message_id="<m1@acme.in>", event_type="INTERVIEW", job_id=10))
        self.assertFalse(record_gmail_event(self.settings.db_path, message_id="<m1@acme.in>", event_type="INTERVIEW", job_id=10))

    def test_run_daily_sync_gmail_mode_does_not_fail_argparse(self) -> None:
        import run_daily
        import sync_gmail_applications

        with patch.object(sys, "argv", ["run_daily.py", "--mode", "sync-gmail"]), patch.object(
            sync_gmail_applications, "main"
        ) as mock_sync_main:
            run_daily.main()
        mock_sync_main.assert_called_once_with([])

    def test_imap_bounce_search_quotes_multiword_subjects(self) -> None:
        from mailer import check_bounces

        insert_job_if_new(self.settings.db_path, url="https://a.in/j", company="A", role="Flutter", hr_email="hr@a.in")
        with get_conn(self.settings.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs WHERE url = 'https://a.in/j'").fetchone()["id"]
        update_job(self.settings.db_path, jid, status="APPLIED_EMAIL")

        seen_criteria: list[tuple[str, ...]] = []
        mock_imap = MagicMock()
        mock_imap.__enter__.return_value = mock_imap

        def _capture_search(_charset, *args):
            seen_criteria.append(args)
            return ("OK", [b""])

        mock_imap.search.side_effect = _capture_search
        with patch("mailer.imaplib.IMAP4_SSL", return_value=mock_imap):
            check_bounces(self.settings)

        subject_terms = [c[3] for c in seen_criteria if len(c) >= 4 and c[2] == "SUBJECT"]
        for term in subject_terms:
            if " " in term:
                self.assertTrue(term.startswith('"') and term.endswith('"'), f"Unquoted multi-word IMAP term: {term}")


if __name__ == "__main__":
    unittest.main()
