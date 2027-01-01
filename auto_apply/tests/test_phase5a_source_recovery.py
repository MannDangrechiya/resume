from __future__ import annotations

import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from config import Settings
from db import IST, get_conn, init_db, list_staged_sources, upsert_company, upsert_staged_source
from discovery_providers import DiscoveredVacancy, ProviderStats
from max_discovery import run_max_discovery
from source_recovery import (
    recover_official_career_source,
    run_staged_source_recovery,
    validate_staged_ats_board,
)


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


class _StubProv:
    def __init__(self, name: str, vacs: list[DiscoveredVacancy]) -> None:
        self.name = name
        self._vacs = vacs

    def discover(self, client=None):
        return list(self._vacs), ProviderStats(
            provider=self.name, companies_scanned=1, listings_retrieved=len(self._vacs), outcome="SUCCESS" if self._vacs else "EMPTY"
        )


class TestPhase5ASourceRecoveryAndObservability(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="p5a_rec_"))
        self.settings = _make_settings(self.tmp)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_max_funnel_reports_canonical_unique_before_filters_and_source_attempts(self) -> None:
        # 2 canonical unique listings, both filtered out as NOT_RELEVANT -> canonical_unique_before_filters must be 2!
        vacs = [
            DiscoveredVacancy(
                company="BackendCo",
                title="Senior Java Engineer",
                source="greenhouse_api",
                listing_url="https://boards.greenhouse.io/backendco/jobs/1",
                ats_provider="greenhouse",
                ats_job_id="1",
                description="Java Spring Boot 6+ years",
            ),
            DiscoveredVacancy(
                company="DataCo",
                title="Data Scientist",
                source="greenhouse_api",
                listing_url="https://boards.greenhouse.io/dataco/jobs/2",
                ats_provider="greenhouse",
                ats_job_id="2",
                description="Python ML",
            ),
        ]
        res = run_max_discovery(
            self.settings,
            target_new_qualified=3,
            providers_override=[_StubProv("greenhouse", vacs)],
        )
        self.assertEqual(res["source_attempts"], 1)
        self.assertIn("source attempt", res["budget_semantics"].lower())
        m = res["metrics"]
        self.assertEqual(m["raw_listings_fetched"], 2)
        self.assertEqual(m["canonical_unique_before_filters"], 2)
        self.assertEqual(m["relevant_active_unique"], 0)
        self.assertEqual(m["channel_qualified_unique"], 0)
        self.assertEqual(m["filtered_irrelevant_or_closed"], 2)
        self.assertEqual(m["new_qualified_count"], 0)

    def test_2_official_root_recovery_stages_career_and_ats_without_guessing_or_inventing(self) -> None:
        upsert_company(self.settings.db_path, company_domain="realco.in", name="RealCo", official_url="https://realco.in/")
        with get_conn(self.settings.db_path) as conn:
            comp = dict(conn.execute("SELECT * FROM companies WHERE company_domain = 'realco.in'").fetchone())

        requested_urls: list[str] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            requested_urls.append(str(req.url))
            html = """
            <html><head><title>RealCo</title></head><body>
              <a href="/about">About</a>
              <a href="https://realco.in/join-us/engineering">Careers</a>
              <a href="https://boards.greenhouse.io/realco">Open Roles on Greenhouse</a>
              <a href="https://www.clutch.co/profile/realco">Clutch</a>
            </body></html>
            """
            return httpx.Response(200, headers={"content-type": "text/html"}, text=html)

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        res = recover_official_career_source(self.settings.db_path, comp, client=client)
        client.close()

        # Only the exact official root URL was requested (no /careers or /jobs guessing)
        self.assertEqual(requested_urls, ["https://realco.in/"])
        self.assertEqual(res["status"], "STAGED")
        staged = list_staged_sources(self.settings.db_path)
        kinds = {s["source_kind"]: s for s in staged}
        self.assertIn("ATS_BOARD", kinds)
        self.assertIn("CAREER_PAGE", kinds)
        self.assertEqual(kinds["ATS_BOARD"]["ats_provider"], "greenhouse")
        self.assertEqual(kinds["ATS_BOARD"]["ats_slug"], "realco")
        self.assertEqual(kinds["ATS_BOARD"]["state"], "CANDIDATE")
        self.assertEqual(kinds["ATS_BOARD"]["evidence_source_url"], "https://realco.in/")
        # Zero jobs or emails invented
        with get_conn(self.settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_3_ats_onboarding_validates_own_board_even_with_zero_flutter_jobs_and_rejects_unrelated_tenant(self) -> None:
        # 1) Valid board belonging to RealCo with 0 Flutter jobs -> VALIDATED_OFFICIAL
        sid_ok = upsert_staged_source(
            self.settings.db_path,
            company_domain="realco.in",
            company_name="RealCo",
            source_kind="ATS_BOARD",
            candidate_url="https://boards.greenhouse.io/realco",
            ats_provider="greenhouse",
            ats_slug="realco",
            state="CANDIDATE",
            evidence_source_url="https://realco.in/",
        )
        row_ok = list_staged_sources(self.settings.db_path)[0]
        gh_empty_flutter = {"jobs": [{"id": 1, "title": "Accountant", "absolute_url": "https://boards.greenhouse.io/realco/jobs/1", "location": {"name": "Remote"}, "content": "Accounting"}]}
        cl_ok = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=gh_empty_flutter)))
        val_ok = validate_staged_ats_board(self.settings.db_path, row_ok, client=cl_ok)
        cl_ok.close()
        self.assertEqual(val_ok["state"], "VALIDATED_OFFICIAL")
        with get_conn(self.settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

        # 2) Board belonging to an unrelated company -> REJECTED (TENANT_MISMATCH)
        sid_bad = upsert_staged_source(
            self.settings.db_path,
            company_domain="realco.in",
            company_name="RealCo",
            source_kind="ATS_BOARD",
            candidate_url="https://boards.greenhouse.io/othercorp",
            ats_provider="greenhouse",
            ats_slug="othercorp",
            state="CANDIDATE",
            evidence_source_url="https://realco.in/",
        )
        row_bad = [r for r in list_staged_sources(self.settings.db_path) if r["id"] == sid_bad][0]
        gh_other = {"jobs": [{"id": 9, "title": "Flutter Dev", "absolute_url": "https://boards.greenhouse.io/othercorp/jobs/9", "location": {"name": "Remote"}, "content": "Flutter"}]}
        cl_bad = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=gh_other)))
        val_bad = validate_staged_ats_board(self.settings.db_path, row_bad, client=cl_bad)
        cl_bad.close()
        self.assertEqual(val_bad["state"], "REJECTED")
        self.assertEqual(val_bad["error_category"], "TENANT_MISMATCH")

    def test_4_cross_domain_redirect_directory_backoff_and_blocking_behave_safely(self) -> None:
        # 1) Cross-domain redirect without company identity -> NEEDS_MANUAL_REVIEW
        upsert_company(self.settings.db_path, company_domain="oldbrand.in", name="OldBrand", official_url="https://oldbrand.in/")
        with get_conn(self.settings.db_path) as conn:
            c_old = dict(conn.execute("SELECT * FROM companies WHERE company_domain = 'oldbrand.in'").fetchone())

        def _redir_handler(req: httpx.Request) -> httpx.Response:
            if "oldbrand.in" in str(req.url):
                return httpx.Response(302, headers={"Location": "https://unrelatedportal.com/"})
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<html><head><title>Unrelated Portal</title></head><body>Hi</body></html>")

        cl_r = httpx.Client(transport=httpx.MockTransport(_redir_handler), follow_redirects=True)
        res_r = recover_official_career_source(self.settings.db_path, c_old, client=cl_r)
        cl_r.close()
        self.assertEqual(res_r["status"], "NEEDS_MANUAL_REVIEW")

        # 2) Directory domain rejected without deleting history
        upsert_company(self.settings.db_path, company_domain="clutch.co", name="Clutch", official_url="https://clutch.co/")
        with get_conn(self.settings.db_path) as conn:
            c_dir = dict(conn.execute("SELECT * FROM companies WHERE company_domain = 'clutch.co'").fetchone())
        res_dir = recover_official_career_source(self.settings.db_path, c_dir)
        self.assertEqual(res_dir["status"], "REJECTED")
        with get_conn(self.settings.db_path) as conn:
            self.assertIsNotNone(conn.execute("SELECT id FROM companies WHERE company_domain = 'clutch.co'").fetchone())

        # 3) Backed-off 404 company is skipped (SKIPPED_BACKOFF) and 403 stops batch on threshold
        future = (datetime.now(IST) + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S%z")
        upsert_company(
            self.settings.db_path,
            company_domain="backedoff404.in",
            name="BackedOff404",
            official_url="https://backedoff404.in/",
            last_error_category="HTTP_404_NOT_FOUND",
            next_retry_at=future,
            retry_count=1,
        )
        upsert_company(self.settings.db_path, company_domain="blk1.in", name="Blk1", official_url="https://blk1.in/")
        upsert_company(self.settings.db_path, company_domain="blk2.in", name="Blk2", official_url="https://blk2.in/")

        cl_blk = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(403, text="Forbidden")))
        batch_res = run_staged_source_recovery(self.settings.db_path, max_companies=5, stop_on_block_threshold=1, client=cl_blk)
        cl_blk.close()
        self.assertTrue(batch_res["stopped_early"])
        self.assertEqual(batch_res["blocked"], 1)
        self.assertEqual(batch_res["attempted"], 1)


if __name__ == "__main__":
    unittest.main()
