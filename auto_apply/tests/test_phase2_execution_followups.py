from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from revalidator import RevalidationResult

from agents.executor_agent import ExecutorAgent
from agents.manager_agent import ManagerAgent
from config import Settings
from db import (
    IST,
    claim_approval_for_execution,
    compute_application_hash,
    create_approval_request,
    decide_approval_request,
    get_conn,
    init_db,
    insert_job_if_new,
    record_application_event,
    update_job,
)
from execute_approved import (
    execute_approved_requests,
    main as execute_main,
    preflight_approved_requests,
    validate_approval_for_execution,
)
from followup_scheduler import cancel_pending_follow_ups, schedule_followup_draft
from form_applier import FormResult
from serve_dashboard import make_handler
from sync_gmail_applications import sync_gmail_events, sync_legacy_gmail_applied_leads
from tailor import TailoredApplication


def _mock_mx() -> MagicMock:
    m = MagicMock()
    rec = MagicMock()
    rec.exchange = "aspmx.l.google.com."
    m.resolve.return_value = [rec]
    return m


def _make_settings(
    tmp: Path,
    *,
    auto_send: bool = False,
    auto_submit: bool = False,
) -> Settings:
    resume = tmp / "Resume_Test.pdf"
    resume.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
    return Settings(
        gemini_api_key="test-key",
        gmail_address="test@example.com",
        gmail_app_password="app-password-test",
        resume_pdf_path=resume,
        tracker_xlsx_path=tmp / "tracker.xlsx",
        companies_xlsx_path=tmp / "companies.xlsx",
        db_path=tmp / "state.db",
        proofs_dir=tmp / "proofs",
        reports_dir=tmp / "reports",
        exports_dir=tmp / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad"],
        max_daily_applications=25,
        auto_send_emails=auto_send,
        auto_submit_forms=auto_submit,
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


def _draft(company: str = "RealCo") -> TailoredApplication:
    return TailoredApplication(
        match_score=9,
        should_apply=True,
        skip_reason="",
        application_message=f"Flutter developer applying to {company} with 1 year experience.",
        email_subject=f"Junior Flutter Developer at {company}",
        email_body=(
            f"Hi {company} Hiring Team,\n\n"
            "I am a Flutter developer with 1 year of experience and available from 1 January 2027.\n\n"
            "- Built Flutter apps with Provider and Firebase\n"
            "- Integrated REST APIs and Git workflows\n"
            "- Published 6 pub.dev packages\n\n"
            "GitHub: https://github.com/MannDangrechiya\n"
            "Best regards,\nMann Dangrechiya"
        ),
    )


def _seed_awaiting_approval(
    settings: Settings,
    *,
    url: str = "https://realco.in/careers/flutter",
    company: str = "RealCo",
    role: str = "Flutter Developer",
    channel: str = "EMAIL",
    hr_email: str = "careers@realco.in",
    email_evidence: str = "mailto:https://realco.in/careers/flutter",
    answers_json: str = '{"experience_years":"1"}',
    cover_letter: str = "Cover letter text",
) -> tuple[int, int, str]:
    insert_job_if_new(
        settings.db_path,
        url=url,
        company=company,
        role=role,
        hr_email=hr_email,
    )
    with get_conn(settings.db_path) as conn:
        jid = int(conn.execute("SELECT id FROM jobs WHERE url = ?", (url,)).fetchone()["id"])
    draft = _draft(company)
    target = hr_email if channel == "EMAIL" else url
    subj = draft.email_subject if channel == "EMAIL" else ""
    preview = draft.email_body if channel == "EMAIL" else draft.application_message
    chash = compute_application_hash(
        channel=channel,
        target=target.lower() if channel == "EMAIL" else target,
        subject=subj,
        preview_text=preview,
        cover_letter=cover_letter,
        resume_path=str(settings.resume_pdf_path),
        answers_json=answers_json,
    )
    update_job(
        settings.db_path,
        jid,
        status="AWAITING_APPROVAL",
        email_source_url=url if hr_email else "",
        email_evidence=email_evidence,
        cover_letter_text=cover_letter,
        application_answers_json=answers_json,
    )
    req_id = create_approval_request(
        settings.db_path,
        job_id=jid,
        channel=channel,
        target=target,
        subject=subj,
        preview_text=preview,
        content_hash=chash,
        resume_path=str(settings.resume_pdf_path),
        cover_letter=cover_letter,
        answers_json=answers_json,
    )
    return jid, req_id, chash


def _post_dashboard(handler_cls, path: str, payload: dict) -> tuple[int, dict]:
    raw = json.dumps(payload).encode("utf-8")
    handler = handler_cls.__new__(handler_cls)
    handler.path = path
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile = BytesIO(raw)
    handler.wfile = BytesIO()
    status_holder: list[int] = []
    handler.send_response = lambda code: status_holder.append(code)
    handler.send_header = lambda k, v: None
    handler.end_headers = lambda: None
    handler.do_POST()
    return status_holder[0], json.loads(handler.wfile.getvalue().decode("utf-8"))


class TestPhase2ExecutionAndFollowups(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="p2_exec_"))
        self.settings = _make_settings(self.tmp)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_dashboard_approval_preflight_and_normal_pipeline_never_executes_approved(self) -> None:
        jid, req_id, chash = _seed_awaiting_approval(self.settings)
        handler_cls = make_handler(self.settings)
        code, resp = _post_dashboard(
            handler_cls,
            "/api/approve_request",
            {"request_id": req_id, "content_hash": chash, "note": "Approved in UI"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "APPROVED")

        # Default CLI preflight is read-only and marks READY
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send, patch("execute_approved.get_settings", return_value=self.settings):
            pre = preflight_approved_requests(self.settings)
            self.assertEqual(len(pre), 1)
            self.assertTrue(pre[0].eligible, pre[0].reason)
            self.assertEqual(execute_main([]), 0)
            mock_send.assert_not_called()

        # Normal ManagerAgent.run() must NEVER pick up or execute APPROVED requests
        mgr = ManagerAgent(self.settings)
        with patch.object(mgr.scout, "discover", return_value=0), patch(
            "agents.manager_agent.check_bounces", return_value=[]
        ), patch("agents.executor_agent.send_cold_email") as mock_send, patch(
            "agents.manager_agent.send_summary_email"
        ):
            mgr.run(dry_run=False)
            mock_send.assert_not_called()

        with get_conn(self.settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT status FROM approval_requests WHERE id = ?", (req_id,)).fetchone()[0], "APPROVED")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM follow_ups").fetchone()[0], 0)

    def test_2_cli_requires_request_id_and_live_flags_to_execute(self) -> None:
        jid, req_id, _ = _seed_awaiting_approval(self.settings)
        decide_approval_request(self.settings.db_path, req_id, approved=True)

        # Missing --request-id for --dry-run / --execute-live is rejected
        with self.assertRaises(SystemExit):
            execute_main(["--dry-run"])
        with self.assertRaises(SystemExit):
            execute_main(["--execute-live"])

        # --execute-live with auto_send_emails=False is blocked without side effects
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send:
            outcomes = execute_approved_requests(self.settings, request_ids=[req_id], execute_live=True)
        self.assertEqual(outcomes[0]["status"], "BLOCKED")
        mock_send.assert_not_called()

        # Calling without --execute-live or --dry-run only preflights
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send:
            outcomes_pre = execute_approved_requests(self.settings, request_ids=[req_id], execute_live=False, dry_run=False)
        self.assertEqual(outcomes_pre[0]["status"], "READY")
        mock_send.assert_not_called()

    def test_3_hash_tampering_resume_edit_target_and_answers_changes_block_execution(self) -> None:
        live_settings = _make_settings(self.tmp, auto_send=True, auto_submit=True)
        jid, req_id, _ = _seed_awaiting_approval(live_settings)
        decide_approval_request(live_settings.db_path, req_id, approved=True)

        # 1) Resume bytes modified
        live_settings.resume_pdf_path.write_bytes(b"%PDF-1.4\nMODIFIED\n%%EOF\n")
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            pre1, _, _ = validate_approval_for_execution(live_settings, req_id)
        self.assertFalse(pre1.eligible)
        self.assertIn("hash mismatch", pre1.reason.lower())

        # Restore resume, mutate answers_json on job
        live_settings.resume_pdf_path.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
        update_job(live_settings.db_path, jid, application_answers_json='{"experience_years":"99"}')
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            pre2, _, _ = validate_approval_for_execution(live_settings, req_id)
        self.assertFalse(pre2.eligible)
        self.assertIn("answers changed", pre2.reason.lower())

        # Restore answers, mutate hr_email on job
        update_job(live_settings.db_path, jid, application_answers_json='{"experience_years":"1"}', hr_email="other@realco.in")
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            pre3, _, _ = validate_approval_for_execution(live_settings, req_id)
        self.assertFalse(pre3.eligible)
        self.assertIn("does not match", pre3.reason.lower())

    def test_4_legacy_unprovenanced_closed_duplicate_and_cooldown_block_even_with_valid_hash(self) -> None:
        live_settings = _make_settings(self.tmp, auto_send=True)
        # Legacy unprovenanced email (email_evidence="")
        jid, req_id, _ = _seed_awaiting_approval(
            live_settings,
            url="https://legacy.in/careers",
            company="LegacyCo",
            hr_email="careers@legacy.in",
            email_evidence="",
        )
        decide_approval_request(live_settings.db_path, req_id, approved=True)
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            pre, _, _ = validate_approval_for_execution(live_settings, req_id)
        self.assertFalse(pre.eligible)
        self.assertIn("provenance", pre.reason.lower())

        # Evidenced job but revalidator reports closed
        jid2, req2, _ = _seed_awaiting_approval(
            live_settings,
            url="https://closed.in/careers/1",
            company="ClosedCo",
            hr_email="careers@closed.in",
            email_evidence="mailto:https://closed.in/careers/1",
        )
        decide_approval_request(live_settings.db_path, req2, approved=True)
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            pre_closed, _, _ = validate_approval_for_execution(
                live_settings, req2, revalidator=lambda _r, _j: (False, "Listing closed")
            )
        self.assertFalse(pre_closed.eligible)
        self.assertIn("closed", pre_closed.reason.lower())

        # Cooldown blocks execution
        insert_job_if_new(live_settings.db_path, url="https://closed.in/careers/0", company="ClosedCo", role="Android", hr_email="hr@closed.in")
        with get_conn(live_settings.db_path) as conn:
            old_id = int(conn.execute("SELECT id FROM jobs WHERE url = 'https://closed.in/careers/0'").fetchone()["id"])
        update_job(live_settings.db_path, old_id, status="APPLIED_EMAIL")
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            pre_cd, _, _ = validate_approval_for_execution(live_settings, req2)
        self.assertFalse(pre_cd.eligible)

    def test_5_concurrent_atomic_claim_permits_at_most_one_execution(self) -> None:
        _, req_id, chash = _seed_awaiting_approval(self.settings)
        decide_approval_request(self.settings.db_path, req_id, approved=True)

        results: list[tuple[bool, str]] = []
        barrier = threading.Barrier(2)

        def _worker() -> None:
            barrier.wait()
            results.append(claim_approval_for_execution(self.settings.db_path, req_id, expected_hash=chash))

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(sum(1 for ok, _ in results if ok), 1)
        self.assertEqual(sum(1 for ok, _ in results if not ok), 1)

    def test_6_confirmed_smtp_and_form_record_single_event_and_followup_draft(self) -> None:
        live_settings = _make_settings(self.tmp, auto_send=True, auto_submit=True)
        jid_e, req_e, _ = _seed_awaiting_approval(
            live_settings,
            url="https://emailco.in/careers/1",
            company="EmailCo",
            channel="EMAIL",
            hr_email="careers@emailco.in",
            email_evidence="mailto:https://emailco.in/careers/1",
        )
        decide_approval_request(live_settings.db_path, req_e, approved=True)

        jid_f, req_f, _ = _seed_awaiting_approval(
            live_settings,
            url="https://formco.in/careers/apply",
            company="FormCo",
            channel="FORM",
            hr_email="",
            email_evidence="",
        )
        decide_approval_request(live_settings.db_path, req_f, approved=True)

        def _mock_reval(settings_arg, req, job):
            ch = str(req.get("channel") or "").upper()
            tgt = str(req.get("target") or "")
            now_dt = datetime.now(IST)
            return RevalidationResult(
                outcome="FRESH_VALID",
                reason="Mocked fresh revalidation",
                checked_at=now_dt.strftime("%Y-%m-%dT%H:%M:%S%z"),
                source_checked=str(job.get("url") or ""),
                channel_checked=ch,
                canonical_vacancy_id=str(job.get("id") or ""),
                canonical_destination=tgt,
                active_evidence="mocked_fresh",
                is_fresh=True,
                request_id=int(req["id"]),
                job_id=int(job["id"]),
                content_hash=str(req.get("content_hash") or ""),
                expires_at=(now_dt + timedelta(seconds=180)).strftime("%Y-%m-%dT%H:%M:%S%z"),
            )

        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "mailer.smtplib.SMTP_SSL"
        ) as mock_smtp, patch(
            "agents.executor_agent.apply_via_form",
            return_value=FormResult(status="APPLIED_FORM", proof_path="proof.png"),
        ), patch("agents.manager_agent.send_summary_email") as mock_summary, patch(
            "execute_approved.revalidate_approved_request", side_effect=_mock_reval
        ):
            out = execute_approved_requests(
                live_settings,
                request_ids=[req_e, req_f],
                execute_live=True,
            )

        self.assertEqual([o["status"] for o in out], ["APPLIED_EMAIL", "APPLIED_FORM"])
        mock_smtp.assert_called_once()
        mock_summary.assert_not_called()

        # Repeated call cannot re-execute
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            out2 = execute_approved_requests(live_settings, request_ids=[req_e, req_f], execute_live=True)
        self.assertEqual([o["status"] for o in out2], ["MANUAL_REVIEW", "MANUAL_REVIEW"])

        # Idempotent follow-up & cancellation
        res_dup_fu = schedule_followup_draft(live_settings.db_path, jid_e, candidate_name="Mann")
        self.assertFalse(res_dup_fu["created"])

        with get_conn(live_settings.db_path) as conn:
            ev_e = conn.execute("SELECT * FROM application_events WHERE job_id = ?", (jid_e,)).fetchall()
            ev_f = conn.execute("SELECT * FROM application_events WHERE job_id = ?", (jid_f,)).fetchall()
            fu_e = conn.execute("SELECT * FROM follow_ups WHERE job_id = ?", (jid_e,)).fetchall()
            fu_f = conn.execute("SELECT * FROM follow_ups WHERE job_id = ?", (jid_f,)).fetchall()
            je = conn.execute("SELECT applied_at FROM jobs WHERE id = ?", (jid_e,)).fetchone()

        self.assertEqual(len(ev_e), 1)
        self.assertEqual(ev_e[0]["event_type"], "SYSTEM_EMAIL_SEND_CONFIRMED")
        self.assertEqual(len(ev_f), 1)
        self.assertEqual(ev_f[0]["event_type"], "SYSTEM_FORM_SUBMISSION_CONFIRMED")
        self.assertEqual(len(fu_e), 1)
        self.assertEqual(fu_e[0]["status"], "DRAFT")
        self.assertEqual(len(fu_f), 1)
        self.assertEqual(fu_f[0]["status"], "DRAFT")

        # Verify +7 calendar days IST
        applied_dt = datetime.fromisoformat(je["applied_at"]).astimezone(IST)
        due_dt = datetime.fromisoformat(fu_e[0]["due_at"]).astimezone(IST)
        self.assertEqual((due_dt - applied_dt).days, 7)

        # applied_at is immutable on repeated event attempt
        orig_applied = je["applied_at"]
        record_application_event(
            live_settings.db_path,
            job_id=jid_e,
            event_type="MANUAL_USER_CONFIRMED",
            channel="EMAIL",
            target="careers@emailco.in",
            applied_at="2099-01-01T00:00:00+0530",
        )
        with get_conn(live_settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT applied_at FROM jobs WHERE id = ?", (jid_e,)).fetchone()[0], orig_applied)

        # Cancellation on reply/bounce is idempotent
        self.assertEqual(cancel_pending_follow_ups(live_settings.db_path, jid_e, reason="REPLIED"), 1)
        self.assertEqual(cancel_pending_follow_ups(live_settings.db_path, jid_e, reason="REPLIED"), 0)

    def test_7_dry_run_smtp_failure_captcha_timeout_and_uncertain_form_create_no_evidence_or_followups(self) -> None:
        live_settings = _make_settings(self.tmp, auto_send=True, auto_submit=True)
        # 1) Dry run
        j_dry, r_dry, _ = _seed_awaiting_approval(
            live_settings, url="https://dry.in/careers", company="DryCo", hr_email="careers@dry.in", email_evidence="mailto:https://dry.in/careers"
        )
        decide_approval_request(live_settings.db_path, r_dry, approved=True)
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch("mailer.smtplib.SMTP_SSL") as m_smtp:
            out_dry = execute_approved_requests(live_settings, request_ids=[r_dry], dry_run=True)
        self.assertEqual(out_dry[0]["status"], "DRY_RUN_APPLIED_EMAIL")
        m_smtp.assert_not_called()

        # 2) SMTP failure -> MANUAL_REVIEW, no retry
        j_smtp, r_smtp, _ = _seed_awaiting_approval(
            live_settings, url="https://smtpfail.in/careers", company="SmtpFailCo", hr_email="careers@smtpfail.in", email_evidence="mailto:https://smtpfail.in/careers"
        )
        decide_approval_request(live_settings.db_path, r_smtp, approved=True)
        def _mock_reval(_s, req, job):
            now_dt = datetime.now(IST)
            return RevalidationResult(
                outcome="FRESH_VALID",
                reason="Mocked fresh revalidation",
                checked_at=now_dt.strftime("%Y-%m-%dT%H:%M:%S%z"),
                source_checked=str(job.get("url") or ""),
                channel_checked=str(req.get("channel") or "").upper(),
                canonical_vacancy_id=str(job.get("id") or ""),
                canonical_destination=str(req.get("target") or ""),
                active_evidence="mocked_fresh",
                is_fresh=True,
                request_id=int(req["id"]),
                job_id=int(job["id"]),
                content_hash=str(req.get("content_hash") or ""),
                expires_at=(now_dt + timedelta(seconds=180)).strftime("%Y-%m-%dT%H:%M:%S%z"),
            )

        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "agents.executor_agent.send_cold_email", side_effect=RuntimeError("ERR_SMTP: 421")
        ), patch("execute_approved.revalidate_approved_request", side_effect=_mock_reval):
            out_smtp = execute_approved_requests(
                live_settings,
                request_ids=[r_smtp],
                execute_live=True,
            )
        self.assertEqual(out_smtp[0]["status"], "MANUAL_REVIEW")

        # 3) CAPTCHA, Timeout, Uncertain form
        for tag, form_res in (
            ("captcha", FormResult(status="NEEDS_CAPTCHA", error_code="ERR_CAPTCHA", error="CAPTCHA")),
            ("timeout", FormResult(status="MANUAL_REVIEW", error_code="ERR_TIMEOUT", error="ERR_TIMEOUT")),
            ("uncertain", FormResult(status="MANUAL_REVIEW", error_code="ERR_UNCERTAIN_SUBMISSION", error="Uncertain")),
        ):
            _, r_tag, _ = _seed_awaiting_approval(
                live_settings,
                url=f"https://{tag}.in/careers",
                company=f"{tag}Co",
                channel="FORM",
                hr_email="",
                email_evidence="",
            )
            decide_approval_request(live_settings.db_path, r_tag, approved=True)
            with patch("agents.executor_agent.apply_via_form", return_value=form_res), patch(
                "execute_approved.revalidate_approved_request", side_effect=_mock_reval
            ):
                out_tag = execute_approved_requests(
                    live_settings,
                    request_ids=[r_tag],
                    execute_live=True,
                )
            self.assertEqual(out_tag[0]["status"], "MANUAL_REVIEW")

        with get_conn(live_settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM follow_ups").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs WHERE applied_at IS NOT NULL").fetchone()[0], 0)

    def test_8_gmail_legacy_fallback_records_legacy_unverified_without_applied_at_or_followup(self) -> None:
        inserted = sync_legacy_gmail_applied_leads(
            self.settings,
            found=[
                {
                    "platform": "linkedin",
                    "kind": "APPLIED",
                    "company": "LegacyMailCo",
                    "role": "Flutter Developer",
                    "subject": "Your application was sent to LegacyMailCo",
                    "date": "2026-12-20",
                    "url": "gmail://sync/linkedin/abc123",
                }
            ],
            apply_changes=True,
        )
        self.assertEqual(inserted, 1)
        with get_conn(self.settings.db_path) as conn:
            job = conn.execute("SELECT id, status, applied_at, qa_notes FROM jobs WHERE company = 'LegacyMailCo'").fetchone()
            ev = conn.execute("SELECT event_type, applied_at FROM application_events WHERE job_id = ?", (job["id"],)).fetchone()
        self.assertIsNone(job["applied_at"])
        self.assertIn("LEGACY_UNVERIFIED", job["qa_notes"])
        self.assertEqual(ev["event_type"], "LEGACY_STATUS_UNVERIFIED")
        self.assertIsNone(ev["applied_at"])
        fu = schedule_followup_draft(self.settings.db_path, int(job["id"]), candidate_name="Mann")
        self.assertFalse(fu["created"])


if __name__ == "__main__":
    unittest.main()
