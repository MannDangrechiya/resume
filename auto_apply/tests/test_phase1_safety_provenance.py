from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import dns.resolver

import form_applier
from agents.executor_agent import ExecutorAgent
from agents.qa_agent import QAAgent
from agents.tailor_agent import TailorAgent
from config import BASE_DIR, Settings
from db import get_conn, init_db, insert_job_if_new, mark_email_invalid, update_job
from email_verifier import (
    CLASS_BOUNCED,
    CLASS_INVALID,
    CLASS_PUBLISHED_GENERIC,
    CLASS_UNVERIFIED,
    CLASS_VERIFIED_RECRUITING,
    clear_dns_cache,
    verify_email,
)
from tailor import TailoredApplication


def _mock_mx() -> MagicMock:
    m = MagicMock()
    rec = MagicMock()
    rec.exchange = "aspmx.l.google.com."
    m.resolve.return_value = [rec]
    return m


def _make_settings(tmp: Path) -> Settings:
    resume = tmp / "Resume_Test.pdf"
    resume.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
    return Settings(
        gemini_api_key="test-key",
        gmail_address="test@example.com",
        gmail_app_password="",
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


def _draft(company: str = "RealCo") -> TailoredApplication:
    return TailoredApplication(
        match_score=9,
        should_apply=True,
        skip_reason="",
        application_message=f"Flutter developer applying to {company} with 1 year experience.",
        email_subject=f"Junior Flutter Developer at {company} - Mann Dangrechiya",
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


class TestPhase1SafetyProvenanceAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        clear_dns_cache()
        self.tmp = Path(tempfile.mkdtemp(prefix="p1_safety_"))
        self.settings = _make_settings(self.tmp)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        clear_dns_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_no_domain_pattern_email_generation_exists(self) -> None:
        self.assertFalse(hasattr(form_applier, "_construct_verified_hr_email"))
        self.assertFalse(hasattr(form_applier, "HR_CANDIDATE_PREFIXES"))
        extracted = form_applier._extract_verified_hr_email(
            "<html><body><p>Welcome to Example Corp</p></body></html>",
            source_url="https://realcorp.in/careers",
            db_path=self.settings.db_path,
        )
        self.assertEqual(extracted, "")

    def test_2_arbitrary_https_plus_mx_and_weak_labels_fail_closed(self) -> None:
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            # Arbitrary HTTPS + MX_OK without structured extraction evidence
            res_empty = verify_email("careers@realcorp.in", source_url="https://realcorp.in/careers", evidence="")
            self.assertEqual(res_empty.classification, CLASS_UNVERIFIED)
            self.assertFalse(res_empty.send_allowed)

            # Non-recruiting URL even with visible_text extraction
            res_about = verify_email(
                "careers@realcorp.in",
                source_url="https://realcorp.in/about-us",
                evidence="visible_text:https://realcorp.in/about-us",
            )
            self.assertEqual(res_about.classification, CLASS_UNVERIFIED)
            self.assertFalse(res_about.send_allowed)

            # Weak labels must never auto-verify
            for weak_ev in ("companies_xlsx", "manual_dashboard", "curated", "curated_verified", "direct_form_page", "qa_approved_job", "err_no_form_domain_candidate"):
                res_weak = verify_email(
                    "careers@realcorp.in",
                    source_url="https://realcorp.in/careers",
                    evidence=weak_ev,
                )
                self.assertEqual(res_weak.classification, CLASS_UNVERIFIED, weak_ev)
                self.assertFalse(res_weak.send_allowed, weak_ev)

            # Aggregator URLs must fail closed even with mailto extraction
            for agg_url in (
                "https://www.simplyhired.co.in/job/123",
                "https://www.naukri.com/job-listings-123",
                "https://www.linkedin.com/jobs/view/123",
                "https://in.indeed.com/viewjob?jk=123",
            ):
                res_agg = verify_email(
                    "careers@realcorp.in",
                    source_url=agg_url,
                    evidence=f"mailto:{agg_url}",
                )
                self.assertEqual(res_agg.classification, CLASS_UNVERIFIED, agg_url)
                self.assertFalse(res_agg.send_allowed, agg_url)

    def test_3_evidenced_official_recruiting_email_and_manual_verified_pass(self) -> None:
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            res_dom = verify_email(
                "careers@realcorp.in",
                source_url="https://realcorp.in/careers",
                evidence="mailto:https://realcorp.in/careers",
                db_path=self.settings.db_path,
            )
            self.assertEqual(res_dom.classification, CLASS_VERIFIED_RECRUITING)
            self.assertTrue(res_dom.send_allowed)
            self.assertEqual(res_dom.extraction_method, "mailto")
            self.assertTrue(res_dom.recruiting_context)

            res_manual = verify_email(
                "careers@realcorp.in",
                source_url="https://realcorp.in/about",
                evidence="manual_verified",
                manual_verified=True,
                db_path=self.settings.db_path,
            )
            self.assertEqual(res_manual.classification, CLASS_VERIFIED_RECRUITING)
            self.assertTrue(res_manual.send_allowed)
            self.assertTrue(res_manual.manual_verified)

    def test_4_mx_syntax_bounce_and_generic_email_behavior(self) -> None:
        res_syn = verify_email("bad@@email", source_url="https://realcorp.in/careers", evidence="mailto:https://realcorp.in/careers")
        self.assertEqual(res_syn.classification, CLASS_INVALID)
        self.assertFalse(res_syn.send_allowed)

        with patch("email_verifier.dns.resolver.Resolver") as mock_res:
            mock_res.return_value.resolve.side_effect = dns.resolver.NXDOMAIN()
            res_mx = verify_email("careers@missing.in", source_url="https://missing.in/careers", evidence="mailto:https://missing.in/careers")
            self.assertEqual(res_mx.classification, CLASS_INVALID)
            self.assertEqual(res_mx.mx_status, "NXDOMAIN")
            self.assertFalse(res_mx.send_allowed)

        mark_email_invalid(self.settings.db_path, "careers@bounced.in", reason="550 5.1.1 User unknown")
        res_bounce = verify_email(
            "careers@bounced.in",
            source_url="https://bounced.in/careers",
            evidence="mailto:https://bounced.in/careers",
            db_path=self.settings.db_path,
        )
        self.assertEqual(res_bounce.classification, CLASS_BOUNCED)
        self.assertFalse(res_bounce.send_allowed)

        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            for prefix in ("info", "sales", "support"):
                res_gen = verify_email(
                    f"{prefix}@realcorp.in",
                    source_url="https://realcorp.in/careers",
                    evidence="visible_text:https://realcorp.in/careers",
                )
                self.assertEqual(res_gen.classification, CLASS_PUBLISHED_GENERIC)
                self.assertFalse(res_gen.send_allowed)

    def test_5_no_form_no_email_produces_manual_review_without_inventing_recipient(self) -> None:
        html_no_form = "<html><body><h1>Flutter Developer</h1><p>Apply on our portal.</p></body></html>"

        fake_page = MagicMock()
        fake_page.url = "https://realcorp.in/careers/flutter"
        fake_page.content.return_value = html_no_form
        fake_page.inner_text.return_value = "Flutter Developer Apply on our portal."

        empty_loc = MagicMock()
        empty_loc.count.return_value = 0
        empty_loc.first = empty_loc
        fake_page.locator.return_value = empty_loc

        fake_browser = MagicMock()
        fake_context = MagicMock()
        fake_context.new_page.return_value = fake_page
        fake_browser.new_context.return_value = fake_context

        fake_pw = MagicMock()
        fake_pw.chromium.launch.return_value = fake_browser
        fake_pw_cm = MagicMock()
        fake_pw_cm.__enter__.return_value = fake_pw
        fake_pw_cm.__exit__.return_value = False

        with patch("form_applier.sync_playwright", return_value=fake_pw_cm):
            res = form_applier.apply_via_form(
                self.settings,
                job_id=99,
                url="https://realcorp.in/careers/flutter",
                message="Applying for Flutter Developer",
                dry_run=True,
            )
        self.assertEqual(res.status, "MANUAL_REVIEW")
        self.assertEqual(res.error_code, "ERR_NO_FORM")
        self.assertEqual(res.fallback_email, "")

    def test_6_official_form_only_does_not_invent_email(self) -> None:
        insert_job_if_new(self.settings.db_path, url="https://formonly.in/careers/1", company="FormOnly", role="Flutter")
        with get_conn(self.settings.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs WHERE url = 'https://formonly.in/careers/1'").fetchone()["id"]
        update_job(self.settings.db_path, jid, status="QA_APPROVED")

        executor = ExecutorAgent(self.settings)
        ok_form = form_applier.FormResult(status="APPLIED_FORM", proof_path="proof.png")
        with patch("agents.executor_agent.apply_via_form", return_value=ok_form), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send:
            st = executor.execute(
                job_id=jid,
                url="https://formonly.in/careers/1",
                hr_email="",
                draft=_draft("FormOnly"),
                dry_run=False,
            )
        self.assertEqual(st, "AWAITING_APPROVAL")
        mock_send.assert_not_called()
        with get_conn(self.settings.db_path) as conn:
            row = conn.execute("SELECT hr_email FROM jobs WHERE id = ?", (jid,)).fetchone()
            req = conn.execute("SELECT channel, target FROM approval_requests WHERE job_id = ?", (jid,)).fetchone()
        self.assertEqual(row["hr_email"], "")
        self.assertEqual(req["channel"], "FORM")
        self.assertEqual(req["target"], "https://formonly.in/careers/1")

    def test_7_tailor_agent_never_clones_across_companies_and_caches_exact_same_job(self) -> None:
        agent = TailorAgent(self.settings)
        agent._resume_text = "Flutter Dart 1 year experience"

        calls: list[str] = []

        def _fake_tailor(settings, *, resume_text, company, role, job_url, job_snippet=""):
            calls.append(company)
            return _draft(company)

        with patch("agents.tailor_agent.tailor_job", side_effect=_fake_tailor):
            d1 = agent.draft(
                job_id=1,
                company="Alpha Tech",
                role="Flutter Developer",
                job_url="https://shared.example.in/jobs",
                job_snippet="",
            )
            d2 = agent.draft(
                job_id=2,
                company="Alpha Tech Solutions",
                role="Flutter Developer",
                job_url="https://shared.example.in/jobs",
                job_snippet="",
            )
            # Exact same job_id + inputs hits cache
            d1_repeat = agent.draft(
                job_id=1,
                company="Alpha Tech",
                role="Flutter Developer",
                job_url="https://shared.example.in/jobs",
                job_snippet="",
            )
            # Changing snippet invalidates cache
            d1_new_snippet = agent.draft(
                job_id=1,
                company="Alpha Tech",
                role="Flutter Developer",
                job_url="https://shared.example.in/jobs",
                job_snippet="Updated JD with Riverpod",
            )

        self.assertEqual(calls, ["Alpha Tech", "Alpha Tech Solutions", "Alpha Tech"])
        self.assertIn("Alpha Tech", d1.application_message)
        self.assertIn("Alpha Tech Solutions", d2.application_message)
        self.assertEqual(d1.application_message, d1_repeat.application_message)
        self.assertIn("Alpha Tech", d1_new_snippet.application_message)

    def test_8_legacy_unprovenanced_contacts_fail_closed_without_mutating_prod(self) -> None:
        real_db = BASE_DIR / "state.db"
        if not real_db.exists():
            self.skipTest("Production state.db not present")
        copy_db = self.tmp / "prod_copy.db"
        src = sqlite3.connect(f"file:{real_db}?mode=ro", uri=True)
        dst = sqlite3.connect(str(copy_db))
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()

        with get_conn(copy_db) as conn:
            legacy_row = conn.execute(
                """
                SELECT id, url, company, hr_email, email_source_url, email_evidence, email_confidence
                FROM jobs
                WHERE TRIM(COALESCE(hr_email, '')) != ''
                  AND TRIM(COALESCE(email_evidence, '')) = ''
                LIMIT 1
                """
            ).fetchone()
        if legacy_row is None:
            self.skipTest("No legacy unprovenanced email rows found in copy")

        copy_settings = _make_settings(self.tmp)
        copy_settings = Settings(
            **{**copy_settings.__dict__, "db_path": copy_db}
        )
        qa = QAAgent(copy_settings)
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            qa_res = qa.review(
                url=str(legacy_row["url"] or ""),
                company=str(legacy_row["company"] or ""),
                hr_email=str(legacy_row["hr_email"] or ""),
                draft=_draft(str(legacy_row["company"] or "Legacy")),
                resume_text="Flutter developer 1 year",
                run_llm_audit=False,
                email_evidence=str(legacy_row["email_evidence"] or ""),
                email_source_url=str(legacy_row["email_source_url"] or ""),
                manual_verified=(str(legacy_row["email_confidence"] or "") == "MANUAL_VERIFIED"),
            )
        self.assertFalse(qa_res.approved)

        jid = int(legacy_row["id"])
        update_job(copy_db, jid, status="QA_APPROVED")
        executor = ExecutorAgent(copy_settings)
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send:
            st = executor.execute(
                job_id=jid,
                url=str(legacy_row["url"] or ""),
                hr_email=str(legacy_row["hr_email"] or ""),
                draft=_draft(str(legacy_row["company"] or "Legacy")),
                dry_run=False,
            )
        self.assertEqual(st, "MANUAL_REVIEW")
        mock_send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
