from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from config import Settings
from db import (
    IST,
    compute_application_hash,
    create_approval_request,
    decide_approval_request,
    get_conn,
    init_db,
    insert_job_if_new,
    update_job,
)
from execute_approved import build_parser, execute_approved_requests
from revalidator import RevalidationResult, revalidate_approved_request


def _mock_mx() -> MagicMock:
    m = MagicMock()
    rec = MagicMock()
    rec.exchange = "aspmx.l.google.com."
    m.resolve.return_value = [rec]
    return m


def _make_settings(tmp: Path, *, auto_send: bool = True, auto_submit: bool = True) -> Settings:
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


def _seed_job_and_approval(
    settings: Settings,
    *,
    url: str = "https://boards.greenhouse.io/acmecorp/jobs/101",
    company: str = "AcmeCorp",
    role: str = "Junior Flutter Developer",
    channel: str = "FORM",
    target: str = "https://boards.greenhouse.io/acmecorp/jobs/101",
    hr_email: str = "",
    email_source_url: str = "",
    email_evidence: str = "",
    email_confidence: str = "",
    ats_provider: str = "greenhouse",
    ats_job_id: str = "101",
    career_page_url: str = "https://boards.greenhouse.io/acmecorp",
) -> tuple[dict, dict, str]:
    insert_job_if_new(settings.db_path, url=url, company=company, role=role, hr_email=hr_email)
    with get_conn(settings.db_path) as conn:
        jid = int(conn.execute("SELECT id FROM jobs WHERE url = ?", (url,)).fetchone()["id"])
        conn.execute(
            """
            UPDATE jobs
            SET status = 'AWAITING_APPROVAL',
                ats_provider = ?,
                ats_job_id = ?,
                career_page_url = ?,
                official_listing_url = ?,
                application_url = ?,
                email_source_url = ?,
                email_evidence = ?,
                email_confidence = ?
            WHERE id = ?
            """,
            (
                ats_provider,
                ats_job_id,
                career_page_url,
                url,
                url if channel == "FORM" else "",
                email_source_url,
                email_evidence,
                email_confidence,
                jid,
            ),
        )
    chash = compute_application_hash(
        channel=channel,
        target=target.lower() if channel == "EMAIL" else target,
        subject="Flutter Developer" if channel == "EMAIL" else "",
        preview_text="Applying for Flutter Developer",
        cover_letter="",
        resume_path=str(settings.resume_pdf_path),
        answers_json="",
    )
    req_id = create_approval_request(
        settings.db_path,
        job_id=jid,
        channel=channel,
        target=target,
        subject="Flutter Developer" if channel == "EMAIL" else "",
        preview_text="Applying for Flutter Developer",
        content_hash=chash,
        resume_path=str(settings.resume_pdf_path),
    )
    decide_approval_request(settings.db_path, req_id, approved=True)
    with get_conn(settings.db_path) as conn:
        req = dict(conn.execute("SELECT * FROM approval_requests WHERE id = ?", (req_id,)).fetchone())
        job = dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone())
    return req, job, chash


class TestPhase4ARevalidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="p4a_reval_"))
        self.settings = _make_settings(self.tmp)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_active_matching_ats_vacancy_and_form_target_returns_fresh_valid(self) -> None:
        req, job, chash = _seed_job_and_approval(self.settings)
        gh_payload = {
            "jobs": [
                {
                    "id": 101,
                    "title": "Junior Flutter Developer",
                    "absolute_url": "https://boards.greenhouse.io/acmecorp/jobs/101",
                    "location": {"name": "Ahmedabad, India"},
                    "content": "0-1 years Flutter Dart Firebase",
                    "updated_at": "2027-01-01T10:00:00Z",
                }
            ]
        }
        client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=gh_payload)))
        res = revalidate_approved_request(self.settings, req, job, client=client)
        client.close()
        self.assertEqual(res.outcome, "FRESH_VALID")
        ok, _ = res.is_valid_for(request_id=req["id"], job_id=job["id"], destination=req["target"], content_hash=chash)
        self.assertTrue(ok)

    def test_2_same_company_different_job_identity_and_target_mismatch_fail(self) -> None:
        req, job, _ = _seed_job_and_approval(self.settings)
        # Same company, different title/ID
        gh_diff = {
            "jobs": [
                {
                    "id": 101,
                    "title": "Staff Backend Go Engineer",
                    "absolute_url": "https://boards.greenhouse.io/acmecorp/jobs/101",
                    "location": {"name": "Ahmedabad, India"},
                    "content": "Go Kubernetes 6+ years",
                }
            ]
        }
        client1 = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=gh_diff)))
        res1 = revalidate_approved_request(self.settings, req, job, client=client1)
        client1.close()
        self.assertEqual(res1.outcome, "IDENTITY_MISMATCH")

        # Changed application_url target
        gh_target = {
            "jobs": [
                {
                    "id": 101,
                    "title": "Junior Flutter Developer",
                    "absolute_url": "https://boards.greenhouse.io/acmecorp/jobs/999",
                    "location": {"name": "Ahmedabad, India"},
                    "content": "0-1 years Flutter Dart",
                }
            ]
        }
        client2 = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=gh_target)))
        res2 = revalidate_approved_request(self.settings, req, job, client=client2)
        client2.close()
        self.assertEqual(res2.outcome, "TARGET_MISMATCH")

    def test_3_closed_removed_404_irrelevant_senior_and_generic_career_page_fail(self) -> None:
        # 1) Generic /careers page
        req_g, job_g, _ = _seed_job_and_approval(
            self.settings,
            url="https://acmecorp.in/careers",
            target="https://acmecorp.in/careers",
            ats_provider="",
            ats_job_id="",
            career_page_url="https://acmecorp.in/careers",
        )
        client_g = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body><h1>Careers</h1></body></html>")))
        res_g = revalidate_approved_request(self.settings, req_g, job_g, client=client_g)
        client_g.close()
        self.assertEqual(res_g.outcome, "GENERIC_OR_INSUFFICIENT_EVIDENCE")

        # 2) Removed ATS job (not in feed) & 404
        req_a, job_a, _ = _seed_job_and_approval(
            self.settings,
            url="https://boards.greenhouse.io/acmecorp/jobs/202",
            target="https://boards.greenhouse.io/acmecorp/jobs/202",
            ats_job_id="202",
        )
        client_empty = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"jobs": []})))
        self.assertEqual(revalidate_approved_request(self.settings, req_a, job_a, client=client_empty).outcome, "VACANCY_NOT_FOUND")
        client_empty.close()

        client_404 = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(404, text="Not found")))
        self.assertEqual(revalidate_approved_request(self.settings, req_a, job_a, client=client_404).outcome, "VACANCY_NOT_FOUND")
        client_404.close()

        # 3) Closed text on official page
        req_c, job_c, _ = _seed_job_and_approval(
            self.settings,
            url="https://closedcorp.in/careers/flutter-1",
            company="ClosedCorp",
            target="https://closedcorp.in/careers/flutter-1",
            ats_provider="",
            ats_job_id="",
            career_page_url="https://closedcorp.in/careers",
        )
        client_c = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body><h1>Junior Flutter Developer</h1><p>This position is no longer accepting applications.</p><form></form></body></html>")))
        self.assertEqual(revalidate_approved_request(self.settings, req_c, job_c, client=client_c).outcome, "CLOSED_OR_INACTIVE")
        client_c.close()

        # 4) Redirect to homepage
        def _redir_handler(r: httpx.Request) -> httpx.Response:
            if str(r.url).endswith("/flutter-1"):
                return httpx.Response(302, headers={"Location": "https://closedcorp.in/"})
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body>Home</body></html>")

        client_r = httpx.Client(transport=httpx.MockTransport(_redir_handler), follow_redirects=True)
        self.assertEqual(revalidate_approved_request(self.settings, req_c, job_c, client=client_r).outcome, "TARGET_MISMATCH")
        client_r.close()

    def test_4_email_revalidation_passes_when_published_and_fails_when_removed_or_manual_only(self) -> None:
        req, job, chash = _seed_job_and_approval(
            self.settings,
            url="https://realcorp.in/careers/flutter-dev",
            company="RealCorp",
            channel="EMAIL",
            target="careers@realcorp.in",
            hr_email="careers@realcorp.in",
            email_source_url="https://realcorp.in/careers/flutter-dev",
            email_evidence="mailto:https://realcorp.in/careers/flutter-dev",
            ats_provider="",
            ats_job_id="",
            career_page_url="https://realcorp.in/careers",
        )
        html_ok = '<html><body><h1>Junior Flutter Developer</h1><p>Apply at <a href="mailto:careers@realcorp.in">careers@realcorp.in</a></p></body></html>'
        client_ok = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, headers={"content-type": "text/html"}, text=html_ok)))
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            res_ok = revalidate_approved_request(self.settings, req, job, client=client_ok)
        client_ok.close()
        self.assertEqual(res_ok.outcome, "FRESH_VALID")
        ok, _ = res_ok.is_valid_for(request_id=req["id"], job_id=job["id"], destination="careers@realcorp.in", content_hash=chash)
        self.assertTrue(ok)

        # Recipient removed/changed on page -> CHANNEL_CHANGED
        html_changed = '<html><body><h1>Junior Flutter Developer</h1><p>Apply at <a href="mailto:talent@realcorp.in">talent@realcorp.in</a></p></body></html>'
        client_chg = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, headers={"content-type": "text/html"}, text=html_changed)))
        res_chg = revalidate_approved_request(self.settings, req, job, client=client_chg)
        client_chg.close()
        self.assertEqual(res_chg.outcome, "CHANNEL_CHANGED")

        # Manual-verified label alone cannot bypass missing/aggregator source
        req_m, job_m, _ = _seed_job_and_approval(
            self.settings,
            url="https://www.simplyhired.co.in/job/abc",
            company="AggCo",
            channel="EMAIL",
            target="careers@aggco.in",
            hr_email="careers@aggco.in",
            email_source_url="https://www.simplyhired.co.in/job/abc",
            email_evidence="manual_verified",
            email_confidence="MANUAL_VERIFIED",
            ats_provider="",
            ats_job_id="",
            career_page_url="",
        )
        res_m = revalidate_approved_request(self.settings, req_m, job_m)
        self.assertEqual(res_m.outcome, "UNSUPPORTED_SOURCE")

    def test_5_blocking_timeout_exception_and_expiry_fail_closed_without_mutating_approval(self) -> None:
        req, job, chash = _seed_job_and_approval(self.settings)

        for status_code in (403, 429):
            cl = httpx.Client(transport=httpx.MockTransport(lambda _r, sc=status_code: httpx.Response(sc, text="Blocked")))
            self.assertEqual(revalidate_approved_request(self.settings, req, job, client=cl).outcome, "BLOCKED_OR_RATE_LIMITED")
            cl.close()

        def _timeout(_r: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        cl_to = httpx.Client(transport=httpx.MockTransport(_timeout))
        self.assertEqual(revalidate_approved_request(self.settings, req, job, client=cl_to).outcome, "SOURCE_UNAVAILABLE")
        cl_to.close()

        # Exception inside revalidator fails closed
        with patch("revalidator.detect_ats_from_url", side_effect=RuntimeError("boom")):
            res_err = revalidate_approved_request(self.settings, req, job)
        self.assertEqual(res_err.outcome, "REVALIDATION_ERROR")

        # Expiry window enforced
        past = datetime.now(IST) - timedelta(seconds=10)
        expired = RevalidationResult(
            outcome="FRESH_VALID",
            reason="ok",
            checked_at=past.strftime("%Y-%m-%dT%H:%M:%S%z"),
            source_checked=req["target"],
            channel_checked="FORM",
            canonical_vacancy_id="101",
            canonical_destination=req["target"],
            is_fresh=True,
            request_id=req["id"],
            job_id=job["id"],
            content_hash=chash,
            expires_at=past.strftime("%Y-%m-%dT%H:%M:%S%z"),
        )
        ok_exp, reason_exp = expired.is_valid_for(request_id=req["id"], job_id=job["id"], destination=req["target"], content_hash=chash)
        self.assertFalse(ok_exp)
        self.assertIn("expired", reason_exp.lower())

        # Blocked revalidation leaves approval APPROVED and creates zero events/followups
        with patch("revalidator.fetch_with_retry", return_value=httpx.Response(403, text="Forbidden")), patch(
            "agents.executor_agent.apply_via_form"
        ) as mock_form:
            out = execute_approved_requests(self.settings, request_ids=[req["id"]], execute_live=True)
        self.assertEqual(out[0]["status"], "BLOCKED")
        mock_form.assert_not_called()
        with get_conn(self.settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT status FROM approval_requests WHERE id = ?", (req["id"],)).fetchone()[0], "APPROVED")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM follow_ups").fetchone()[0], 0)

    def test_6_cli_has_no_mock_revalidator_option(self) -> None:
        parser = build_parser()
        opt_strings = {opt for action in parser._actions for opt in action.option_strings}
        self.assertNotIn("--revalidator", opt_strings)
        self.assertNotIn("--skip-revalidation", opt_strings)
        self.assertNotIn("--mock-revalidation", opt_strings)


if __name__ == "__main__":
    unittest.main()
