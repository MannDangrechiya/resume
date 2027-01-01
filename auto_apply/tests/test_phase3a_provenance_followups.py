from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from agents.executor_agent import ExecutorAgent
from config import Settings
from db import (
    create_approval_request,
    decide_approval_request,
    get_conn,
    init_db,
    is_job_approved,
    record_application_event,
    update_job,
    upsert_verified_vacancy,
)
from followup_scheduler import cancel_pending_follow_ups, check_followup_eligibility, schedule_followup_draft
from form_applier import FormResult
from sync_gmail_applications import classify_gmail_event, sync_gmail_events
from tailor import TailoredApplication


def _make_settings(tmp_dir: Path) -> Settings:
    rpdf = tmp_dir / "resume.pdf"
    rpdf.write_bytes(b"%PDF-1.4\n%%EOF")
    return Settings(
        gemini_api_key="",
        gmail_address="test@example.com",
        gmail_app_password="",
        resume_pdf_path=rpdf,
        tracker_xlsx_path=tmp_dir / "tracker.xlsx",
        companies_xlsx_path=tmp_dir / "companies.xlsx",
        db_path=tmp_dir / "state.db",
        proofs_dir=tmp_dir / "proofs",
        reports_dir=tmp_dir / "reports",
        exports_dir=tmp_dir / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad"],
        max_daily_applications=10,
        auto_send_emails=False,
        auto_submit_forms=False,
        require_explicit_approval=True,
        applicant_name="<CANDIDATE_NAME>",
        applicant_phone="+91 9999999999",
        applicant_email="test@example.com",
        github_url="https://github.com/test",
        linkedin_url="https://linkedin.com/in/test",
        portfolio_url="https://test.dev",
        notice_period="Immediate",
        experience_years="1",
    )


def _sample_draft() -> TailoredApplication:
    return TailoredApplication(
        match_score=9,
        should_apply=True,
        skip_reason="",
        application_message="1 year Flutter developer available from 1 January 2027.",
        email_subject="Flutter Developer Application",
        email_body="Hi Team,\n\nApplying for Flutter Developer.\n\n- Flutter\n- Dart\n- GitHub: https://github.com/test",
    )


class TestPhase3AProvenanceAndFollowups(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # 1 & 2. APPLIED_EMAIL / APPLIED_FORM status alone does not prove send or schedule follow-up
    def test_1_and_2_legacy_applied_statuses_without_provenance_ineligible(self) -> None:
        jid_e, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/e1", company="EmailCo", role="Flutter Dev", hr_email="hr@emailco.com")
        update_job(self.db_path, jid_e, status="APPLIED_EMAIL")
        jid_f, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/f1", company="FormCo", role="Flutter Dev")
        update_job(self.db_path, jid_f, status="APPLIED_FORM")

        ok_e, r_e, _ = check_followup_eligibility(self.db_path, jid_e)
        ok_f, r_f, _ = check_followup_eligibility(self.db_path, jid_f)
        self.assertFalse(ok_e)
        self.assertFalse(ok_f)
        self.assertEqual(r_e, "missing_verified_applied_at")
        self.assertEqual(r_f, "missing_verified_applied_at")

    # 3. Dry-run / prefill / approval creates no application evidence
    def test_3_dry_run_and_approval_create_no_application_evidence(self) -> None:
        from dataclasses import replace

        settings = replace(_make_settings(self.tmp_dir), auto_send_emails=True)
        jid, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/dry", company="DryCo", role="Flutter Dev", hr_email="hr@dryco.com")
        update_job(self.db_path, jid, status="QA_APPROVED")
        ex = ExecutorAgent(settings)
        with patch("agents.executor_agent.verify_email", return_value=MagicMock(classification="VERIFIED_RECRUITING", send_allowed=True, email="hr@dryco.com", mx_status="MX_OK", error="", to_db_kwargs=lambda: {})), \
             patch("agents.executor_agent.send_cold_email", return_value=True):
            status = ex.execute(job_id=jid, url="https://ex.com/dry", hr_email="hr@dryco.com", draft=_sample_draft(), dry_run=True)
            prep_status = ex.execute(job_id=jid, url="https://ex.com/dry", hr_email="hr@dryco.com", draft=_sample_draft(), prepare_only=True)
        self.assertEqual(status, "APPLIED_EMAIL")
        self.assertEqual(prep_status, "AWAITING_APPROVAL")
        with get_conn(self.db_path) as conn:
            ev_cnt = conn.execute("SELECT COUNT(*) FROM application_events WHERE job_id=?", (jid,)).fetchone()[0]
            app_at = conn.execute("SELECT applied_at FROM jobs WHERE id=?", (jid,)).fetchone()["applied_at"]
        self.assertEqual(ev_cnt, 0)
        self.assertIsNone(app_at)

    # 4. Historical unknown dates remain NULL
    def test_4_historical_unknown_applied_at_remains_null(self) -> None:
        jid, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/leg", company="LegacyCo", role="Flutter Dev")
        update_job(self.db_path, jid, status="APPLIED_EMAIL")
        record_application_event(self.db_path, job_id=jid, event_type="LEGACY_STATUS_UNVERIFIED", applied_at=None, evidence="pre_phase3a")
        with get_conn(self.db_path) as conn:
            app_at = conn.execute("SELECT applied_at FROM jobs WHERE id=?", (jid,)).fetchone()["applied_at"]
        self.assertIsNone(app_at)

    # 5, 7, 10, 11. Verified application creates exactly one draft; idempotent; separate approval; offline
    def test_5_7_10_11_verified_application_creates_single_offline_draft_with_separate_approval(self) -> None:
        jid, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/ver", company="VerifiedTech", role="Flutter Developer", hr_email="careers@verifiedtech.com")
        update_job(self.db_path, jid, status="APPLIED_EMAIL")
        req_id = create_approval_request(self.db_path, job_id=jid, channel="EMAIL", target="careers@verifiedtech.com", subject="App", preview_text="Hi")
        decide_approval_request(self.db_path, req_id, approved=True)

        record_application_event(
            self.db_path,
            job_id=jid,
            event_type="SYSTEM_EMAIL_SEND_CONFIRMED",
            channel="EMAIL",
            target="careers@verifiedtech.com",
            approval_request_id=req_id,
            applied_at="2027-01-01T10:00:00+0530",
            evidence="smtp_ssl_accepted",
        )
        with patch("smtplib.SMTP_SSL", side_effect=AssertionError("Must never reach SMTP")):
            res1 = schedule_followup_draft(self.db_path, jid, candidate_name="<CANDIDATE_NAME>")
            res2 = schedule_followup_draft(self.db_path, jid, candidate_name="<CANDIDATE_NAME>")

        self.assertTrue(res1["created"])
        self.assertFalse(res2["created"])
        self.assertEqual(res2["reason"], "already_scheduled")
        fu = res1["follow_up"]
        self.assertEqual(fu["status"], "DRAFT")
        self.assertTrue(fu["due_at"].startswith("2027-01-08"))
        self.assertIsNone(fu["approval_request_id"])
        self.assertFalse(is_job_approved(self.db_path, jid, expected_hash=fu["content_hash"]))

    # 6. Reply / interview / rejection / bounce cancels pending draft
    def test_6_lifecycle_events_cancel_pending_followup_draft(self) -> None:
        settings = _make_settings(self.tmp_dir)
        jid, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/c1", company="CancelTech", role="Flutter Developer", hr_email="hr@canceltech.com")
        update_job(self.db_path, jid, status="APPLIED_EMAIL")
        record_application_event(
            self.db_path,
            job_id=jid,
            event_type="SYSTEM_EMAIL_SEND_CONFIRMED",
            channel="EMAIL",
            target="hr@canceltech.com",
            applied_at="2027-01-01T10:00:00+0530",
        )
        schedule_followup_draft(self.db_path, jid)
        sync_res = sync_gmail_events(
            settings,
            messages=[{
                "message_id": "<reply1@canceltech.com>",
                "sender": "hr@canceltech.com",
                "subject": "Re: Flutter Developer",
                "body": "Thanks for reaching out, we received your resume.",
                "date": "2027-01-02",
            }],
            apply_changes=True,
        )
        self.assertEqual(sync_res["updated_status"], 1)
        with get_conn(self.db_path) as conn:
            fu_status = conn.execute("SELECT status FROM follow_ups WHERE job_id=?", (jid,)).fetchone()["status"]
        self.assertEqual(fu_status, "CANCELLED")

    # 8 & 9. Ambiguous Gmail events & job-alert false positives do not become INTERVIEW
    def test_8_and_9_gmail_false_interview_classification_fixed(self) -> None:
        ev1 = classify_gmail_event(
            sender="digest@jobboard.com",
            subject="Top 10 Interview Questions & Daily Job Alert",
            body="Prepare for your interview with these tips. Unsubscribe anytime.",
        )
        ev2 = classify_gmail_event(
            sender="hr@someco.com",
            subject="Re: Application for Flutter Developer",
            body="Thank you for applying. We will review your profile.",
        )
        ev3 = classify_gmail_event(
            sender="hr@realco.com",
            subject="Interview Invitation - Flutter Developer",
            body="We would like to schedule an interview slot with you.",
        )
        self.assertEqual(ev1, "UNKNOWN")
        self.assertNotEqual(ev2, "INTERVIEW")
        self.assertEqual(ev3, "INTERVIEW")

    # --- PART B: Phase 3B Final Acceptance Regression Tests ---
    def test_partb_1_init_db_twice_idempotent(self) -> None:
        init_db(self.db_path)
        init_db(self.db_path)
        with get_conn(self.db_path) as conn:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()]
            tables = [r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        self.assertEqual(cols.count("applied_at"), 1)
        self.assertEqual(cols.count("discovery_score"), 1)
        self.assertEqual(cols.count("tailor_score"), 1)
        self.assertEqual(tables.count("application_events"), 1)
        self.assertEqual(tables.count("follow_ups"), 1)

    def test_partb_2_and_3_applied_at_immutable_and_duplicate_events_prevented(self) -> None:
        jid, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/imm", company="ImmCo", role="Flutter Dev")
        ev1 = record_application_event(
            self.db_path,
            job_id=jid,
            event_type="SYSTEM_EMAIL_SEND_CONFIRMED",
            channel="EMAIL",
            target="hr@immco.com",
            content_hash="h1",
            applied_at="2027-01-01T09:00:00+0530",
        )
        ev2 = record_application_event(
            self.db_path,
            job_id=jid,
            event_type="SYSTEM_EMAIL_SEND_CONFIRMED",
            channel="EMAIL",
            target="hr@immco.com",
            content_hash="h1",
            applied_at="2027-01-02T09:00:00+0530",
        )
        update_job(self.db_path, jid, status="REPLIED", qa_notes="Updated later")
        with get_conn(self.db_path) as conn:
            ev_cnt = conn.execute("SELECT COUNT(*) FROM application_events WHERE job_id=?", (jid,)).fetchone()[0]
            app_at = conn.execute("SELECT applied_at FROM jobs WHERE id=?", (jid,)).fetchone()["applied_at"]
        self.assertEqual(ev1, ev2)
        self.assertEqual(ev_cnt, 1)
        self.assertEqual(app_at, "2027-01-01T09:00:00+0530")

    def test_partb_4_and_5_failed_smtp_or_unconfirmed_form_creates_no_evidence_while_live_records_once(self) -> None:
        from dataclasses import replace
        from db import compute_application_hash

        settings = replace(_make_settings(self.tmp_dir), auto_send_emails=True, auto_submit_forms=True)
        ex = ExecutorAgent(settings)

        # Failed SMTP -> raises, 0 events
        jid1, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/smtpfail", company="FailCo", role="Flutter Dev", hr_email="hr@failco.com")
        update_job(self.db_path, jid1, status="QA_APPROVED")
        with patch("agents.executor_agent.verify_email", return_value=MagicMock(classification="VERIFIED_RECRUITING", send_allowed=True, email="hr@failco.com", mx_status="MX_OK", error="", to_db_kwargs=lambda: {})), \
             patch("agents.executor_agent.send_cold_email", side_effect=RuntimeError("ERR_SMTP")):
            with self.assertRaises(RuntimeError):
                ex.execute(job_id=jid1, url="https://ex.com/smtpfail", hr_email="hr@failco.com", draft=_sample_draft(), approved=True)
        with get_conn(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_events WHERE job_id=?", (jid1,)).fetchone()[0], 0)

        # Unconfirmed form -> SKIPPED, 0 events
        jid2, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/formunconf", company="UnconfCo", role="Flutter Dev")
        update_job(self.db_path, jid2, status="QA_APPROVED")
        with patch("agents.executor_agent.apply_via_form", return_value=FormResult(status="SKIPPED", error_code="ERR_NO_FORM")):
            st2 = ex.execute(job_id=jid2, url="https://ex.com/formunconf", hr_email="", draft=_sample_draft(), approved=True)
        self.assertEqual(st2, "MANUAL_REVIEW")
        with get_conn(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_events WHERE job_id=?", (jid2,)).fetchone()[0], 0)

        # Successful live email -> exactly 1 event + applied_at set
        jid3, _ = upsert_verified_vacancy(self.db_path, url="https://ex.com/liveok", company="LiveOkCo", role="Flutter Dev", hr_email="hr@liveok.com")
        update_job(self.db_path, jid3, status="QA_APPROVED")
        with patch("agents.executor_agent.verify_email", return_value=MagicMock(classification="VERIFIED_RECRUITING", send_allowed=True, email="hr@liveok.com", mx_status="MX_OK", error="", to_db_kwargs=lambda: {})), \
             patch("agents.executor_agent.send_cold_email", return_value=True):
            st3 = ex.execute(job_id=jid3, url="https://ex.com/liveok", hr_email="hr@liveok.com", draft=_sample_draft(), approved=True)
        self.assertEqual(st3, "APPLIED_EMAIL")
        with get_conn(self.db_path) as conn:
            evs = conn.execute("SELECT event_type, applied_at FROM application_events WHERE job_id=?", (jid3,)).fetchall()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["event_type"], "SYSTEM_EMAIL_SEND_CONFIRMED")
        self.assertTrue(bool(evs[0]["applied_at"]))


if __name__ == "__main__":
    unittest.main()
