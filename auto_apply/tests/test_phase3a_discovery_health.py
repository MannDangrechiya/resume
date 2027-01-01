from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from company_registry import enrich_registry_batch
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
    list_stale_executing_approvals,
    update_job,
    upsert_company,
)
from discover import record_provider_telemetry, run_verified_discovery
from discovery_providers import OfficialCareerPageProvider, ProviderStats, clear_url_cache
from execute_approved import execute_approved_requests, validate_approval_for_execution
from naukri_provider import NaukriProvider


def _mock_mx() -> MagicMock:
    m = MagicMock()
    rec = MagicMock()
    rec.exchange = "aspmx.l.google.com."
    m.resolve.return_value = [rec]
    return m


def _make_settings(tmp: Path, *, auto_send: bool = False) -> Settings:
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


class TestPhase3ADiscoveryHealthAndGuards(unittest.TestCase):
    def setUp(self) -> None:
        clear_url_cache()
        self.tmp = Path(tempfile.mkdtemp(prefix="p3a_health_"))
        self.settings = _make_settings(self.tmp)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        clear_url_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_zero_fetched_with_errors_is_never_recorded_as_success(self) -> None:
        stats = ProviderStats(provider="official_career_page", companies_scanned=20, listings_retrieved=0, errors=["HTTP 403", "HTTP 404"])
        record_provider_telemetry(self.settings.db_path, run_id="r1", stats=stats, summary={"inserted": 0}, duration_sec=1.0)
        with get_conn(self.settings.db_path) as conn:
            row = conn.execute("SELECT outcome, raw_fetched, errors_count FROM discovery_runs ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(row["outcome"], "ERROR")
        self.assertEqual(row["raw_fetched"], 0)
        self.assertEqual(row["errors_count"], 2)

    def test_2_accessible_page_with_no_jobs_is_empty_and_generic_page_creates_no_vacancy(self) -> None:
        html = """
        <html><body>
          <h1>Careers at GenericCo</h1>
          <p>We build Flutter apps. Email us at <a href="mailto:careers@genericco.in">careers@genericco.in</a></p>
        </body></html>
        """
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/html"}, text=html)

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        prov = OfficialCareerPageProvider([{"company": "GenericCo", "career_url": "https://genericco.in/careers"}], max_workers=1)
        vacs, stats = prov.discover(client=client)
        client.close()
        self.assertEqual(vacs, [])
        self.assertEqual(stats.outcome, "EMPTY")
        self.assertEqual(stats.errors, [])

    def test_3_distinct_error_classifications_403_429_captcha_timeout_dns_404_parse(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "s403" in u:
                return httpx.Response(403, text="Forbidden")
            if "s429" in u:
                return httpx.Response(429, text="Too many requests")
            if "s404" in u:
                return httpx.Response(404, text="Not found")
            if "scaptcha" in u:
                return httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body>Please verify you are human (cf-turnstile)</body></html>")
            if "stimeout" in u:
                raise httpx.ReadTimeout("timed out")
            if "sdns" in u:
                raise httpx.ConnectError("[Errno 11001] getaddrinfo failed")
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body></body></html>")

        sites = [
            {"company": "C403", "career_url": "https://s403.in/careers"},
            {"company": "C429", "career_url": "https://s429.in/careers"},
            {"company": "C404", "career_url": "https://s404.in/careers"},
            {"company": "CCap", "career_url": "https://scaptcha.in/careers"},
            {"company": "CTo", "career_url": "https://stimeout.in/careers"},
            {"company": "CDns", "career_url": "https://sdns.in/careers"},
        ]
        client = httpx.Client(transport=httpx.MockTransport(_handler))
        prov = OfficialCareerPageProvider(sites, max_workers=1, stop_on_block_threshold=0)
        vacs, stats = prov.discover(client=client)
        client.close()
        self.assertEqual(vacs, [])
        cats = {o["company_domain"]: o["error_category"] for o in stats.site_outcomes}
        self.assertEqual(cats["s403.in"], "HTTP_403_BLOCKED")
        self.assertEqual(cats["s429.in"], "HTTP_429_RATE_LIMITED")
        self.assertEqual(cats["s404.in"], "HTTP_404_NOT_FOUND")
        self.assertEqual(cats["scaptcha.in"], "CAPTCHA_OR_BOT_BLOCKED")
        self.assertEqual(cats["stimeout.in"], "TIMEOUT")
        self.assertEqual(cats["sdns.in"], "DNS_ERROR")

    def test_4_valid_specific_jobposting_parses_and_never_invents_email(self) -> None:
        html = """
        <html><head>
        <script type="application/ld+json">
        {"@type": "JobPosting", "title": "Junior Flutter Developer", "description": "0-1 yr Flutter & Dart",
         "url": "https://goodco.in/careers/flutter-1", "datePosted": "2027-01-01",
         "hiringOrganization": {"name": "GoodCo"},
         "jobLocation": {"address": {"addressLocality": "Ahmedabad", "addressRegion": "Gujarat", "addressCountry": "IN"}}}
        </script>
        </head><body><p>Apply now</p></body></html>
        """
        vacs = OfficialCareerPageProvider.parse_html(html, career_url="https://goodco.in/careers", company="GoodCo")
        self.assertEqual(len(vacs), 1)
        self.assertEqual(vacs[0].title, "Junior Flutter Developer")
        self.assertEqual(vacs[0].hr_email, "")

    def test_5_backoff_and_fair_rotation_prevent_starvation_and_reset_on_success(self) -> None:
        now_str = datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S%z")
        # Company 1: Ahmedabad, failed previously (in backoff or older), Company 2: later company never checked
        upsert_company(
            self.settings.db_path,
            company_domain="failfirst.in",
            name="FailFirst",
            city="Ahmedabad",
            career_url="https://failfirst.in/careers",
        )
        upsert_company(
            self.settings.db_path,
            company_domain="laterco.in",
            name="LaterCo",
            city="Pune",
            career_url="https://laterco.in/careers",
        )
        # Force failfirst.in to have a newer last_checked_at so laterco.in (older) or backed-off failfirst.in rotates
        with get_conn(self.settings.db_path) as conn:
            conn.execute("UPDATE companies SET last_checked_at = ? WHERE company_domain = 'failfirst.in'", (now_str,))
            conn.execute("UPDATE companies SET last_checked_at = '2026-01-01T00:00:00+0530' WHERE company_domain = 'laterco.in'")

        called_urls: list[str] = []

        def _fake_discover(self_prov, client=None):
            for s in self_prov.sites:
                called_urls.append(s["career_url"])
            if "failfirst.in" in called_urls[-1]:
                return [], ProviderStats(
                    provider="official_career_page",
                    companies_scanned=1,
                    errors=["HTTP 403"],
                    outcome="BLOCKED",
                    site_outcomes=[{"company_domain": "failfirst.in", "career_url": "https://failfirst.in/careers", "ok": False, "listings": 0, "error": "HTTP 403", "error_category": "HTTP_403_BLOCKED", "retryable": False, "status_code": 403}],
                )
            return [], ProviderStats(
                provider="official_career_page",
                companies_scanned=1,
                outcome="EMPTY",
                site_outcomes=[{"company_domain": "laterco.in", "career_url": "https://laterco.in/careers", "ok": True, "listings": 0, "error": "", "error_category": "", "retryable": False, "status_code": 200}],
            )

        with patch("discovery_providers.OfficialCareerPageProvider.discover", _fake_discover):
            run_verified_discovery(self.settings, max_career_sites=1)
            self.assertEqual(called_urls, ["https://laterco.in/careers"])

        with get_conn(self.settings.db_path) as conn:
            row = conn.execute("SELECT retry_count, next_retry_at, last_error FROM companies WHERE company_domain = 'laterco.in'").fetchone()
        self.assertEqual(row["retry_count"], 0)
        self.assertNotEqual(row["next_retry_at"], "")
        self.assertEqual(row["last_error"], "")

        # Now failfirst.in is eligible; when it fails 403, next_retry_at is set far in the future so it is skipped on next run
        with get_conn(self.settings.db_path) as conn:
            conn.execute("UPDATE companies SET next_retry_at = '' WHERE company_domain = 'failfirst.in'")
        with patch("discovery_providers.OfficialCareerPageProvider.discover", _fake_discover):
            run_verified_discovery(self.settings, max_career_sites=1)
            with get_conn(self.settings.db_path) as conn:
                ff = conn.execute("SELECT retry_count, next_retry_at, last_error_category FROM companies WHERE company_domain = 'failfirst.in'").fetchone()
            self.assertEqual(ff["retry_count"], 1)
            self.assertEqual(ff["last_error_category"], "HTTP_403_BLOCKED")
            self.assertTrue(ff["next_retry_at"] > now_str)

    def test_6_multiworker_and_sequential_stop_on_block_threshold_stop_new_scheduling(self) -> None:
        for i in range(10):
            upsert_company(
                self.settings.db_path,
                company_domain=f"blk{i}.in",
                name=f"Blk{i}",
                official_url=f"https://blk{i}.in",
                career_url=f"https://blk{i}.in/careers",
            )

        calls = 0

        def _fake_probe(official_url, **kwargs):
            nonlocal calls
            calls += 1
            return {
                "ok": False,
                "status_code": 403,
                "career_url": f"{official_url}/careers",
                "ats_provider": "",
                "ats_slug": "",
                "verified": False,
                "verification_status": "UNVERIFIED",
                "reason": "HTTP 403",
                "error": "HTTP 403",
                "confidence": 0,
            }

        with patch("company_registry.probe_company_official_site", side_effect=_fake_probe):
            res_seq = enrich_registry_batch(self.settings.db_path, limit=10, workers=1, stop_on_block_threshold=3, force=True)
            seq_calls = calls
            calls = 0
            res_par = enrich_registry_batch(self.settings.db_path, limit=10, workers=2, stop_on_block_threshold=3, force=True)
            par_calls = calls

        self.assertTrue(res_seq["stopped_early"])
        self.assertTrue(res_par["stopped_early"])
        self.assertEqual(seq_calls, 3)
        self.assertLessEqual(par_calls, 4)

    def test_7_naukri_spa_shell_captcha_and_valid_fixture_classification(self) -> None:
        # 1) HTTP 200 SPA shell must NOT be reported as EMPTY
        spa_html = '<html><body><div id="root"></div><script src="https://static.naukimg.com/app.js"></script></body></html>'
        client_spa = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, headers={"content-type": "text/html"}, text=spa_html)))
        vacs_spa, st_spa = NaukriProvider(queries=[("flutter", "ahmedabad")], rate_limit_sec=0).discover(client=client_spa)
        client_spa.close()
        self.assertEqual(vacs_spa, [])
        self.assertEqual(st_spa.outcome, "ERROR")
        self.assertEqual(st_spa.error_category, "SPA_SHELL_UNSUPPORTED")

        # 2) CAPTCHA / 403 -> BLOCKED without retrying further queries
        q_calls = 0
        def _blk_handler(_r: httpx.Request) -> httpx.Response:
            nonlocal q_calls
            q_calls += 1
            return httpx.Response(403, text="Access Denied - verify you are human")

        client_blk = httpx.Client(transport=httpx.MockTransport(_blk_handler))
        vacs_blk, st_blk = NaukriProvider(queries=[("flutter", "ahmedabad"), ("flutter", "pune")], rate_limit_sec=0).discover(client=client_blk)
        client_blk.close()
        self.assertEqual(vacs_blk, [])
        self.assertEqual(st_blk.outcome, "BLOCKED")
        self.assertEqual(q_calls, 1)

        # 3) Valid public JSON fixture parses cleanly
        payload = {
            "jobDetails": [
                {
                    "title": "Junior Flutter Developer",
                    "companyName": "FixtureTech",
                    "jdURL": "/job-listings-junior-flutter-fixturetech-123",
                    "jobId": "123",
                    "jobDescription": "Flutter Dart Firebase",
                    "createdDate": "2027-01-01",
                    "placeholders": [{"type": "location", "label": "Ahmedabad"}],
                }
            ]
        }
        parsed = NaukriProvider.parse_response(payload, search_location="Ahmedabad")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].title, "Junior Flutter Developer")

    def test_8_live_execution_blocks_without_fresh_revalidator_and_stale_executing_is_readonly(self) -> None:
        live_settings = _make_settings(self.tmp, auto_send=True)
        insert_job_if_new(live_settings.db_path, url="https://realco.in/careers/1", company="RealCo", role="Flutter", hr_email="careers@realco.in")
        with get_conn(live_settings.db_path) as conn:
            jid = int(conn.execute("SELECT id FROM jobs").fetchone()["id"])
        chash = compute_application_hash(
            channel="EMAIL",
            target="careers@realco.in",
            subject="Flutter",
            preview_text="Body",
            cover_letter="",
            resume_path=str(live_settings.resume_pdf_path),
            answers_json="",
        )
        update_job(live_settings.db_path, jid, status="AWAITING_APPROVAL", email_source_url="https://realco.in/careers/1", email_evidence="mailto:https://realco.in/careers/1")
        req_id = create_approval_request(
            live_settings.db_path,
            job_id=jid,
            channel="EMAIL",
            target="careers@realco.in",
            subject="Flutter",
            preview_text="Body",
            content_hash=chash,
            resume_path=str(live_settings.resume_pdf_path),
        )
        decide_approval_request(live_settings.db_path, req_id, approved=True)

        # Live execution when revalidator fails closed (e.g., network/source unavailable) leaves APPROVED intact
        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send, patch(
            "revalidator.fetch_with_retry", side_effect=httpx.ConnectError("offline")
        ):
            outcomes = execute_approved_requests(live_settings, request_ids=[req_id], execute_live=True)
        self.assertEqual(outcomes[0]["status"], "BLOCKED")
        self.assertIn("SOURCE_UNAVAILABLE", outcomes[0]["reason"])
        mock_send.assert_not_called()
        with get_conn(live_settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT status FROM approval_requests WHERE id = ?", (req_id,)).fetchone()[0], "APPROVED")

        # Claim -> EXECUTING -> read-only stale reporting never retries or mutates
        ok_claim, _ = claim_approval_for_execution(live_settings.db_path, req_id, expected_hash=chash)
        self.assertTrue(ok_claim)
        stale = list_stale_executing_approvals(live_settings.db_path, stale_after_minutes=0)
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["request_id"], req_id)
        self.assertTrue(stale[0]["is_stale"])
        with get_conn(live_settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT status FROM approval_requests WHERE id = ?", (req_id,)).fetchone()[0], "EXECUTING")


if __name__ == "__main__":
    unittest.main()
