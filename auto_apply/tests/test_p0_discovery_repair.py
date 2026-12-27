from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from agents.manager_agent import ManagerAgent
from config import DISCOVERY_CONFIG, Settings
from db import get_conn, get_pending_jobs, init_db, insert_job_if_new, update_job, upsert_company, upsert_verified_vacancy
from discover import (
    build_search_queries,
    discover_simplyhired_vacancies,
    is_senior_role,
    run_verified_discovery,
)
from discovery_providers import ProviderStats, SimplyHiredProvider
from job_verifier import classify_experience_detailed, evaluate_location_eligibility


def _mock_settings(tmp_dir: Path) -> Settings:
    pdf = tmp_dir / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 mock")
    return Settings(
        gemini_api_key="mock",
        gmail_address="sender@example.com",
        gmail_app_password="mock",
        resume_pdf_path=pdf,
        tracker_xlsx_path=tmp_dir / "none_tracker.xlsx",
        companies_xlsx_path=tmp_dir / "none_companies.xlsx",
        db_path=tmp_dir / "state.db",
        proofs_dir=tmp_dir / "proofs",
        reports_dir=tmp_dir / "reports",
        exports_dir=tmp_dir / "exports",
        target_roles=["Flutter Developer", "Junior Flutter Developer", "Android Developer", "Mobile App Developer"],
        target_locations=[
            "India",
            "Bengaluru",
            "Mumbai",
            "Pune",
            "Hyderabad",
            "Delhi NCR",
            "Chennai",
            "Ahmedabad",
            "Gandhinagar",
            "Remote",
            "Worldwide Remote",
        ],
        max_daily_applications=20,
        auto_send_emails=False,
        auto_submit_forms=False,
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


def _search_html(jobs: list[dict]) -> str:
    payload = {"props": {"pageProps": {"jobs": jobs}}}
    return f"<html><body><script id='__NEXT_DATA__' type='application/json'>{json.dumps(payload)}</script></body></html>"


def _detail_html(
    *,
    job_key: str,
    title: str,
    company: str,
    location: str,
    desc_html: str,
    remote: bool = False,
    expired: bool = False,
    job_found: bool = True,
    date_ms: int = 1797407745641,
) -> str:
    payload = {
        "props": {
            "pageProps": {
                "jobKey": job_key,
                "jobFound": job_found,
                "expired": expired,
                "jobTitle": title,
                "employerName": company,
                "formattedLocation": location,
                "workSettings": ["Remote"] if remote else [],
                "jobTypes": ["Full-time"],
                "datePublished": date_ms,
                "jobDescriptionHtml": desc_html,
            }
        }
    }
    return f"<html><body><script id='__NEXT_DATA__' type='application/json'>{json.dumps(payload)}</script></body></html>"


class TestP0DiscoveryRepair(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.settings = _mock_settings(self.tmp_dir)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_build_search_queries_removes_six_location_truncation(self) -> None:
        queries = build_search_queries(self.settings.target_roles, self.settings.target_locations, config=DISCOVERY_CONFIG)
        locs_seen = [loc for _role, loc in queries]
        self.assertIn("Ahmedabad", locs_seen)
        self.assertIn("Gandhinagar", locs_seen)
        self.assertIn("Remote", locs_seen)
        self.assertIn("Chennai", locs_seen)
        # Priority locations must come first
        self.assertEqual(locs_seen[0], "Ahmedabad")

        cfg_no_remote = {**DISCOVERY_CONFIG, "include_india_remote": False}
        q_no_rem = build_search_queries(self.settings.target_roles, self.settings.target_locations, config=cfg_no_remote)
        self.assertFalse(any("remote" in loc.lower() for _, loc in q_no_rem))

    def test_2y_4y_shorthand_and_india_remote_hints(self) -> None:
        self.assertTrue(is_senior_role("Flutter Developer (2Y- 4Y)"))
        self.assertEqual(classify_experience_detailed("Flutter Developer (2Y- 4Y)"), ("2_PLUS_YEARS", "SENIOR_ONLY"))

        ok, cls, ir, _ = evaluate_location_eligibility(
            "Remote",
            "remote",
            "Work from home mobile role in India. Salary INR 20,000 per month.",
            config=DISCOVERY_CONFIG,
        )
        self.assertTrue(ok)
        self.assertEqual(cls, "INDIA_REMOTE")
        self.assertEqual(ir, "YES")

        ok_amb, _c, ir_amb, _ = evaluate_location_eligibility("Remote", "remote", "Collaborate on mobile UI", config=DISCOVERY_CONFIG)
        self.assertFalse(ok_amb)
        self.assertEqual(ir_amb, "UNKNOWN")

    def test_simplyhired_provider_and_ingest_verify_and_filter(self) -> None:
        # Existing applied job must stay untouched
        existing_url = "https://www.simplyhired.co.in/job/existing999"
        insert_job_if_new(self.settings.db_path, url=existing_url, company="OldCo", role="Flutter Intern", source="simplyhired_in")
        with get_conn(self.settings.db_path) as conn:
            old_id = conn.execute("SELECT id FROM jobs WHERE url = ?", (existing_url,)).fetchone()["id"]
        update_job(self.settings.db_path, old_id, status="APPLIED_EMAIL")

        search_page = _search_html(
            [
                {"jobKey": "ahm001", "title": "Flutter Developer Intern", "company": "AhmApp Labs", "location": "Ahmedabad, Gujarat", "dateOnIndeed": 1798000000000},
                {"jobKey": "rem002", "title": "Junior Flutter Developer", "company": "RemoteIn Tech", "location": "Remote", "remoteAttributes": ["Remote"], "dateOnIndeed": 1797900000000},
                {"jobKey": "sen003", "title": "Flutter Developer (2Y- 4Y)", "company": "SeniorOnly", "location": "Ahmedabad, Gujarat", "dateOnIndeed": 1797800000000},
                {"jobKey": "exp004", "title": "Flutter Developer", "company": "ClosedCo", "location": "Gandhinagar, Gujarat", "dateOnIndeed": 1797700000000},
                {"jobKey": "php005", "title": "PHP Developer", "company": "WebShop", "location": "Ahmedabad, Gujarat", "dateOnIndeed": 1797600000000},
                {"jobKey": "trn006", "title": "Flutter App Trainer", "company": "CoachInst", "location": "Ahmedabad, Gujarat", "dateOnIndeed": 1797550000000},
                {"jobKey": "old007", "title": "Flutter Developer", "company": "Zombie2020", "location": "Ahmedabad, Gujarat", "dateOnIndeed": 1797520000000},
                {"jobKey": "existing999", "title": "Flutter Intern", "company": "OldCo", "location": "Ahmedabad, Gujarat", "dateOnIndeed": 1797500000000},
            ]
        )
        details = {
            "https://www.simplyhired.co.in/job/ahm001": _detail_html(
                job_key="ahm001",
                title="Flutter Developer Intern",
                company="AhmApp Labs",
                location="Ahmedabad, Gujarat",
                desc_html="<p>Looking for a fresher Flutter Developer Intern (0-1 years) skilled in Flutter, Dart, Provider, Firebase, REST API, Git.</p>",
            ),
            "https://www.simplyhired.co.in/job/rem002": _detail_html(
                job_key="rem002",
                title="Junior Flutter Developer",
                company="RemoteIn Tech",
                location="Remote",
                remote=True,
                desc_html="<p>Remote India position for Junior Flutter Developer with 0-1 years in Flutter, Dart, GetX, Firebase, Git.</p>",
            ),
            "https://www.simplyhired.co.in/job/exp004": _detail_html(
                job_key="exp004",
                title="Flutter Developer",
                company="ClosedCo",
                location="Gandhinagar, Gujarat",
                expired=True,
                desc_html="<p>Fresher Flutter Developer in Gandhinagar.</p>",
            ),
            "https://www.simplyhired.co.in/job/trn006": _detail_html(
                job_key="trn006",
                title="Flutter App Trainer",
                company="CoachInst",
                location="Ahmedabad, Gujarat",
                desc_html="<p>Fresher Flutter trainer to teach students.</p>",
            ),
            "https://www.simplyhired.co.in/job/old007": _detail_html(
                job_key="old007",
                title="Flutter Developer",
                company="Zombie2020",
                location="Ahmedabad, Gujarat",
                date_ms=1602201600000,  # 2020-10-09
                desc_html="<p>Fresher Flutter Developer in Ahmedabad.</p>",
            ),
            "https://www.simplyhired.co.in/job/existing999": _detail_html(
                job_key="existing999",
                title="Flutter Intern",
                company="OldCo",
                location="Ahmedabad, Gujarat",
                desc_html="<p>Fresher Flutter Intern with Dart and Firebase.</p>",
            ),
        }

        def _fake_get(url: str):
            req = httpx.Request("GET", url)
            if "/search?" in url:
                return httpx.Response(200, text=search_page, headers={"content-type": "text/html"}, request=req)
            if url in details:
                return httpx.Response(200, text=details[url], headers={"content-type": "text/html"}, request=req)
            return httpx.Response(404, text="not found", request=req)

        mock_client = MagicMock(spec=httpx.Client)
        mock_client.get.side_effect = _fake_get

        res = discover_simplyhired_vacancies(
            self.settings,
            queries=[("Flutter Developer", "Ahmedabad")],
            max_details=20,
            exclude_irrelevant=True,
            client=mock_client,
        )
        summary = res["summary"]
        self.assertEqual(summary["inserted"], 2)
        self.assertGreaterEqual(summary["filtered_irrelevant"], 1)

        with get_conn(self.settings.db_path) as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM jobs ORDER BY id").fetchall()]
        urls = {r["url"]: r for r in rows}
        self.assertIn("https://www.simplyhired.co.in/job/ahm001", urls)
        self.assertIn("https://www.simplyhired.co.in/job/rem002", urls)
        self.assertNotIn("https://www.simplyhired.co.in/job/sen003", urls)
        self.assertNotIn("https://www.simplyhired.co.in/job/exp004", urls)
        self.assertNotIn("https://www.simplyhired.co.in/job/php005", urls)
        self.assertNotIn("https://www.simplyhired.co.in/job/trn006", urls)
        self.assertNotIn("https://www.simplyhired.co.in/job/old007", urls)

        ahm = urls["https://www.simplyhired.co.in/job/ahm001"]
        self.assertEqual(ahm["company"], "AhmApp Labs")
        self.assertEqual(ahm["job_location"], "Ahmedabad, Gujarat")
        self.assertEqual(ahm["verification_status"], "NEEDS_REVIEW")
        self.assertEqual(ahm["match_category"], "HIGH_MATCH")
        self.assertEqual(ahm["experience_req"], "INTERNSHIP")
        self.assertEqual(ahm["priority_tier"], 1)
        self.assertIn("Firebase", ahm["jd_text"])

        rem = urls["https://www.simplyhired.co.in/job/rem002"]
        self.assertEqual(rem["india_remote_eligible"], "YES")
        self.assertEqual(rem["match_category"], "HIGH_MATCH")
        self.assertEqual(rem["priority_tier"], 2)

        # Preserves APPLIED_EMAIL on existing999
        self.assertEqual(urls[existing_url]["status"], "APPLIED_EMAIL")

    def test_run_verified_discovery_bounds_career_pages_and_excludes_workday_oracle(self) -> None:
        upsert_company(self.settings.db_path, company_domain="wd.com", name="WD", official_url="https://wd.com", career_url="https://wd.wd5.myworkdayjobs.com/careers", ats_provider="workday", ats_slug="wd")
        upsert_company(self.settings.db_path, company_domain="ora.com", name="ORA", official_url="https://ora.com", career_url="https://fa.ocs.oraclecloud.com/jobs", ats_provider="oracle")
        for i in range(30):
            upsert_company(self.settings.db_path, company_domain=f"co{i}.in", name=f"Co{i}", official_url=f"https://co{i}.in", career_url=f"https://co{i}.in/careers")

        captured_sites: list[str] = []

        def _fake_ocp_discover(ocp_self, client=None):
            captured_sites.extend(s["career_url"] for s in ocp_self.sites)
            return [], ProviderStats(provider="official_career_page", companies_scanned=len(ocp_self.sites))

        with patch("discovery_providers.OfficialCareerPageProvider.discover", _fake_ocp_discover):
            run_verified_discovery(self.settings, max_career_sites=10)

        self.assertLessEqual(len(captured_sites), 10)
        self.assertFalse(any("myworkdayjobs.com" in u or "oraclecloud.com" in u for u in captured_sites))

    def test_pending_queue_and_manager_prioritize_flutter_and_skip_irrelevant_without_burning_limit(self) -> None:
        upsert_verified_vacancy(
            self.settings.db_path,
            url="https://boards.greenhouse.io/z/1",
            company="IrrelCo",
            role="Account Executive",
            source="greenhouse_api",
            verification_status="VERIFIED_ACTIVE",
            match_score=8,
            match_category="NOT_RELEVANT",
            experience_req="SENIOR",
        )
        upsert_verified_vacancy(
            self.settings.db_path,
            url="https://www.simplyhired.co.in/job/fl1",
            company="FlutterLabs",
            role="Junior Flutter Developer",
            source="simplyhired_in",
            verification_status="NEEDS_REVIEW",
            match_score=90,
            match_category="HIGH_MATCH",
            experience_req="JUNIOR",
            jd_text="0-1 years Flutter Dart Firebase",
            priority_tier=1,
        )

        top = get_pending_jobs(self.settings.db_path, limit=1)
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0]["company"], "FlutterLabs")

        mgr = ManagerAgent(self.settings)
        drafted: list[str] = []

        def _fake_draft(*, company, role, job_url, job_snippet=""):
            drafted.append(company)
            from tailor import TailoredApplication
            return TailoredApplication(
                match_score=3,
                should_apply=False,
                skip_reason="Mock stop",
                application_message="Mock",
                email_subject="Mock",
                email_body="Hi",
            )

        with patch.object(mgr.scout, "discover", return_value=0), patch(
            "agents.manager_agent.check_bounces", return_value=[]
        ), patch.object(mgr.tailor, "draft", side_effect=_fake_draft):
            mgr.run(dry_run=True, limit=1)

        self.assertEqual(drafted, ["FlutterLabs"])


if __name__ == "__main__":
    unittest.main()
