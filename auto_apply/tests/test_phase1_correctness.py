from __future__ import annotations

import csv
import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import openpyxl

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from agents.manager_agent import ManagerAgent
from agents.qa_agent import QAAgent
from config import Settings
from dashboard import _load_db_data
from db import get_conn, get_pending_jobs, infer_priority_tier, init_db, update_job, upsert_verified_vacancy
from discover import ingest_vacancies
from discovery_providers import DiscoveredVacancy
from job_verifier import classify_location_and_tier
from serve_dashboard import make_handler
from tailor import TailoredApplication


def _make_settings(tmp_dir: Path, *, resume_pdf: Path | None = None, tracker_xlsx: Path | None = None) -> Settings:
    rpdf = resume_pdf or (tmp_dir / "resume.pdf")
    if not rpdf.exists():
        rpdf.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF")
    txlsx = tracker_xlsx or (tmp_dir / "tracker.xlsx")
    return Settings(
        gemini_api_key="",
        gmail_address="test@example.com",
        gmail_app_password="",
        resume_pdf_path=rpdf,
        tracker_xlsx_path=txlsx,
        companies_xlsx_path=tmp_dir / "companies.xlsx",
        db_path=tmp_dir / "state.db",
        proofs_dir=tmp_dir / "proofs",
        reports_dir=tmp_dir / "reports",
        exports_dir=tmp_dir / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad", "Gandhinagar", "Remote"],
        max_daily_applications=10,
        auto_send_emails=False,
        auto_submit_forms=False,
        require_explicit_approval=True,
        applicant_name="Test Candidate",
        applicant_phone="+91 9999999999",
        applicant_email="test@example.com",
        github_url="https://github.com/test",
        linkedin_url="https://linkedin.com/in/test",
        portfolio_url="https://example.dev",
        notice_period="Immediate",
        experience_years="1",
        auto_process_tiers=(1,),
        auto_process_india_remote=True,
    )


def _sample_draft(score: int = 8) -> TailoredApplication:
    return TailoredApplication(
        match_score=score,
        should_apply=True,
        skip_reason="",
        application_message="1 year Flutter developer available from 1 January 2027 with shipped apps.",
        email_subject="Flutter Developer Application - Test Candidate",
        email_body=(
            "Hi Hiring Team,\n\n"
            "Applying for the Flutter Developer role with 1 year of Flutter experience.\n\n"
            "- Built production Flutter apps\n"
            "- Published pub.dev packages\n"
            "- Available from 1 January 2027\n\n"
            "GitHub: https://github.com/test"
        ),
        cover_letter="",
    )


class TestPhase1Correctness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # --- TASK 1: Separate discovery_score (0-100) and tailor_score (1-10) ---
    def test_task1_scores_do_not_overwrite_and_sort_uses_discovery_score(self) -> None:
        vac1 = DiscoveredVacancy(
            company="Alpha Tech",
            title="Flutter Developer",
            source="simplyhired_in",
            listing_url="https://example.org/jobs/1",
            application_url="https://example.org/jobs/1",
            location="Ahmedabad, Gujarat",
            description="Flutter Dart Riverpod Firebase 0-1 years fresher",
            is_open=True,
        )
        vac2 = DiscoveredVacancy(
            company="Beta Tech",
            title="Flutter Developer",
            source="simplyhired_in",
            listing_url="https://example.org/jobs/2",
            application_url="https://example.org/jobs/2",
            location="Ahmedabad, Gujarat",
            description="Flutter",
            is_open=True,
        )
        ingest_vacancies(self.db_path, [vac1, vac2], exclude_irrelevant=False)

        with get_conn(self.db_path) as conn:
            r1 = dict(conn.execute("SELECT id, discovery_score, tailor_score FROM jobs WHERE url=?", (vac1.listing_url,)).fetchone())
            r2 = dict(conn.execute("SELECT id, discovery_score, tailor_score FROM jobs WHERE url=?", (vac2.listing_url,)).fetchone())
        self.assertGreater(r1["discovery_score"], r2["discovery_score"])
        self.assertIsNone(r1["tailor_score"])

        # Tailoring sets tailor_score without overwriting discovery_score
        update_job(self.db_path, r1["id"], tailor_score=9, match_score=9)
        # Re-ingesting must not overwrite tailor_score
        ingest_vacancies(self.db_path, [vac1], exclude_irrelevant=False)
        with get_conn(self.db_path) as conn:
            r1_after = dict(conn.execute("SELECT discovery_score, tailor_score FROM jobs WHERE id=?", (r1["id"],)).fetchone())
        self.assertEqual(r1_after["discovery_score"], r1["discovery_score"])
        self.assertEqual(r1_after["tailor_score"], 9)

        # Pending ordering uses discovery_score DESC within same tier
        update_job(self.db_path, r1["id"], status="DISCOVERED")
        pending = get_pending_jobs(self.db_path, limit=10)
        self.assertEqual([p["id"] for p in pending[:2]], [r1["id"], r2["id"]])

        # Dashboard payload exposes both scores separately
        dash = _load_db_data(self.db_path, self.tmp_dir / "proofs")
        by_id = {j["id"]: j for j in dash["jobs"]}
        self.assertEqual(by_id[r1["id"]]["discovery_score"], r1["discovery_score"])
        self.assertEqual(by_id[r1["id"]]["tailor_score"], 9)

    def test_task1_migration_backfills_unambiguous_only(self) -> None:
        with get_conn(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO jobs (url, company, role, status, match_score, created_at, updated_at)
                VALUES ('https://ex.com/a', 'A', 'Flutter', 'DISCOVERED', 85, '2026-12-25', '2026-12-25')
                """
            )
            conn.execute(
                """
                INSERT INTO jobs (url, company, role, status, match_score, pitch, created_at, updated_at)
                VALUES ('https://ex.com/b', 'B', 'Flutter', 'APPLIED_EMAIL', 9, 'Pitch', '2026-12-25', '2026-12-25')
                """
            )
            conn.execute(
                """
                INSERT INTO jobs (url, company, role, status, match_score, created_at, updated_at)
                VALUES ('https://ex.com/c', 'C', 'Flutter', 'DISCOVERED', 7, '2026-12-25', '2026-12-25')
                """
            )
            conn.execute("UPDATE jobs SET discovery_score = NULL, tailor_score = NULL")
        init_db(self.db_path)
        with get_conn(self.db_path) as conn:
            ra = conn.execute("SELECT discovery_score, tailor_score FROM jobs WHERE url='https://ex.com/a'").fetchone()
            rb = conn.execute("SELECT discovery_score, tailor_score FROM jobs WHERE url='https://ex.com/b'").fetchone()
            rc = conn.execute("SELECT discovery_score, tailor_score FROM jobs WHERE url='https://ex.com/c'").fetchone()
        self.assertEqual((ra["discovery_score"], ra["tailor_score"]), (85, None))
        self.assertEqual((rb["discovery_score"], rb["tailor_score"]), (None, 9))
        self.assertEqual((rc["discovery_score"], rc["tailor_score"]), (None, None))

    # --- TASK 2: Unify location and priority-tier logic ---
    def test_task2_unified_location_and_tier_classification(self) -> None:
        # 1. Ahmedabad in job_location even if workplace_type='remote' & qa_notes says Remote
        c1, t1, _ = classify_location_and_tier(job_location="Ahmedabad, Gujarat", workplace_type="remote", india_remote_eligible="UNKNOWN")
        self.assertEqual((c1, t1), ("Ahmedabad", 1))
        self.assertEqual(infer_priority_tier(job_location="Ahmedabad, Gujarat", workplace_type="remote", qa_notes="Remote"), 1)

        # 2. Gandhinagar and GIFT City -> Tier 1
        c2a, t2a, _ = classify_location_and_tier(job_location="Gandhinagar, Gujarat")
        c2b, t2b, _ = classify_location_and_tier(job_location="GIFT City, Gandhinagar")
        self.assertEqual((c2a, t2a), ("Gandhinagar", 1))
        self.assertEqual((c2b, t2b), ("Gandhinagar", 1))

        # 3. Verified India-remote -> Tier 2
        c3, t3, ir3 = classify_location_and_tier(job_location="Remote - India", workplace_type="remote", description="Work from India")
        self.assertEqual((c3, t3, ir3), ("Remote (India)", 2, "YES"))

        # 4. Non-India remote -> Tier 3
        c4, t4, ir4 = classify_location_and_tier(job_location="Remote", workplace_type="remote", description="US only candidates")
        self.assertEqual((c4, t4, ir4), ("Remote (Non-India)", 3, "NO"))

        # 5. Other Indian cities -> Tier 3
        c5, t5, _ = classify_location_and_tier(job_location="Bengaluru, Karnataka")
        self.assertEqual(t5, 3)

        # Dashboard consistency with stored DB classification
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/ahm-1",
            company="Local Co",
            role="Flutter Developer",
            job_location="GIFT City, Gujarat",
            workplace_type="remote",
            priority_tier=1,
        )
        dash = _load_db_data(self.db_path, self.tmp_dir / "proofs")
        self.assertEqual(dash["jobs"][0]["priority_tier"], 1)
        self.assertEqual(dash["jobs"][0]["city"], "Gandhinagar")

    # --- TASK 3: Company-only duplicate handling safely ---
    def test_task3_duplicate_handling_same_vs_different_role_and_excel(self) -> None:
        txlsx = self.tmp_dir / "tracker.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Status", "Company", "Role"])
        ws.append(["Applied", "Legacy Corp Pvt Ltd", "Flutter Developer"])
        wb.save(txlsx)

        settings = _make_settings(self.tmp_dir, tracker_xlsx=txlsx)
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/acme/flutter",
            company="Acme Technologies Pvt Ltd",
            role="Flutter Developer",
            job_location="Ahmedabad",
        )
        with get_conn(self.db_path) as conn:
            conn.execute("UPDATE jobs SET status='APPLIED_EMAIL' WHERE url='https://example.org/acme/flutter'")

        qa = QAAgent(settings)
        draft = _sample_draft()

        # Same role + normalized company -> QA_REJECTED (not manual_review)
        res_same = qa.review(
            url="https://otherboard.org/acme/flutter",
            company="Acme",
            role="Flutter Developer",
            job_location="Ahmedabad",
            hr_email="hr@acme.com",
            draft=draft,
            resume_text="Flutter 1 year",
            run_llm_audit=False,
        )
        self.assertFalse(res_same.approved)
        self.assertFalse(res_same.manual_review)

        # Different role at same company -> MANUAL_REVIEW
        res_diff = qa.review(
            url="https://otherboard.org/acme/android",
            company="Acme",
            role="Android Developer",
            job_location="Ahmedabad",
            hr_email="hr@acme.com",
            draft=draft,
            resume_text="Flutter 1 year",
            run_llm_audit=False,
        )
        self.assertFalse(res_diff.approved)
        self.assertTrue(res_diff.manual_review)
        self.assertIn("MANUAL_REVIEW", "; ".join(res_diff.errors))

        # Same company + same role + different location -> MANUAL_REVIEW
        res_loc = qa.review(
            url="https://otherboard.org/acme/flutter-pune",
            company="Acme",
            role="Flutter Developer",
            job_location="Pune",
            hr_email="hr@acme.com",
            draft=draft,
            resume_text="Flutter 1 year",
            run_llm_audit=False,
        )
        self.assertFalse(res_loc.approved)
        self.assertTrue(res_loc.manual_review)

        # Legacy Excel: same role -> reject; different role -> MANUAL_REVIEW
        res_xl_same = qa.review(
            url="https://example.org/legacy/1",
            company="Legacy Corp",
            role="Flutter Developer",
            hr_email="",
            draft=draft,
            resume_text="Flutter 1 year",
            run_llm_audit=False,
        )
        self.assertFalse(res_xl_same.approved)
        self.assertFalse(res_xl_same.manual_review)

        res_xl_diff = qa.review(
            url="https://example.org/legacy/2",
            company="Legacy Corp",
            role="Mobile App Intern",
            hr_email="",
            draft=draft,
            resume_text="Flutter 1 year",
            run_llm_audit=False,
        )
        self.assertFalse(res_xl_diff.approved)
        self.assertTrue(res_xl_diff.manual_review)

    # --- TASK 4: Stop ineligible jobs from consuming quota / Gemini calls ---
    def test_task4_ineligible_jobs_deferred_before_tailor_and_quota(self) -> None:
        settings = _make_settings(self.tmp_dir)
        # Insert 1 Tier-3 job and 1 Tier-1 job
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/t3",
            company="Far Corp",
            role="Flutter Developer",
            job_location="Bengaluru",
            priority_tier=3,
            india_remote_eligible="NO",
            discovery_score=95,
        )
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/t1",
            company="Local Corp",
            role="Flutter Developer",
            job_location="Ahmedabad",
            priority_tier=1,
            discovery_score=80,
        )

        mgr = ManagerAgent(settings)
        mgr.scout.discover = MagicMock(return_value=0)
        mgr.tailor.draft = MagicMock(return_value=_sample_draft(8))
        mgr.tailor._resume_text = "Flutter 1 year"
        mgr.qa.review = MagicMock(return_value=MagicMock(approved=True, errors=[], severity="NONE", manual_review=False))
        mgr.executor.execute = MagicMock(return_value="AWAITING_APPROVAL")

        with patch("agents.manager_agent.check_bounces", return_value=[]):
            mgr.run(dry_run=True, limit=1)

        # Tier-3 must NOT be tailored or consume limit=1; Tier-1 gets the slot
        self.assertEqual(mgr.tailor.draft.call_count, 1)
        self.assertEqual(mgr.tailor.draft.call_args.kwargs["company"], "Local Corp")
        with get_conn(self.db_path) as conn:
            t3_status = conn.execute("SELECT status FROM jobs WHERE url='https://example.org/t3'").fetchone()["status"]
        self.assertEqual(t3_status, "DISCOVERED")

    # --- TASK 5: Stale manual CSV exports ---
    def test_task5_dashboard_mutation_refreshes_manual_csv_exports(self) -> None:
        settings = _make_settings(self.tmp_dir)
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/manual-1",
            company="Manual Co",
            role="Flutter Developer",
            priority_tier=1,
        )
        with get_conn(self.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs WHERE url='https://example.org/manual-1'").fetchone()["id"]
        update_job(self.db_path, jid, status="MANUAL_REVIEW", error="ERR_NO_FORM")

        handler_cls = make_handler(settings)
        server = HTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn_http = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn_http.request(
                "POST",
                "/api/update_job",
                body=json.dumps({"id": jid, "status": "APPLIED_FORM", "note": "Applied manually"}),
                headers={"Content-Type": "application/json"},
            )
            resp = conn_http.getresponse()
            self.assertEqual(resp.status, 200)
            resp.read()

            csv_path = settings.exports_dir / "manual_queue.csv"
            self.assertTrue(csv_path.exists())
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 0)
        finally:
            server.shutdown()
            server.server_close()

    # --- PART B: Additional Acceptance Regression Tests ---
    def test_partb_1_queue_starvation_tier3_score100_does_not_block_tier1_score70(self) -> None:
        settings = _make_settings(self.tmp_dir)
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/t3-100",
            company="Tier3 MaxScore",
            role="Flutter Developer",
            job_location="Bengaluru",
            priority_tier=3,
            india_remote_eligible="NO",
            discovery_score=100,
        )
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/t1-70",
            company="Tier1 Local70",
            role="Flutter Developer",
            job_location="Ahmedabad",
            priority_tier=1,
            india_remote_eligible="UNKNOWN",
            discovery_score=70,
        )

        mgr = ManagerAgent(settings)
        mgr.scout.discover = MagicMock(return_value=0)
        mgr.tailor.draft = MagicMock(return_value=_sample_draft(8))
        mgr.tailor._resume_text = "Flutter 1 year"
        mgr.qa.review = MagicMock(return_value=MagicMock(approved=True, errors=[], severity="NONE", manual_review=False))
        mgr.executor.execute = MagicMock(return_value="AWAITING_APPROVAL")

        with patch("agents.manager_agent.check_bounces", return_value=[]):
            mgr.run(dry_run=True, limit=1)

        self.assertEqual(mgr.tailor.draft.call_count, 1)
        self.assertEqual(mgr.tailor.draft.call_args.kwargs["company"], "Tier1 Local70")
        with get_conn(self.db_path) as conn:
            t3_row = conn.execute("SELECT status, tailor_score FROM jobs WHERE url='https://example.org/t3-100'").fetchone()
        self.assertEqual(t3_row["status"], "DISCOVERED")
        self.assertIsNone(t3_row["tailor_score"])

    def test_partb_2_mixed_queue_many_deferred_terminates_cleanly(self) -> None:
        settings = _make_settings(self.tmp_dir)
        for i in range(60):
            upsert_verified_vacancy(
                self.db_path,
                url=f"https://example.org/deferred-{i}",
                company=f"Deferred Co {i}",
                role="Flutter Developer",
                job_location="Pune",
                priority_tier=3,
                discovery_score=90,
            )
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/local-hit",
            company="Local Hit",
            role="Flutter Developer",
            job_location="Gandhinagar",
            priority_tier=1,
            discovery_score=75,
        )
        mgr = ManagerAgent(settings)
        mgr.scout.discover = MagicMock(return_value=0)
        mgr.tailor.draft = MagicMock(return_value=_sample_draft(8))
        mgr.tailor._resume_text = "Flutter 1 year"
        mgr.qa.review = MagicMock(return_value=MagicMock(approved=True, errors=[], severity="NONE", manual_review=False))
        mgr.executor.execute = MagicMock(return_value="AWAITING_APPROVAL")

        with patch("agents.manager_agent.check_bounces", return_value=[]):
            mgr.run(dry_run=True, limit=1)

        self.assertEqual(mgr.tailor.draft.call_count, 1)
        self.assertEqual(mgr.tailor.draft.call_args.kwargs["company"], "Local Hit")

    def test_partb_3_and_4_india_remote_unknown_deferred_while_tier1_local_runs_without_remote_yes(self) -> None:
        settings = _make_settings(self.tmp_dir)
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/remote-unk",
            company="Remote Unknown Co",
            role="Flutter Developer",
            job_location="Remote",
            workplace_type="remote",
            india_remote_eligible="UNKNOWN",
            priority_tier=2,
            discovery_score=90,
        )
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/ahm-no-remote",
            company="Ahmedabad OnSite",
            role="Flutter Developer",
            job_location="Gandhinagar, Gujarat",
            workplace_type="onsite",
            india_remote_eligible="NO",
            priority_tier=1,
            discovery_score=80,
        )
        mgr = ManagerAgent(settings)
        mgr.scout.discover = MagicMock(return_value=0)
        mgr.tailor.draft = MagicMock(return_value=_sample_draft(8))
        mgr.tailor._resume_text = "Flutter 1 year"
        mgr.qa.review = MagicMock(return_value=MagicMock(approved=True, errors=[], severity="NONE", manual_review=False))
        mgr.executor.execute = MagicMock(return_value="AWAITING_APPROVAL")

        with patch("agents.manager_agent.check_bounces", return_value=[]):
            mgr.run(dry_run=True, limit=5)

        self.assertEqual(mgr.tailor.draft.call_count, 1)
        self.assertEqual(mgr.tailor.draft.call_args.kwargs["company"], "Ahmedabad OnSite")
        with get_conn(self.db_path) as conn:
            rem_status = conn.execute("SELECT status FROM jobs WHERE url='https://example.org/remote-unk'").fetchone()["status"]
        self.assertEqual(rem_status, "DISCOVERED")

    def test_partb_5_null_legacy_scores_do_not_crash_migration_sort_or_dashboard(self) -> None:
        with get_conn(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO jobs (url, company, role, status, match_score, discovery_score, tailor_score, created_at, updated_at)
                VALUES ('https://ex.com/nullscore', 'NullCo', 'Flutter Developer', 'DISCOVERED', NULL, NULL, NULL, '2026-12-25', '2026-12-25')
                """
            )
        init_db(self.db_path)
        pending = get_pending_jobs(self.db_path, limit=10)
        self.assertEqual(len(pending), 1)
        dash = _load_db_data(self.db_path, self.tmp_dir / "proofs")
        self.assertEqual(len(dash["jobs"]), 1)
        self.assertIsNone(dash["jobs"][0]["discovery_score"])
        self.assertIsNone(dash["jobs"][0]["tailor_score"])

    def test_partb_6_dashboard_matches_shared_classification_when_job_location_populated(self) -> None:
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/loc-mismatch",
            company="Remote-Sounding Name",
            role="Flutter Developer",
            job_location="Prahlad Nagar, Ahmedabad, Gujarat",
            workplace_type="remote",
            priority_tier=3,  # stale/incorrect tier in DB
        )
        update_job(self.db_path, 1, qa_notes="Remote US only", error="Remote")
        expected_city, expected_tier, _ = classify_location_and_tier(
            job_location="Prahlad Nagar, Ahmedabad, Gujarat",
            workplace_type="remote",
            company="Remote-Sounding Name",
            role="Flutter Developer",
            url="https://example.org/loc-mismatch",
        )
        dash = _load_db_data(self.db_path, self.tmp_dir / "proofs")
        self.assertEqual(dash["jobs"][0]["city"], expected_city)
        self.assertEqual(dash["jobs"][0]["priority_tier"], expected_tier)
        self.assertEqual(expected_tier, 1)

    def test_partb_7_fuzzy_duplicate_never_bypasses_cooldown_or_manual_review(self) -> None:
        settings = _make_settings(self.tmp_dir)
        upsert_verified_vacancy(
            self.db_path,
            url="https://example.org/fuzzy/1",
            company="FuzzyTech Solutions Pvt Ltd",
            role="Flutter Developer",
            job_location="Ahmedabad",
        )
        with get_conn(self.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET status='APPLIED_EMAIL', hr_email='hr@fuzzytech.com' WHERE url='https://example.org/fuzzy/1'"
            )

        qa = QAAgent(settings)
        draft = _sample_draft()

        # Fuzzy-similar role title at same company & location -> EXACT_DUPLICATE (QA_REJECTED)
        res_fuzzy_same = qa.review(
            url="https://other.org/fuzzy/2",
            company="FuzzyTech",
            role="Flutter Developer!",
            job_location="Ahmedabad",
            hr_email="hr@fuzzytech.com",
            draft=draft,
            resume_text="Flutter 1 year",
            run_llm_audit=False,
        )
        self.assertFalse(res_fuzzy_same.approved)
        self.assertFalse(res_fuzzy_same.manual_review)

        # Different role at same company -> MANUAL_REVIEW + cooldown preserved, never auto-approved
        res_diff_role = qa.review(
            url="https://other.org/fuzzy/3",
            company="FuzzyTech",
            role="Mobile QA Engineer",
            job_location="Ahmedabad",
            hr_email="hr@fuzzytech.com",
            draft=draft,
            resume_text="Flutter 1 year",
            run_llm_audit=False,
        )
        self.assertFalse(res_diff_role.approved)
        self.assertTrue(res_diff_role.manual_review)
        self.assertEqual(res_diff_role.severity, "HIGH")


if __name__ == "__main__":
    unittest.main()
