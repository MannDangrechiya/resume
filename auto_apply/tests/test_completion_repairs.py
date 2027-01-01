from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import DISCOVERY_CONFIG, EXCLUDED_COMPANIES, get_settings
from dashboard import generate_dashboard
from db import (
    create_approval_request,
    deduplicate_companies,
    get_conn,
    init_db,
    insert_job_if_new,
    reconcile_approval_requests,
    update_job,
    upsert_company,
)
from job_verifier import extract_domain, normalize_company_name


class TestCompletionRepairs(unittest.TestCase):
    def test_extract_domain_normalizes_unicode_dashes(self) -> None:
        self.assertEqual(extract_domain("https://www.3i\u2011infotech.com/careers"), "3i-infotech.com")
        self.assertEqual(extract_domain("u\u2013blox.com"), "u-blox.com")

    def test_reconcile_approval_requests_cleans_orphans_and_applied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            init_db(db_path)

            insert_job_if_new(
                db_path,
                url="https://acme.in/jobs/flutter-1",
                company="Acme",
                role="Flutter Developer",
                source="official_career_page",
            )
            insert_job_if_new(
                db_path,
                url="https://beta.in/jobs/flutter-2",
                company="Beta",
                role="Flutter Developer",
                source="official_career_page",
            )
            with get_conn(db_path) as conn:
                jid_await = int(conn.execute("SELECT id FROM jobs WHERE company = 'Acme'").fetchone()[0])
                jid_applied = int(conn.execute("SELECT id FROM jobs WHERE company = 'Beta'").fetchone()[0])
            update_job(db_path, jid_await, status="AWAITING_APPROVAL")
            update_job(db_path, jid_applied, status="APPLIED_FORM")
            req_valid = create_approval_request(
                db_path, job_id=jid_await, channel="FORM", target="https://acme.in/jobs/flutter-1"
            )
            req_applied = create_approval_request(
                db_path, job_id=jid_applied, channel="FORM", target="https://beta.in/jobs/flutter-2"
            )
            # Insert an orphan approval request directly (e.g. job was later purged)
            with get_conn(db_path) as conn:
                conn.execute(
                    "INSERT INTO approval_requests (job_id, channel, target, status, created_at) VALUES (999999, 'EMAIL', 'hr@gone.in', 'PENDING', '2027-01-01')"
                )

            res = reconcile_approval_requests(db_path)
            self.assertEqual(res["cancelled_orphans"], 1)
            self.assertEqual(res["marked_executed"], 1)

            with get_conn(db_path) as conn:
                st_valid = conn.execute("SELECT status FROM approval_requests WHERE id = ?", (req_valid,)).fetchone()[0]
                st_applied = conn.execute("SELECT status FROM approval_requests WHERE id = ?", (req_applied,)).fetchone()[0]
                st_orphan = conn.execute("SELECT status FROM approval_requests WHERE job_id = 999999").fetchone()[0]
            self.assertEqual(st_valid, "PENDING")
            self.assertEqual(st_applied, "EXECUTED")
            self.assertEqual(st_orphan, "CANCELLED")

    def test_deduplicate_companies_merges_and_removes_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            init_db(db_path)

            upsert_company(
                db_path,
                company_domain="appnovation.com",
                normalized_name=normalize_company_name("Appnovation"),
                name="Appnovation",
                official_url="https://appnovation.com",
            )
            upsert_company(
                db_path,
                company_domain="job-boards.greenhouse.io",
                normalized_name=normalize_company_name("Appnovation"),
                name="Appnovation",
                career_url="https://boards.greenhouse.io/appnovation",
                ats_provider="greenhouse",
                ats_slug="appnovation",
                verified=True,
            )
            upsert_company(
                db_path,
                company_domain="webito.keka.com",
                normalized_name="webito infotech",
                name="Webito Infotech",
                ats_provider="keka",
                ats_slug="webito",
            )

            res = deduplicate_companies(db_path, excluded_keywords=EXCLUDED_COMPANIES)
            self.assertEqual(res["removed_excluded"], 1)
            self.assertEqual(res["merged_duplicates"], 1)

            with get_conn(db_path) as conn:
                rows = conn.execute("SELECT * FROM companies").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["company_domain"], "appnovation.com")
                self.assertEqual(rows[0]["ats_provider"], "greenhouse")
                self.assertEqual(rows[0]["ats_slug"], "appnovation")

    def test_dashboard_includes_phase7_kpis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "state.db"
            init_db(db_path)
            out_html = root / "exports" / "dashboard.html"
            generate_dashboard(db_path, out_html, root / "proofs")
            html = out_html.read_text(encoding="utf-8")
            for label in (
                "New Companies Today",
                "Verified Career Sources",
                "ATS Breakdown",
                "New Jobs Today",
                "Active Flutter Jobs",
                "Fresher-Compatible",
                "Ahmedabad Jobs",
                "Gandhinagar Jobs",
                "Remote India Jobs",
                "Qualified Opportunities",
                "Pending Approvals",
                "Applications Confirmed",
                "Recruiter Responses",
                "Interview Opportunities",
                "Discovery Errors",
            ):
                self.assertIn(label, html)

    def test_config_profile_alignment(self) -> None:
        self.assertEqual(DISCOVERY_CONFIG["experience_level"], "0-1_years")
        with patch.dict(os.environ, {}, clear=True):
            s = get_settings()
            self.assertIn("Flutter Intern", s.target_roles)
            self.assertIn("Cross-platform Developer", s.target_roles)
            self.assertFalse(s.auto_send_emails)
            self.assertFalse(s.auto_submit_forms)
            self.assertTrue(s.require_explicit_approval)


if __name__ == "__main__":
    unittest.main()
