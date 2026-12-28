from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import httpx

from company_registry import http_probe_ats_provider
from db import init_db, insert_job_if_new, update_job
from monitor import collect_metrics


class TestMonitorAndPhase3(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_state.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_collect_metrics_flags_error_and_clean_state(self) -> None:
        insert_job_if_new(self.db_path, url="https://acme.in/careers", company="Acme", role="Flutter Dev")
        m1 = collect_metrics(self.db_path)
        self.assertEqual(m1["total_jobs"], 1)
        self.assertEqual(m1["error_count"], 0)
        self.assertEqual(m1["duplicate_company_role_groups"], 0)

        update_job(self.db_path, 1, status="ERROR", error="boom")
        m2 = collect_metrics(self.db_path)
        self.assertEqual(m2["error_count"], 1)
        self.assertTrue(any("ERROR" in a for a in m2["alerts"]))

    def test_http_probe_ats_provider_fallback_path_detects_bamboohr(self) -> None:
        r_404 = MagicMock(spec=httpx.Response)
        r_404.status_code = 404
        r_404.url = "https://acme.in/careers"
        r_404.text = ""

        r_200 = MagicMock(spec=httpx.Response)
        r_200.status_code = 200
        r_200.url = "https://acme.in/jobs"
        r_200.text = '<div class="BambooHR-ATS-board">Jobs</div>'

        client = MagicMock(spec=httpx.Client)
        client.get.side_effect = [r_404, r_200]
        detected = http_probe_ats_provider(1, "https://acme.in/careers", client=client, retries=0)
        self.assertEqual(detected, "bamboohr")


if __name__ == "__main__":
    unittest.main()
