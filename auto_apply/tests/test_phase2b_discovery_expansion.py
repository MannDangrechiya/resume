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

from config import Settings
from db import get_conn, get_discovery_coverage_stats, init_db, upsert_company
from discover import record_provider_telemetry, run_local_company_discovery, run_verified_discovery
from discovery_providers import BaseDiscoveryProvider, DiscoveredVacancy, ProviderStats, SimplyHiredProvider, clear_url_cache
from naukri_provider import NaukriProvider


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
        applicant_name="Test",
        applicant_phone="+91 9999999999",
        applicant_email="test@example.com",
        github_url="https://github.com/test",
        linkedin_url="https://linkedin.com/in/test",
        portfolio_url="https://test.dev",
        notice_period="Immediate",
        experience_years="1",
    )


def _sh_search_html(jobs: list[tuple[str, str]], *, next_href: str = "", next_cursor: str = "") -> str:
    payload = {
        "props": {
            "pageProps": {
                "jobs": [
                    {"jobKey": jk, "title": title, "company": "TestCo", "location": "Ahmedabad"}
                    for jk, title in jobs
                ],
                "nextCursor": next_cursor,
            }
        }
    }
    next_a = f'<a aria-label="Next Page" href="{next_href}">Next</a>' if next_href else ""
    return f"<html><body><script id='__NEXT_DATA__' type='application/json'>{json.dumps(payload)}</script>{next_a}</body></html>"


def _sh_detail_html(jk: str, title: str) -> str:
    payload = {
        "props": {
            "pageProps": {
                "jobKey": jk,
                "jobTitle": title,
                "employerName": "TestCo",
                "formattedLocation": "Ahmedabad, Gujarat",
                "jobDescriptionHtml": "<p>Flutter Dart 0-1 years fresher</p>",
            }
        }
    }
    return f"<html><body><script id='__NEXT_DATA__' type='application/json'>{json.dumps(payload)}</script></body></html>"


class TestPhase2BDiscoveryExpansion(unittest.TestCase):
    def setUp(self) -> None:
        clear_url_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # 1. Real next-page/cursor handling
    def test_1_simplyhired_next_page_and_cursor_pagination(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "/search" in u and "cursor=p2" in u:
                return httpx.Response(200, text=_sh_search_html([("jk2", "Flutter Intern")]))
            if "/search" in u:
                return httpx.Response(200, text=_sh_search_html([("jk1", "Flutter Developer")], next_cursor="p2"))
            if "/job/jk1" in u:
                return httpx.Response(200, text=_sh_detail_html("jk1", "Flutter Developer"))
            if "/job/jk2" in u:
                return httpx.Response(200, text=_sh_detail_html("jk2", "Flutter Intern"))
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        prov = SimplyHiredProvider([("Flutter Developer", "Ahmedabad")], max_pages=2, delay_seconds=0.0)
        vacs, stats = prov.discover(client=client)
        self.assertEqual(len(vacs), 2)
        self.assertEqual(len(stats.query_records), 2)
        self.assertEqual(stats.query_records[0]["stop_reason"], "")
        self.assertEqual(stats.query_records[1]["stop_reason"], "page_budget_reached")

    # 2. Empty-page and no-next-page termination
    def test_2_simplyhired_empty_and_no_next_page_termination(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "q=Empty" in u:
                return httpx.Response(200, text=_sh_search_html([], next_href="/search?q=Empty&cursor=p2"))
            return httpx.Response(200, text=_sh_search_html([("jk1", "Flutter Developer")]))

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        prov = SimplyHiredProvider([("Empty", "Ahmedabad"), ("Flutter", "Ahmedabad")], max_pages=3, delay_seconds=0.0)
        _vacs, stats = prov.discover(client=client)
        self.assertEqual(stats.query_records[0]["stop_reason"], "empty_page")
        self.assertEqual(stats.query_records[1]["stop_reason"], "no_next_page")

    # 3. Consecutive-no-new-results termination
    def test_3_simplyhired_consecutive_no_new_urls_stops(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "cursor=p2" in u:
                return httpx.Response(200, text=_sh_search_html([("seen1", "Flutter Dev")], next_cursor="p3"))
            if "/search" in u:
                return httpx.Response(200, text=_sh_search_html([("seen1", "Flutter Dev")], next_cursor="p2"))
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        seen = {"https://www.simplyhired.co.in/job/seen1"}
        prov = SimplyHiredProvider([("Flutter", "Ahmedabad")], max_pages=5, skip_urls=seen, delay_seconds=0.0)
        vacs, stats = prov.discover(client=client)
        self.assertEqual(len(vacs), 0)
        self.assertEqual(len(stats.query_records), 2)
        self.assertEqual(stats.query_records[1]["stop_reason"], "consecutive_no_new_urls")

    # 4 & 5. Global detail/query budgets & per-page telemetry in discovery_query_runs
    def test_4_and_5_budgets_and_per_page_telemetry(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "/search" in u:
                return httpx.Response(
                    200,
                    text=_sh_search_html([("jk1", "Flutter Dev 1"), ("jk2", "Flutter Dev 2")], next_cursor="p2"),
                )
            if "/job/" in u:
                return httpx.Response(200, text=_sh_detail_html("jk1", "Flutter Dev 1"))
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        prov = SimplyHiredProvider(
            [("Flutter 1", "Ahmedabad"), ("Flutter 2", "Gandhinagar")],
            max_queries=1,
            max_pages=2,
            max_details=1,
            delay_seconds=0.0,
        )
        vacs, stats = prov.discover(client=client)
        self.assertEqual(len(vacs), 1)
        self.assertEqual(len(stats.query_records), 1)
        self.assertEqual(stats.query_records[0]["stop_reason"], "detail_budget_reached")

        record_provider_telemetry(self.db_path, run_id="r2b", stats=stats, summary={"inserted": 1}, duration_sec=0.1)
        with get_conn(self.db_path) as conn:
            qr = conn.execute("SELECT stop_reason, outcome FROM discovery_query_runs WHERE run_id='r2b'").fetchone()
        self.assertEqual(qr["stop_reason"], "detail_budget_reached")
        self.assertEqual(qr["outcome"], "SUCCESS")

    # 6 & 7. Naukri aborts remaining queries on 403/429 and is not logged as EMPTY
    def test_6_and_7_naukri_aborts_on_block_and_records_blocked(self) -> None:
        calls = []

        def _handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(403, text="Access Denied", headers={"content-type": "text/html"})

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        prov = NaukriProvider(
            [("flutter", "ahmedabad"), ("flutter", "gandhinagar"), ("flutter", "remote")],
            rate_limit_sec=0.0,
        )
        vacs, stats = prov.discover(client=client)
        self.assertEqual(len(vacs), 0)
        self.assertEqual(len(calls), 1)  # Aborted after first 403
        self.assertEqual(stats.outcome, "BLOCKED")
        self.assertTrue(stats.retryable)

    # 8 & 9. Maps company deduplication & company leads never become verified vacancies
    def test_8_and_9_local_company_dedup_and_no_fake_vacancies(self) -> None:
        upsert_company(self.db_path, company_domain="existing.com", normalized_name="existing tech", name="Existing Tech", city="Ahmedabad")
        fake_maps = [
            {"company": "Existing Tech Pvt Ltd", "official_url": "https://existing.com", "company_domain": "existing.com", "city": "Ahmedabad", "confidence": "50"},
            {"company": "Brand New Flutter Shop", "official_url": "https://brandnewflutter.in", "career_url": "https://brandnewflutter.in/careers", "company_domain": "brandnewflutter.in", "city": "Gandhinagar", "confidence": "55"},
        ]
        with patch("discover.discover_google_maps_companies", return_value=fake_maps), \
             patch("company_registry.enrich_registry_batch", return_value={"attempted": 1, "validated_ats_boards": 0}):
            res = run_local_company_discovery(self.db_path, max_raw=40, max_new_companies=15, run_id="loc1")

        self.assertEqual(res["new_companies"], 1)
        self.assertEqual(res["duplicates_skipped"], 1)
        with get_conn(self.db_path) as conn:
            jobs_cnt = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            comp_cnt = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
        self.assertEqual(jobs_cnt, 0)
        self.assertEqual(comp_cnt, 2)

    # 10. Nested filtered_reasons aggregation in run_verified_discovery
    def test_10_nested_filtered_reasons_merged_without_double_count(self) -> None:
        settings = _make_settings(self.tmp_dir)

        class _P1(BaseDiscoveryProvider):
            name = "p1"

            def discover(self, client=None):
                return [
                    DiscoveredVacancy(company="Co1", title="Accountant", source="p1", listing_url="https://ex.com/1", description="Excel", is_open=True)
                ], ProviderStats(provider="p1", companies_scanned=1, listings_retrieved=1)

        class _P2(BaseDiscoveryProvider):
            name = "p2"

            def discover(self, client=None):
                return [
                    DiscoveredVacancy(company="Co2", title="Flutter Developer", source="p2", listing_url="https://ex.com/2", description="Flutter Dart", is_open=False)
                ], ProviderStats(provider="p2", companies_scanned=1, listings_retrieved=1)

        with patch("discovery_providers.GreenhouseProvider", return_value=_P1()), \
             patch("discovery_providers.LeverProvider", return_value=_P2()):
            res = run_verified_discovery(
                settings,
                greenhouse_boards=[{"slug": "co1"}],
                lever_boards=[{"slug": "co2"}],
                ashby_boards=[],
                smartrecruiters_boards=[],
                keka_boards=[],
                career_sites=[],
                include_career_pages=False,
                run_id="merge1",
            )
        fr = res["summary"]["filtered_reasons"]
        self.assertEqual(fr.get("not_relevant"), 1)
        self.assertEqual(fr.get("verified_closed"), 1)
        self.assertEqual(res["summary"]["filtered_irrelevant"], 2)

    # 11. Bare homepages do not count as configured/reachable/plausible career pages
    def test_11_career_page_metrics_exclude_bare_homepages(self) -> None:
        upsert_company(self.db_path, company_domain="bare.com", name="Bare", official_url="https://bare.com", career_url="https://bare.com/", last_success_at="2027-01-01T00:00:00+0530")
        upsert_company(self.db_path, company_domain="real.com", name="Real", official_url="https://real.com", career_url="https://real.com/careers", last_success_at="2027-01-01T00:00:00+0530")
        cov = get_discovery_coverage_stats(self.db_path)
        self.assertEqual(cov["configured_career_urls"], 1)
        self.assertEqual(cov["reachable_career_pages"], 1)
        self.assertEqual(cov["plausible_career_pages"], 1)


if __name__ == "__main__":
    unittest.main()
