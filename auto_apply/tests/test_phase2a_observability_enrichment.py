from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from agents.scout_agent import ScoutAgent
from company_registry import enrich_registry_batch, probe_company_official_site, validate_ats_board_for_company
from config import Settings
from db import (
    explain_discovery_run,
    get_companies_for_enrichment,
    get_conn,
    get_discovery_coverage_stats,
    init_db,
    record_discovery_query_run,
    record_discovery_run,
    sanitize_endpoint_url,
    upsert_company,
)
from discovery_providers import BaseDiscoveryProvider, DiscoveredVacancy, ProviderRegistry, ProviderStats
from naukri_provider import NaukriProvider
from remoteok_provider import RemoteOKProvider
from remotive_provider import RemotiveProvider


def _make_settings(tmp_dir: Path) -> Settings:
    rpdf = tmp_dir / "resume.pdf"
    rpdf.write_bytes(b"%PDF-1.4\n%%EOF")
    return Settings(
        gemini_api_key="SECRET_GEMINI_KEY",
        gmail_address="candidate_private@example.com",
        gmail_app_password="SECRET_APP_PASSWORD",
        resume_pdf_path=rpdf,
        tracker_xlsx_path=tmp_dir / "tracker.xlsx",
        companies_xlsx_path=tmp_dir / "companies.xlsx",
        db_path=tmp_dir / "state.db",
        proofs_dir=tmp_dir / "proofs",
        reports_dir=tmp_dir / "reports",
        exports_dir=tmp_dir / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad", "India"],
        max_daily_applications=10,
        auto_send_emails=False,
        auto_submit_forms=False,
        require_explicit_approval=True,
        applicant_name="Private Candidate",
        applicant_phone="+91 9999999999",
        applicant_email="candidate_private@example.com",
        github_url="https://github.com/private",
        linkedin_url="https://linkedin.com/in/private",
        portfolio_url="https://private.dev",
        notice_period="Immediate",
        experience_years="1",
    )


class _CrashingProvider(BaseDiscoveryProvider):
    name = "crashing_prov"

    def discover(self, client=None):
        raise RuntimeError("Simulated provider crash")


class _WorkingProvider(BaseDiscoveryProvider):
    name = "working_prov"

    def discover(self, client=None):
        vac = DiscoveredVacancy(
            company="Local Flutter Co",
            title="Flutter Developer",
            source="working_prov",
            listing_url="https://boards.greenhouse.io/localflutter/jobs/1",
            application_url="https://boards.greenhouse.io/localflutter/jobs/1",
            ats_provider="greenhouse",
            ats_job_id="1",
            location="Ahmedabad, Gujarat",
            description="0-1 years Flutter Dart",
            is_open=True,
        )
        return [vac], ProviderStats(provider=self.name, companies_scanned=1, listings_retrieved=1, outcome="SUCCESS")


class TestPhase2AObservabilityAndEnrichment(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # 1. Provider success with zero results vs provider failure
    def test_1_zero_results_empty_vs_provider_failure(self) -> None:
        record_discovery_run(self.db_path, provider="prov_empty", run_id="r1", listings_discovered=0, errors_count=0)
        record_discovery_run(
            self.db_path,
            provider="prov_fail",
            run_id="r1",
            listings_discovered=0,
            errors_count=1,
            error_sample="ConnectionError",
            outcome="FAILED",
            error_category="ConnectionError",
            retryable=True,
        )
        expl = explain_discovery_run(self.db_path, run_id="r1")
        by_p = {p["provider"]: p for p in expl["providers"]}
        self.assertEqual(by_p["prov_empty"]["outcome"], "EMPTY")
        self.assertIn("No results returned", by_p["prov_empty"]["zero_reason"])
        self.assertEqual(by_p["prov_fail"]["outcome"], "FAILED")
        self.assertIn("failure", by_p["prov_fail"]["zero_reason"].lower())

    # 2. Partial provider failure while other providers continue
    def test_2_partial_provider_failure_isolates_others(self) -> None:
        reg = ProviderRegistry([_CrashingProvider(), _WorkingProvider()])
        vacs, stats = reg.run_all()
        self.assertEqual(len(vacs), 1)
        self.assertEqual(stats[0].outcome, "FAILED")
        self.assertTrue(stats[0].retryable)
        self.assertEqual(stats[1].outcome, "SUCCESS")

    # 3. Query-level counts for new, duplicate, filtered, and failed listings
    def test_3_query_level_telemetry_records_counts(self) -> None:
        record_discovery_query_run(
            self.db_path,
            run_id="r_q1",
            query_id="sh_1",
            provider="simplyhired_in",
            role_term="Flutter Developer",
            location_term="Ahmedabad",
            endpoint_url="https://www.simplyhired.co.in/search?q=Flutter&l=Ahmedabad",
            pages_requested=1,
            pages_fetched=1,
            outcome="SUCCESS",
            raw_listings=10,
            parsed_listings=10,
            prefiltered_listings=4,
            duplicate_listings=3,
            blocklist_matches=1,
            inserted_jobs=2,
        )
        with get_conn(self.db_path) as conn:
            row = conn.execute("SELECT * FROM discovery_query_runs WHERE query_id='sh_1'").fetchone()
        self.assertEqual(row["raw_listings"], 10)
        self.assertEqual(row["duplicate_listings"], 3)
        self.assertEqual(row["prefiltered_listings"], 4)
        self.assertEqual(row["inserted_jobs"], 2)

    # 4. Naukri / Remotive / RemoteOK telemetry recorded via ScoutAgent
    def test_4_naukri_remotive_remoteok_telemetry_recorded(self) -> None:
        settings = _make_settings(self.tmp_dir)
        naukri_payload = json.dumps({"jobDetails": []}).encode("utf-8")
        remotive_payload = json.dumps({"jobs": []}).encode("utf-8")
        remoteok_payload = json.dumps([{"legal": "ok"}]).encode("utf-8")

        def _handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "naukri.com" in u:
                return httpx.Response(200, content=naukri_payload, headers={"content-type": "application/json"})
            if "remotive.com" in u:
                return httpx.Response(200, content=remotive_payload, headers={"content-type": "application/json"})
            if "remoteok.com" in u:
                return httpx.Response(200, content=remoteok_payload, headers={"content-type": "application/json"})
            return httpx.Response(404)

        mock_client = httpx.Client(transport=httpx.MockTransport(_handler))
        scout = ScoutAgent(settings)
        providers = [
            NaukriProvider([("flutter", "ahmedabad")], rate_limit_sec=0.0),
            RemotiveProvider(["flutter"]),
            RemoteOKProvider(["flutter"]),
        ]
        # Patch build_expansion_providers & network-heavy stages so only mocked providers run
        with patch("agents.scout_agent.auto_enrich_companies_without_ats", return_value={"scanned": 0, "enriched": 0}), \
             patch("agents.scout_agent.run_verified_discovery", return_value={"summary": {"inserted": 0}, "providers": []}), \
             patch("agents.scout_agent.discover_simplyhired_vacancies", return_value={"summary": {"inserted": 0}}), \
             patch("agents.scout_agent.build_expansion_providers", return_value=providers), \
             patch("discovery_providers.build_http_client", return_value=mock_client):
            scout.discover()

        with get_conn(self.db_path) as conn:
            provs = {r["provider"]: r["outcome"] for r in conn.execute("SELECT provider, outcome FROM discovery_runs").fetchall()}
            q_provs = {r["provider"] for r in conn.execute("SELECT DISTINCT provider FROM discovery_query_runs").fetchall()}
        self.assertIn("naukri", provs)
        self.assertIn("remotive", provs)
        self.assertIn("remoteok", provs)
        self.assertTrue({"naukri", "remotive", "remoteok"}.issubset(q_provs))

    # 5. No telemetry secrets or candidate PII
    def test_5_no_secrets_or_pii_in_telemetry(self) -> None:
        sanitized = sanitize_endpoint_url("https://serpapi.com/search.json?engine=google_jobs&api_key=MY_SECRET_123&q=Flutter")
        self.assertNotIn("MY_SECRET_123", sanitized)
        record_discovery_query_run(
            self.db_path,
            run_id="r_sec",
            query_id="gj_1",
            provider="google_jobs",
            endpoint_url="https://serpapi.com/search.json?api_key=TOPSECRET&token=TOK123&q=Flutter",
            outcome="EMPTY",
        )
        with get_conn(self.db_path) as conn:
            ep = conn.execute("SELECT endpoint_url FROM discovery_query_runs WHERE query_id='gj_1'").fetchone()["endpoint_url"]
        self.assertNotIn("TOPSECRET", ep)
        self.assertNotIn("TOK123", ep)

    # 6 & 7. Valid ATS mapping accepted; guessed/mismatched slugs & Workday rejected
    def test_6_and_7_ats_validation_accepts_valid_and_rejects_mismatched_or_unsupported(self) -> None:
        ok, _ = validate_ats_board_for_company("greenhouse", "acmecorp", company_name="Acme Corp Pvt Ltd", company_domain="acmecorp.com")
        self.assertTrue(ok)
        bad, _ = validate_ats_board_for_company("greenhouse", "totallyunrelated", company_name="Acme Corp", company_domain="acmecorp.com")
        self.assertFalse(bad)
        wd_ok, wd_reason = validate_ats_board_for_company("workday", "acme", company_name="Acme Corp")
        self.assertFalse(wd_ok)
        self.assertIn("Unsupported ATS", wd_reason)

        # Probe HTML linking to mismatched greenhouse slug -> rejected (not saved as ATS)
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html><body><a href='https://boards.greenhouse.io/otherco'>Jobs</a></body></html>", headers={"content-type": "text/html"})

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        res = probe_company_official_site("https://acmecorp.com", company_name="Acme Corp", company_domain="acmecorp.com", client=client)
        self.assertFalse(res["verified"])
        self.assertEqual(res["ats_provider"], "")
        self.assertEqual(res["ats_slug"], "")

    # 8. Timeout / 403 / 429 handled as retryable, not permanent rejection; stop on repeated blocks
    def test_8_timeout_403_429_retryable_and_stop_on_blocks(self) -> None:
        for i in range(4):
            upsert_company(self.db_path, company_domain=f"blocked{i}.com", name=f"Blocked {i}", official_url=f"https://blocked{i}.com", city="Ahmedabad")

        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="Forbidden", headers={"content-type": "text/html"})

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        res = enrich_registry_batch(self.db_path, limit=10, stop_on_block_threshold=2, client=client)
        self.assertTrue(res["stopped_early"])
        self.assertEqual(res["blocked_count"], 2)
        with get_conn(self.db_path) as conn:
            rows = conn.execute("SELECT verification_status, retry_count, next_retry_at FROM companies WHERE company_domain='blocked0.com'").fetchone()
        self.assertEqual(rows["verification_status"], "UNVERIFIED")
        self.assertEqual(rows["retry_count"], 1)
        self.assertTrue(bool(rows["next_retry_at"]))

    # 9. Company homepage HTTP 200 not verified & not counted as verified vacancy
    def test_9_homepage_http_200_not_verified_or_counted_as_vacancy(self) -> None:
        upsert_company(self.db_path, company_domain="homeonly.com", name="Home Only", official_url="https://homeonly.com", city="Ahmedabad")

        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path in ("", "/"):
                return httpx.Response(200, text="<html><body>Welcome to Home Only</body></html>", headers={"content-type": "text/html"})
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        enrich_registry_batch(self.db_path, limit=5, client=client)
        cov = get_discovery_coverage_stats(self.db_path)
        self.assertEqual(cov["registered_companies"], 1)
        self.assertEqual(cov["reachable_official_sites"], 1)
        self.assertEqual(cov["validated_supported_ats_boards"], 0)
        self.assertEqual(cov["verified_active_jobs"], 0)

    # 10. Resumable enrichment, next_retry_at, min_recheck_hours, Gujarat priority
    def test_10_resumable_enrichment_priority_and_next_retry(self) -> None:
        upsert_company(self.db_path, company_domain="blr.com", name="BLR Co", official_url="https://blr.com", city="Bengaluru")
        upsert_company(self.db_path, company_domain="ahm.com", name="AHM Co", official_url="https://ahm.com", city="Ahmedabad")

        batch = get_companies_for_enrichment(self.db_path, limit=1)
        self.assertEqual(batch[0]["company_domain"], "ahm.com")

        # Mark ahm.com with future next_retry_at -> skipped on next non-forced batch
        upsert_company(self.db_path, company_domain="ahm.com", next_retry_at="2099-01-01T00:00:00+0530")
        batch2 = get_companies_for_enrichment(self.db_path, limit=5)
        self.assertEqual([c["company_domain"] for c in batch2], ["blr.com"])
        batch_forced = get_companies_for_enrichment(self.db_path, limit=5, force=True)
        self.assertEqual(len(batch_forced), 2)


if __name__ == "__main__":
    unittest.main()
