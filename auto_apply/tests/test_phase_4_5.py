from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from company_registry import (
    auto_enrich_companies_without_ats,
    clean_registry_company_name,
    enrich_registry_batch,
    http_probe_ats_provider,
    is_valid_official_url,
    probe_company_official_site,
    seed_registry_from_existing_jobs,
)
from db import (
    get_companies_for_enrichment,
    get_conn,
    get_discovery_coverage_stats,
    init_db,
    insert_job_if_new,
    update_job,
    upsert_company,
)
from job_verifier import classify_experience_detailed, evaluate_location_eligibility


def _mock_response(url: str, text: str, status_code: int = 200, content_type: str = "text/html") -> httpx.Response:
    req = httpx.Request("GET", url)
    return httpx.Response(status_code=status_code, text=text, headers={"content-type": content_type}, request=req)


class TestPhase45CompanyRegistryAndCompletion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_valid_official_url_rejects_assets_and_job_boards(self) -> None:
        self.assertTrue(is_valid_official_url("https://acme.in/careers"))
        self.assertFalse(is_valid_official_url("https://www.capgemini.com/assets/slider.css?ver=1"))
        self.assertFalse(is_valid_official_url("https://www.simplyhired.co.in/job/abc"))
        self.assertFalse(is_valid_official_url("not-a-url"))

    def test_clean_registry_company_name_flags_garbage(self) -> None:
        name, suspect = clean_registry_company_name("2", "tcs.com")
        self.assertTrue(suspect)
        self.assertEqual(name, "Tcs")

        name2, suspect2 = clean_registry_company_name("Home", "kpmg.com")
        self.assertTrue(suspect2)
        self.assertEqual(name2, "Kpmg")

        name3, suspect3 = clean_registry_company_name("WebEarl Technologies's website", "webearl.com")
        self.assertFalse(suspect3)
        self.assertEqual(name3, "WebEarl Technologies")

    def test_seed_registry_deduplicates_and_preserves_job_status(self) -> None:
        insert_job_if_new(self.db_path, url="https://acme.in/careers", company="Acme", role="Flutter")
        insert_job_if_new(self.db_path, url="https://acme.in/contact", company="Acme", role="Android")
        # Blank company on a generic job board is now rejected at insert time
        rejected = insert_job_if_new(self.db_path, url="https://www.simplyhired.co.in/job/xyz", company="", role="Flutter")
        self.assertFalse(rejected)
        with get_conn(self.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs WHERE url = 'https://acme.in/careers'").fetchone()["id"]
        update_job(self.db_path, jid, status="APPLIED_EMAIL")

        s1 = seed_registry_from_existing_jobs(self.db_path)
        s2 = seed_registry_from_existing_jobs(self.db_path)
        self.assertEqual(s1["registered"], 1)
        self.assertEqual(s1["skipped_invalid"], 0)
        self.assertEqual(s2["registered"], 1)  # idempotent upsert

        with get_conn(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()["status"], "APPLIED_EMAIL")

    def test_probe_official_site_detects_greenhouse_board_slug(self) -> None:
        html = '<html><body><a href="https://boards.greenhouse.io/acmeindia">Open Roles</a></body></html>'
        mock_client = MagicMock(spec=httpx.Client)
        mock_client.get.return_value = _mock_response("https://acme.in/careers", html)

        res = probe_company_official_site("https://acme.in", career_url="https://acme.in/careers", client=mock_client)
        self.assertTrue(res["verified"])
        self.assertEqual(res["ats_provider"], "greenhouse")
        self.assertEqual(res["ats_slug"], "acmeindia")
        self.assertEqual(res["verification_status"], "VERIFIED")

    def test_enrich_batch_pagination_and_failure_retry(self) -> None:
        for i in range(5):
            upsert_company(
                self.db_path,
                company_domain=f"co{i}.in",
                name=f"Company {i}",
                official_url=f"https://co{i}.in",
            )
        page1 = get_companies_for_enrichment(self.db_path, limit=2, offset=0)
        page2 = get_companies_for_enrichment(self.db_path, limit=2, offset=2)
        self.assertEqual(len(page1), 2)
        self.assertEqual(len(page2), 2)
        self.assertNotEqual(page1[0]["company_domain"], page2[0]["company_domain"])

        mock_client = MagicMock(spec=httpx.Client)
        mock_client.get.side_effect = httpx.ConnectError("Connection refused")
        stats = enrich_registry_batch(self.db_path, limit=2, retry_after_hours=12, client=mock_client)
        self.assertEqual(stats["attempted"], 2)
        self.assertEqual(stats["failed"], 2)

        # Failed companies are scheduled in the future and skipped on immediate retry
        remaining = get_companies_for_enrichment(self.db_path, limit=10)
        self.assertEqual(len(remaining), 3)

    def test_detailed_experience_classification(self) -> None:
        self.assertEqual(classify_experience_detailed("Flutter Intern"), ("INTERNSHIP", "EXPLICITLY_FRESHER_FRIENDLY"))
        self.assertEqual(classify_experience_detailed("Flutter Developer", "Freshers welcome"), ("FRESHER", "EXPLICITLY_FRESHER_FRIENDLY"))
        self.assertEqual(classify_experience_detailed("Flutter Developer", "Entry-level role"), ("ENTRY_LEVEL", "EXPLICITLY_FRESHER_FRIENDLY"))
        self.assertEqual(classify_experience_detailed("Junior Flutter Developer"), ("JUNIOR", "EXPLICITLY_FRESHER_FRIENDLY"))
        self.assertEqual(classify_experience_detailed("Flutter Developer", "0-1 years"), ("0_1_YEARS", "EXPLICITLY_FRESHER_FRIENDLY"))
        self.assertEqual(classify_experience_detailed("Flutter Developer", "0-2 years"), ("0_2_YEARS", "EXPLICITLY_FRESHER_FRIENDLY"))
        self.assertEqual(classify_experience_detailed("Flutter Developer", "1-2 years"), ("1_2_YEARS", "POTENTIALLY_SUITABLE"))
        self.assertEqual(classify_experience_detailed("Flutter Developer", "2+ years"), ("2_PLUS_YEARS", "SENIOR_ONLY"))
        self.assertEqual(classify_experience_detailed("Senior Flutter Developer"), ("SENIOR", "SENIOR_ONLY"))
        self.assertEqual(classify_experience_detailed("Flutter Developer", "Build great apps"), ("UNKNOWN", "EXPERIENCE_UNCLEAR"))

    def test_location_and_india_remote_checks(self) -> None:
        self.assertEqual(evaluate_location_eligibility("Gandhinagar, Gujarat")[1], "NEARBY_AHMEDABAD")
        self.assertEqual(evaluate_location_eligibility("GIFT City, Gandhinagar")[1], "NEARBY_AHMEDABAD")
        self.assertEqual(evaluate_location_eligibility("Remote - India", "remote")[1], "INDIA_REMOTE")
        self.assertEqual(evaluate_location_eligibility("Remote - UK only", "remote")[2], "NO")
        self.assertEqual(evaluate_location_eligibility("Remote", "remote", "Nice team")[2], "UNKNOWN")

    def test_discovery_coverage_stats_and_dashboard_payload(self) -> None:
        from dashboard import _load_db_data

        upsert_company(
            self.db_path,
            company_domain="verified.in",
            name="Verified Corp",
            official_url="https://verified.in",
            career_url="https://boards.greenhouse.io/verified",
            ats_provider="greenhouse",
            ats_slug="verified",
            verified=True,
            verification_status="VERIFIED",
            last_success_at="2026-12-26T10:00:00+0530",
        )
        cov = get_discovery_coverage_stats(self.db_path)
        self.assertEqual(cov["total_companies"], 1)
        self.assertEqual(cov["verified_companies"], 1)
        self.assertEqual(cov["scanned_companies"], 1)

        data = _load_db_data(self.db_path, self.tmp_dir / "proofs")
        self.assertEqual(data["coverage_stats"]["verified_companies"], 1)
        self.assertEqual(len(data["companies"]), 1)
        self.assertEqual(data["companies"][0]["ats_provider"], "greenhouse")

    def test_http_probe_ats_provider_selectors_urls_custom_and_failures(self) -> None:
        cases = [
            ('<div class="gh-job-card">Role</div>', "greenhouse"),
            ('<button class="lever-apply-btn">Apply</button>', "lever"),
            ('<div class="keka-job-card">Role</div>', "keka"),
            ('<div class="workday-job-card">Role</div>', "workday"),
            ('<a class="sr-apply-btn">Apply</a>', "smartrecruiters"),
            ('<div class="zoho-job-card">Role</div>', "zohorecruit"),
            ('<iframe src="https://boards.greenhouse.io/embed/job_app?for=acme"></iframe>', "greenhouse"),
            ('<script src="https://jobs.lever.co/acme/embed.js"></script>', "lever"),
            ('<a href="https://acme.keka.com/careers">Jobs</a>', "keka"),
            ('<a href="https://acme.wd5.myworkdayjobs.com/en-US/Ext">Jobs</a>', "workday"),
            ('<a href="https://jobs.smartrecruiters.com/Acme">Jobs</a>', "smartrecruiters"),
            ('<a href="https://acme.zohorecruit.in/jobs/Careers">Jobs</a>', "zohorecruit"),
            ("<html><body><h1>Careers at Acme</h1></body></html>", "custom"),
        ]
        for html, expected in cases:
            mock_client = MagicMock(spec=httpx.Client)
            mock_client.get.return_value = _mock_response("https://acme.in/careers", html)
            self.assertEqual(http_probe_ats_provider(1, "https://acme.in/careers", client=mock_client), expected)

        # Retry succeeds after transient timeout
        retry_client = MagicMock(spec=httpx.Client)
        retry_client.get.side_effect = [
            httpx.ReadTimeout("timed out"),
            _mock_response("https://acme.in/careers", '<div class="gh-job-header"></div>'),
        ]
        self.assertEqual(
            http_probe_ats_provider(2, "https://acme.in/careers", retries=1, client=retry_client),
            "greenhouse",
        )
        self.assertEqual(retry_client.get.call_count, 2)

        # HTTP 500 / persistent error -> ''
        err_client = MagicMock(spec=httpx.Client)
        err_client.get.return_value = _mock_response("https://acme.in/careers", "error", status_code=500)
        self.assertEqual(http_probe_ats_provider(3, "https://acme.in/careers", retries=0, client=err_client), "")

    def test_auto_enrich_companies_without_ats_http_probe_mode(self) -> None:
        upsert_company(self.db_path, company_domain="ghco.in", name="GH Co", official_url="https://ghco.in")
        upsert_company(self.db_path, company_domain="customco.in", name="Custom Co", official_url="https://customco.in")
        upsert_company(self.db_path, company_domain="downco.in", name="Down Co", official_url="https://downco.in")

        def _fake_probe(cid: int, career_url: str, **kwargs: object) -> str:
            if "ghco.in" in career_url:
                return "greenhouse"
            if "customco.in" in career_url:
                return "custom"
            return ""

        with patch("company_registry.http_probe_ats_provider", side_effect=_fake_probe):
            res = auto_enrich_companies_without_ats(self.db_path, http_probe=True, max_workers=4)

        self.assertEqual(res["scanned"], 3)
        self.assertEqual(res["enriched"], 3)
        self.assertEqual(res["ats_detected"], 1)
        self.assertEqual(res["custom"], 1)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["career_urls_inferred"], 3)

        with get_conn(self.db_path) as conn:
            rows = {
                r["company_domain"]: r["ats_provider"]
                for r in conn.execute("SELECT company_domain, ats_provider FROM companies").fetchall()
            }
        self.assertEqual(rows["ghco.in"], "greenhouse")
        self.assertEqual(rows["customco.in"], "custom")
        self.assertEqual(rows["downco.in"], "")


if __name__ == "__main__":
    unittest.main()
