from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from company_registry import enrich_registry_batch
from db import get_conn, init_db, insert_job_if_new, update_job, upsert_company
from discovery_providers import SmartRecruitersProvider


class TestPhase46Completion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_smartrecruiters_listing_parsing(self) -> None:
        payload = {
            "content": [
                {
                    "id": "sr-101",
                    "name": "Junior Flutter Developer",
                    "ref": "https://api.smartrecruiters.com/v1/companies/demo/postings/sr-101",
                    "location": {"city": "Ahmedabad", "region": "Gujarat", "country": "IN", "remote": False},
                    "releasedDate": "2026-12-20T09:00:00Z",
                }
            ]
        }
        vacs = SmartRecruitersProvider.parse_response(payload, slug="demo", company="Demo Corp", official_url="https://demo.in")
        self.assertEqual(len(vacs), 1)
        self.assertEqual(vacs[0].ats_provider, "smartrecruiters")
        self.assertEqual(vacs[0].ats_job_id, "sr-101")
        self.assertIn("Ahmedabad", vacs[0].location)
        self.assertEqual(vacs[0].listing_url, "https://jobs.smartrecruiters.com/demo/sr-101")

    def test_batch_resume_skips_already_verified_and_scheduled_retries(self) -> None:
        upsert_company(self.db_path, company_domain="verified.in", name="V", official_url="https://verified.in", verified=True, verification_status="VERIFIED")
        upsert_company(self.db_path, company_domain="pending1.in", name="P1", official_url="https://pending1.in")
        upsert_company(self.db_path, company_domain="pending2.in", name="P2", official_url="https://pending2.in")

        mock_client = MagicMock(spec=httpx.Client)
        mock_client.get.side_effect = httpx.ReadTimeout("timeout")

        r1 = enrich_registry_batch(self.db_path, limit=1, retry_after_hours=24, client=mock_client)
        self.assertEqual(r1["attempted"], 1)
        self.assertEqual(r1["failed"], 1)

        # Resume picks up pending2, NOT verified and NOT pending1 (scheduled for retry in 24h)
        r2 = enrich_registry_batch(self.db_path, limit=5, retry_after_hours=24, client=mock_client)
        self.assertEqual(r2["attempted"], 1)

        # Third call has nothing left due
        r3 = enrich_registry_batch(self.db_path, limit=5, retry_after_hours=24, client=mock_client)
        self.assertEqual(r3["attempted"], 0)

    def test_dashboard_html_contains_registry_section_filters_and_modal(self) -> None:
        from dashboard import generate_dashboard

        insert_job_if_new(self.db_path, url="https://acme.in/careers/flutter", company="Acme", role="Junior Flutter Developer")
        upsert_company(
            self.db_path,
            company_domain="acme.in",
            name="Acme",
            official_url="https://acme.in",
            career_url="https://acme.in/careers",
            ats_provider="greenhouse",
            ats_slug="acme",
            verified=True,
            verification_status="VERIFIED",
        )
        out_html = self.tmp_dir / "dashboard.html"
        generate_dashboard(self.db_path, out_html, self.tmp_dir / "proofs")
        html = out_html.read_text(encoding="utf-8")
        self.assertIn("Company Registry", html)
        self.assertIn("f-p46-ats", html)
        self.assertIn("f-p46-vstatus", html)
        self.assertIn("f-p46-match", html)
        self.assertIn("f-p46-size", html)
        self.assertIn("f-p46-exp", html)
        self.assertIn("f-p46-remote", html)
        self.assertIn("p46-detail-modal", html)
        self.assertIn("Acme", html)


if __name__ == "__main__":
    unittest.main()
