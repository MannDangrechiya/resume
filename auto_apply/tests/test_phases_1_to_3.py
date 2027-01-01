from __future__ import annotations

import email
import shutil
import sqlite3
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import dns.exception
import dns.resolver

from agents.executor_agent import ExecutorAgent
from agents.qa_agent import QAAgent
from config import Settings
from db import (
    VALID_STATUSES,
    backfill_confirmed_bounces,
    count_applied_today,
    get_conn,
    init_db,
    insert_job_if_new,
    mark_email_invalid,
    update_job,
)
from email_verifier import (
    CLASS_BOUNCED,
    CLASS_INVALID,
    CLASS_PUBLISHED_GENERIC,
    CLASS_UNVERIFIED,
    CLASS_VERIFIED_RECRUITING,
    clear_dns_cache,
    extract_emails_from_html,
    pick_verified_recruitment_email,
    verify_email,
)
from form_applier import FormResult
from mailer import check_bounces, send_cold_email
from tailor import TailoredApplication


def _make_settings(tmp_dir: Path) -> Settings:
    pdf = tmp_dir / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 mock")
    return Settings(
        gemini_api_key="",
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
        applicant_name="Test User",
        applicant_phone="+91 9999999999",
        applicant_email="sender@example.com",
        github_url="https://github.com/test",
        linkedin_url="https://linkedin.com/in/test",
        portfolio_url="https://test.dev",
        notice_period="Immediate",
        experience_years="1",
    )


def _mock_mx_answers(host: str = "aspmx.l.google.com."):
    rec = MagicMock()
    rec.exchange = host
    return [rec]


def _make_draft() -> TailoredApplication:
    return TailoredApplication(
        match_score=9,
        should_apply=True,
        skip_reason="",
        application_message="Flutter developer with 1 year experience shipping production apps.",
        email_subject="Flutter Developer Application - Test User",
        email_body=(
            "Hi Hiring Team,\n\n"
            "I am a Flutter developer with 1 year of experience and available to join from 1 January 2027.\n\n"
            "- Shipped production Flutter apps\n"
            "- Firebase and REST API integration\n"
            "- 6 published pub.dev packages\n\n"
            "GitHub: https://github.com/test\n"
            "Best regards,\nTest User"
        ),
    )


class TestPhase1SecurityAndGitHygiene(unittest.TestCase):
    def test_gitignore_excludes_sensitive_and_generated_files(self) -> None:
        gi = (BASE_DIR / ".gitignore").read_text(encoding="utf-8")
        for needle in (".env", ".venv/", "__pycache__/", "*.db", "browser_profile/", "wa_profile/", "exports/", "proofs/", "reports/"):
            self.assertIn(needle, gi, f"Missing {needle!r} in .gitignore")

    def test_local_env_and_state_db_exist(self) -> None:
        self.assertTrue((BASE_DIR / ".env").exists())
        self.assertTrue((BASE_DIR / "state.db").exists())

    def test_no_verify_false_in_enrich_tier3(self) -> None:
        src = (BASE_DIR / "enrich_tier3.py").read_text(encoding="utf-8")
        self.assertNotIn("verify=False", src)


class TestPhase2DatabaseAndBounces(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.settings = _make_settings(self.tmp_dir)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_bounced_status_is_valid(self) -> None:
        self.assertIn("BOUNCED", VALID_STATUSES)

    def test_migration_is_idempotent_on_real_db_copy(self) -> None:
        real_db = BASE_DIR / "state.db"
        copy_db = self.tmp_dir / "copy.db"
        src = sqlite3.connect(f"file:{real_db}?mode=ro", uri=True)
        dst = sqlite3.connect(str(copy_db))
        src.backup(dst)
        src.close()
        dst.close()

        c1 = sqlite3.connect(str(copy_db))
        try:
            before_cnt = c1.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        finally:
            c1.close()
        init_db(copy_db)
        init_db(copy_db)
        backfill_confirmed_bounces(copy_db)
        second = backfill_confirmed_bounces(copy_db)
        c2 = sqlite3.connect(str(copy_db))
        try:
            after_cnt = c2.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        finally:
            c2.close()
        self.assertEqual(before_cnt, after_cnt)
        self.assertEqual(len(second), 0)

    def test_confirmed_bounce_updates_only_matching_job_and_excludes_from_applied(self) -> None:
        insert_job_if_new(self.settings.db_path, url="https://a.com/careers", company="A", role="Flutter", hr_email="careers@a.com")
        insert_job_if_new(self.settings.db_path, url="https://b.com/careers", company="B", role="Flutter", hr_email="careers@b.com")
        with get_conn(self.settings.db_path) as conn:
            a_id = conn.execute("SELECT id FROM jobs WHERE url = 'https://a.com/careers'").fetchone()["id"]
            b_id = conn.execute("SELECT id FROM jobs WHERE url = 'https://b.com/careers'").fetchone()["id"]
        update_job(self.settings.db_path, a_id, status="APPLIED_EMAIL")
        update_job(self.settings.db_path, b_id, status="APPLIED_EMAIL")
        self.assertEqual(count_applied_today(self.settings.db_path), 2)

        dsn_msg = EmailMessage()
        dsn_msg["From"] = "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"
        dsn_msg["Subject"] = "Delivery Status Notification (Failure)"
        dsn_msg["Date"] = "Sat, 26 Dec 2026 10:00:00 +0530"
        dsn_msg.set_content(
            "Address not found\n550 5.1.1 User unknown\nFinal-Recipient: rfc822; careers@a.com\n"
        )
        raw_bytes = dsn_msg.as_bytes()

        mock_imap = MagicMock()
        mock_imap.__enter__.return_value = mock_imap
        mock_imap.search.side_effect = lambda _charset, *args: ("OK", [b"1"]) if "mailer-daemon" in args else ("OK", [b""])
        mock_imap.fetch.return_value = ("OK", [(b"1 (RFC822)", raw_bytes)])

        with patch("mailer.imaplib.IMAP4_SSL", return_value=mock_imap):
            bounces_1 = check_bounces(self.settings, days=30, max_messages=200)
            bounces_2 = check_bounces(self.settings, days=30, max_messages=200)

        self.assertEqual(len(bounces_1), 1)
        self.assertEqual(bounces_1[0]["email"], "careers@a.com")
        self.assertEqual(len(bounces_2), 0)  # idempotent

        with get_conn(self.settings.db_path) as conn:
            st_a = conn.execute("SELECT status FROM jobs WHERE id = ?", (a_id,)).fetchone()["status"]
            st_b = conn.execute("SELECT status FROM jobs WHERE id = ?", (b_id,)).fetchone()["status"]
        self.assertEqual(st_a, "BOUNCED")
        self.assertEqual(st_b, "APPLIED_EMAIL")
        self.assertEqual(count_applied_today(self.settings.db_path), 1)

    def test_backfill_ignores_non_bounce_invalid_emails(self) -> None:
        insert_job_if_new(self.settings.db_path, url="https://c.com", company="C", role="Flutter", hr_email="careers@c.com")
        with get_conn(self.settings.db_path) as conn:
            c_id = conn.execute("SELECT id FROM jobs WHERE url = 'https://c.com'").fetchone()["id"]
        update_job(self.settings.db_path, c_id, status="APPLIED_EMAIL")
        mark_email_invalid(self.settings.db_path, "careers@c.com", reason="Manual block - not a bounce")
        updated = backfill_confirmed_bounces(self.settings.db_path)
        self.assertEqual(updated, [])
        with get_conn(self.settings.db_path) as conn:
            st_c = conn.execute("SELECT status FROM jobs WHERE id = ?", (c_id,)).fetchone()["status"]
        self.assertEqual(st_c, "APPLIED_EMAIL")

    def test_dashboard_excludes_bounced_from_applied_email(self) -> None:
        from dashboard import _load_db_data

        insert_job_if_new(self.settings.db_path, url="https://ok.com", company="OK Co", role="Flutter", hr_email="careers@ok.com")
        insert_job_if_new(self.settings.db_path, url="https://bad.com", company="Bad Co", role="Flutter", hr_email="careers@bad.com")
        with get_conn(self.settings.db_path) as conn:
            ok_id = conn.execute("SELECT id FROM jobs WHERE url = 'https://ok.com'").fetchone()["id"]
            bad_id = conn.execute("SELECT id FROM jobs WHERE url = 'https://bad.com'").fetchone()["id"]
        update_job(self.settings.db_path, ok_id, status="APPLIED_EMAIL")
        update_job(self.settings.db_path, bad_id, status="BOUNCED")

        data = _load_db_data(self.settings.db_path, self.settings.proofs_dir)
        by_id = {j["id"]: j for j in data["jobs"]}
        self.assertEqual(by_id[ok_id]["status"], "APPLIED_EMAIL")
        self.assertFalse(by_id[ok_id]["is_bounced"])
        self.assertEqual(by_id[bad_id]["status"], "BOUNCED")
        self.assertTrue(by_id[bad_id]["is_bounced"])


class TestPhase3CentralEmailVerification(unittest.TestCase):
    def setUp(self) -> None:
        clear_dns_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.settings = _make_settings(self.tmp_dir)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        clear_dns_cache()
        self.tmp.cleanup()

    def _patch_mx(self, side_effect=None, return_value=None):
        mock_resolver = MagicMock()
        if side_effect is not None:
            mock_resolver.resolve.side_effect = side_effect
        else:
            mock_resolver.resolve.return_value = return_value if return_value is not None else _mock_mx_answers()
        return patch("email_verifier.dns.resolver.Resolver", return_value=mock_resolver)

    def test_1_valid_recruiting_email_with_credible_source_and_mx(self) -> None:
        with self._patch_mx():
            res = verify_email(
                "careers@realcorp.in",
                source_url="https://realcorp.in/careers",
                evidence="mailto:https://realcorp.in/careers",
                db_path=self.settings.db_path,
            )
        self.assertEqual(res.classification, CLASS_VERIFIED_RECRUITING)
        self.assertTrue(res.send_allowed)
        self.assertEqual(res.mx_status, "MX_OK")

    def test_2_valid_generic_email_with_credible_source(self) -> None:
        with self._patch_mx():
            res = verify_email(
                "info@realcorp.in",
                source_url="https://realcorp.in/careers",
                evidence="mailto:https://realcorp.in/careers",
                db_path=self.settings.db_path,
            )
            res_hello = verify_email(
                "hello@realcorp.in",
                source_url="https://realcorp.in/careers",
                evidence="mailto:https://realcorp.in/careers",
                db_path=self.settings.db_path,
            )
        self.assertEqual(res.classification, CLASS_PUBLISHED_GENERIC)
        self.assertFalse(res.send_allowed)
        self.assertEqual(res_hello.classification, CLASS_PUBLISHED_GENERIC)
        self.assertFalse(res_hello.send_allowed)

    def test_3_no_mx_records(self) -> None:
        with self._patch_mx(side_effect=dns.resolver.NoAnswer()):
            res = verify_email("careers@nomx.example-real.org", source_url="https://nomx.example-real.org/careers")
        self.assertEqual(res.classification, CLASS_INVALID)
        self.assertEqual(res.mx_status, "NO_MX")
        self.assertFalse(res.send_allowed)

    def test_4_invalid_syntax(self) -> None:
        res = verify_email("not-an-email@@bad", source_url="https://realcorp.in/careers")
        self.assertEqual(res.classification, CLASS_INVALID)
        self.assertFalse(res.send_allowed)

    def test_5_placeholder_email(self) -> None:
        for bad in ("johndoe@work.com", "name@capgemini.com", "john@acme.com"):
            res = verify_email(bad, source_url="https://acme.com/careers")
            self.assertEqual(res.classification, CLASS_INVALID, bad)
            self.assertFalse(res.send_allowed, bad)

    def test_6_blocked_domain(self) -> None:
        res = verify_email("careers@example.com", source_url="https://example.com/careers")
        self.assertEqual(res.classification, CLASS_INVALID)
        self.assertFalse(res.send_allowed)

    def test_7_blocked_local_part(self) -> None:
        res = verify_email("noreply@realcorp.in", source_url="https://realcorp.in/careers")
        self.assertEqual(res.classification, CLASS_INVALID)
        self.assertFalse(res.send_allowed)

    def test_8_dns_timeout(self) -> None:
        with self._patch_mx(side_effect=dns.resolver.LifetimeTimeout()):
            res = verify_email("careers@slowdns.in", source_url="https://slowdns.in/careers")
        self.assertEqual(res.classification, CLASS_UNVERIFIED)
        self.assertEqual(res.mx_status, "TIMEOUT")
        self.assertFalse(res.send_allowed)

    def test_9_temporary_dns_failure(self) -> None:
        with self._patch_mx(side_effect=dns.resolver.NoNameservers()):
            res = verify_email("careers@servfail.in", source_url="https://servfail.in/careers")
        self.assertEqual(res.classification, CLASS_UNVERIFIED)
        self.assertEqual(res.mx_status, "SERVFAIL")
        self.assertFalse(res.send_allowed)

    def test_10_ignores_script_comment_and_hidden_emails(self) -> None:
        html = """
        <html>
          <body>
            <!-- careers@commented.in -->
            <script>var e = "hr@inscript.in";</script>
            <div style="display:none">jobs@hidden.in</div>
            <p>Contact <a href="mailto:hello@visible.in">hello@visible.in</a></p>
          </body>
        </html>
        """
        extracted = [e for e, _ in extract_emails_from_html(html, source_url="https://visible.in/careers")]
        self.assertNotIn("careers@commented.in", extracted)
        self.assertNotIn("hr@inscript.in", extracted)
        self.assertNotIn("jobs@hidden.in", extracted)
        self.assertIn("hello@visible.in", extracted)
        with self._patch_mx():
            self.assertIsNone(pick_verified_recruitment_email(html, source_url="https://visible.in/careers"))

    def test_11_no_credible_source(self) -> None:
        with self._patch_mx():
            res = verify_email("careers@realcorp.in", source_url="", evidence="")
        self.assertEqual(res.classification, CLASS_UNVERIFIED)
        self.assertFalse(res.send_allowed)

    def test_12_fallback_email_cannot_bypass_qa_gate(self) -> None:
        insert_job_if_new(self.settings.db_path, url="https://target.in/careers", company="Target", role="Flutter")
        with get_conn(self.settings.db_path) as conn:
            job_id = conn.execute("SELECT id FROM jobs WHERE url = 'https://target.in/careers'").fetchone()["id"]
        update_job(self.settings.db_path, job_id, status="QA_APPROVED")

        executor = ExecutorAgent(self.settings)
        fake_form = FormResult(status="FALLBACK_EMAIL", fallback_email="johndoe@work.com", error="No form")
        with patch("agents.executor_agent.apply_via_form", return_value=fake_form), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send, self._patch_mx():
            status = executor.execute(
                job_id=job_id,
                url="https://target.in/careers",
                hr_email="",
                draft=_make_draft(),
                dry_run=False,
            )
        self.assertEqual(status, "MANUAL_REVIEW")
        mock_send.assert_not_called()

    def test_13_send_cold_email_blocks_failed_verification(self) -> None:
        with patch("mailer.smtplib.SMTP_SSL") as mock_smtp:
            with self.assertRaises(RuntimeError):
                send_cold_email(
                    self.settings,
                    to_email="johndoe@work.com",
                    subject="Hi",
                    body="Body",
                    source_url="https://work.com/careers",
                )
            mock_smtp.assert_not_called()

    def test_14_send_cold_email_blocks_published_generic(self) -> None:
        with self._patch_mx(), patch("mailer.smtplib.SMTP_SSL") as mock_smtp:
            with self.assertRaises(RuntimeError):
                send_cold_email(
                    self.settings,
                    to_email="info@realcorp.in",
                    subject="Hi",
                    body="Body",
                    source_url="https://realcorp.in/contact",
                )
            mock_smtp.assert_not_called()

    def test_15_send_cold_email_allows_verified_recruiting_dry_run(self) -> None:
        with self._patch_mx(), patch("mailer.smtplib.SMTP_SSL") as mock_smtp:
            ok = send_cold_email(
                self.settings,
                to_email="careers@realcorp.in",
                subject="Flutter Developer Application",
                body="Hi Hiring Team,\n\nI am applying for Flutter Developer.",
                source_url="https://realcorp.in/careers",
                evidence="mailto:https://realcorp.in/careers",
                dry_run=True,
            )
        self.assertTrue(ok)
        mock_smtp.assert_not_called()

    def test_qa_agent_routes_bounced_and_generic_to_manual_review(self) -> None:
        mark_email_invalid(self.settings.db_path, "careers@bounced.in", reason="Gmail DSN: 550")
        qa = QAAgent(self.settings)
        res = qa.review(
            url="",
            company="Bounced Co",
            hr_email="careers@bounced.in",
            draft=_make_draft(),
            resume_text="Flutter developer 1 year",
            run_llm_audit=False,
        )
        self.assertFalse(res.approved)
        self.assertTrue(res.manual_review)


if __name__ == "__main__":
    unittest.main()
