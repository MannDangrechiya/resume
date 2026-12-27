from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from db import (
    backfill_priority_tiers,
    compute_application_hash,
    create_approval_request,
    decide_approval_request,
    get_conn,
    init_db,
    is_job_approved,
    update_job,
    upsert_verified_vacancy,
)
from dashboard import generate_dashboard
from discover import ingest_vacancies
from discovery_providers import DiscoveredVacancy
from job_verifier import classify_experience_detailed, score_vacancy, verify_vacancy


class TestAuditRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="audit_reg_")
        self.db_path = Path(self._tmp) / "test.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_backfill_priority_tiers_preserves_ahmedabad_tier1(self) -> None:
        upsert_verified_vacancy(
            self.db_path,
            url="https://www.simplyhired.co.in/job/ahm-flutter-1",
            company="Savannah Labs LLP",
            role="React Native & Flutter Developer",
            source="simplyhired",
            priority_tier=1,
            job_location="Ellisbridge, Ahmedabad, Gujarat",
            verification_status="NEEDS_REVIEW",
            match_score=98,
            match_category="HIGH_MATCH",
        )
        # Re-running init_db / backfill_priority_tiers must keep Tier 1 via job_location
        backfill_priority_tiers(self.db_path)
        with get_conn(self.db_path) as conn:
            tier = conn.execute(
                "SELECT priority_tier FROM jobs WHERE url = ?",
                ("https://www.simplyhired.co.in/job/ahm-flutter-1",),
            ).fetchone()["priority_tier"]
        self.assertEqual(tier, 1)

    def test_repeated_scan_preserves_needs_review_canonical_status(self) -> None:
        vac = DiscoveredVacancy(
            company="Ahm Startup",
            title="Flutter Developer Intern",
            source="simplyhired",
            listing_url="https://www.simplyhired.co.in/job/repeat-check-1",
            location="Ahmedabad, Gujarat",
            description="Fresher Flutter Developer Intern with Dart and Firebase.",
        )
        r1 = ingest_vacancies(self.db_path, [vac])
        r2 = ingest_vacancies(self.db_path, [vac])
        self.assertEqual(r1["inserted"], 1)
        self.assertEqual(r2["inserted"], 0)
        self.assertEqual(r2["duplicates"], 1)
        with get_conn(self.db_path) as conn:
            row = conn.execute(
                "SELECT verification_status, verification_reason FROM jobs WHERE url = ?",
                (vac.listing_url,),
            ).fetchone()
        self.assertEqual(row["verification_status"], "NEEDS_REVIEW")
        self.assertNotIn("Matched existing canonical vacancy", row["verification_reason"])

    def test_compute_application_hash_invalidates_on_resume_bytes_edit(self) -> None:
        resume = Path(self._tmp) / "resume.pdf"
        resume.write_bytes(b"%PDF-1.4\n%v1\n%%EOF\n")
        upsert_verified_vacancy(
            self.db_path,
            url="https://boards.greenhouse.io/acme/jobs/777",
            company="Acme",
            role="Junior Flutter Developer",
            source="greenhouse",
            verification_status="VERIFIED_ACTIVE",
            match_score=90,
            match_category="HIGH_MATCH",
        )
        with get_conn(self.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs").fetchone()["id"]

        h1 = compute_application_hash(
            channel="EMAIL",
            target="hr@acme.example",
            subject="App",
            preview_text="Body",
            cover_letter="CL",
            resume_path=str(resume),
            answers_json="{}",
        )
        req_id = create_approval_request(
            self.db_path,
            job_id=jid,
            channel="EMAIL",
            target="hr@acme.example",
            subject="App",
            preview_text="Body",
            content_hash=h1,
            resume_path=str(resume),
            cover_letter="CL",
            answers_json="{}",
        )
        decide_approval_request(self.db_path, req_id, approved=True, note="Approved v1")
        self.assertTrue(is_job_approved(self.db_path, jid, expected_hash=h1))

        # Modify resume file contents in-place at identical path
        resume.write_bytes(b"%PDF-1.4\n%v2-updated-skills\n%%EOF\n")
        h2 = compute_application_hash(
            channel="EMAIL",
            target="hr@acme.example",
            subject="App",
            preview_text="Body",
            cover_letter="CL",
            resume_path=str(resume),
            answers_json="{}",
        )
        self.assertNotEqual(h1, h2)
        self.assertFalse(is_job_approved(self.db_path, jid, expected_hash=h2))

    def test_fresher_exclusion_with_minimum_1_year_not_classified_fresher(self) -> None:
        jd = (
            "Junior Flutter Developer. Experience Required: Minimum 1+ Year. "
            "Important: Candidates must have at least 1 year of relevant professional experience. "
            "Notes: This job is not for Fresher candidates, for Fresher we only have Training and internship."
        )
        exp_label, suitability = classify_experience_detailed("Junior Flutter Developer", jd)
        self.assertEqual(exp_label, "1_2_YEARS")
        self.assertEqual(suitability, "POTENTIALLY_SUITABLE")

    def test_0_to_2_years_and_entry_mobile_role_scoring(self) -> None:
        exp2, suit2 = classify_experience_detailed("Flutter Developer", "Requires 2 years of mobile app experience")
        self.assertEqual(exp2, "2_YEARS")
        self.assertEqual(suit2, "POTENTIALLY_SUITABLE")

        vac = DiscoveredVacancy(
            company="AhmApp Co",
            title="Android Developer",
            source="official_career_page",
            listing_url="https://ahmapp.example/career/android",
            application_url="https://ahmapp.example/career/android",
            location="Ahmedabad, Gujarat",
            description="1-2 years experience in Android, Kotlin, Java, Firebase, REST API, Git.",
            is_open=True,
        )
        res = score_vacancy(vac, verification=verify_vacancy(vac))
        self.assertIn(res.category, ("GOOD_MATCH", "NEEDS_MANUAL_REVIEW"))
        self.assertGreaterEqual(res.score, 60)

        vac_fl = DiscoveredVacancy(
            company="AhmFlutter Co",
            title="Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/ahmflutter/jobs/99",
            ats_provider="greenhouse",
            ats_job_id="99",
            location="Gandhinagar, Gujarat",
            description="Requires 1-2 years in Flutter, Dart, Riverpod, Firebase, REST API, Git.",
            is_open=True,
        )
        res_fl = score_vacancy(vac_fl, verification=verify_vacancy(vac_fl))
        self.assertEqual(res_fl.category, "HIGH_MATCH")
        self.assertGreaterEqual(res_fl.score, 85)

    def test_update_job_persists_prepared_artifacts_and_urgent_dashboard(self) -> None:
        upsert_verified_vacancy(
            self.db_path,
            url="https://ahm.example/careers/flutter",
            company="AhmDirect",
            role="Flutter Developer",
            source="official_career_page",
            priority_tier=1,
            job_location="Ahmedabad, Gujarat",
            application_url="https://ahm.example/careers/flutter",
            verification_status="VERIFIED_ACTIVE",
            match_score=95,
            match_category="HIGH_MATCH",
        )
        with get_conn(self.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs").fetchone()["id"]
        update_job(
            self.db_path,
            jid,
            status="AWAITING_APPROVAL",
            cover_letter_text="Cover letter text",
            cover_letter_pdf_path="exports/cover_letters/job_1.pdf",
            resume_path="Mann_Dangrechiya_Resume_2027.pdf",
            application_answers_json='{"experience_years": "1"}',
            prepared_at="2026-12-27 12:20 IST",
        )
        out_html = Path(self._tmp) / "dash.html"
        generate_dashboard(self.db_path, out_html, Path(self._tmp))
        html = out_html.read_text(encoding="utf-8")
        self.assertIn("p46-tab-urgent", html)
        self.assertIn("p46-urgent-tbody", html)
        self.assertIn("AhmDirect", html)


if __name__ == "__main__":
    unittest.main()
