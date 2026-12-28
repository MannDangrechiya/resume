from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from config import DISCOVERY_CONFIG
from db import get_conn, init_db, insert_job_if_new, update_job, upsert_verified_vacancy
from discover import ingest_vacancies
from discovery_providers import (
    AshbyProvider,
    DiscoveredVacancy,
    DiscoveryProvider,
    GreenhouseProvider,
    LeverProvider,
    OfficialCareerPageProvider,
    ProviderRegistry,
    ProviderStats,
)
from job_verifier import (
    Deduplicator,
    classify_flutter_relevance,
    evaluate_location_eligibility,
    extract_experience_requirement,
    normalize_company_name,
    normalize_url,
    score_vacancy,
    verify_vacancy,
)


class _FailingProvider(DiscoveryProvider):
    name = "failing_provider"

    def discover(self, client=None):
        raise RuntimeError("Simulated provider outage")


class _StaticProvider(DiscoveryProvider):
    name = "static_provider"

    def __init__(self, vacs):
        self.vacs = vacs

    def discover(self, client=None):
        return self.vacs, ProviderStats(provider=self.name, companies_scanned=1, listings_retrieved=len(self.vacs))


class TestPhase4And5DiscoveryVerificationMatching(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_1_ahmedabad_radius_filtering(self) -> None:
        ok, cls, _ir, dist = evaluate_location_eligibility("Ahmedabad, Gujarat, India", config=DISCOVERY_CONFIG)
        self.assertTrue(ok)
        self.assertEqual(cls, "NEARBY_AHMEDABAD")
        self.assertEqual(dist, 0.0)

        far_ok, far_cls, _ir2, far_dist = evaluate_location_eligibility("Bengaluru, India", config=DISCOVERY_CONFIG)
        self.assertFalse(far_ok)
        self.assertEqual(far_cls, "NON_ELIGIBLE")
        self.assertGreater(far_dist or 0, 50)

    def test_2_gandhinagar_location_handling(self) -> None:
        ok, cls, _ir, dist = evaluate_location_eligibility("Gandhinagar, Gujarat", config=DISCOVERY_CONFIG)
        self.assertTrue(ok)
        self.assertEqual(cls, "NEARBY_AHMEDABAD")
        self.assertLessEqual(dist or 999, 50)

    def test_3_india_remote_eligibility(self) -> None:
        ok_in, cls_in, ir_in, _ = evaluate_location_eligibility("Remote - India", "remote", "Work from India")
        self.assertTrue(ok_in)
        self.assertEqual(cls_in, "INDIA_REMOTE")
        self.assertEqual(ir_in, "YES")

        ok_us, cls_us, ir_us, _ = evaluate_location_eligibility("Remote", "remote", "Must reside in US only")
        self.assertFalse(ok_us)
        self.assertEqual(cls_us, "NON_ELIGIBLE")
        self.assertEqual(ir_us, "NO")

        ok_amb, _cls_amb, ir_amb, _ = evaluate_location_eligibility("Remote", "remote", "Flexible team environment")
        self.assertFalse(ok_amb)
        self.assertEqual(ir_amb, "UNKNOWN")

    def test_4_fresher_role_detection(self) -> None:
        label, elig = extract_experience_requirement("Junior Flutter Developer", "0-1 years of Flutter experience")
        self.assertEqual(elig, "FRESHER_OK")

        label2, elig2 = extract_experience_requirement("Flutter Intern", "Great for freshers")
        self.assertEqual(elig2, "FRESHER_OK")

    def test_5_senior_only_role_rejection(self) -> None:
        _l1, e1 = extract_experience_requirement("Senior Flutter Engineer", "5+ years experience")
        self.assertEqual(e1, "SENIOR_EXCLUDED")
        _l2, e2 = extract_experience_requirement("Flutter Developer", "Minimum 4 years in mobile development")
        self.assertEqual(e2, "SENIOR_EXCLUDED")

    def test_6_flutter_vs_non_flutter_classification(self) -> None:
        self.assertEqual(classify_flutter_relevance("Flutter Mobile Developer")[0], "FLUTTER_CORE")
        self.assertEqual(classify_flutter_relevance("React Native Developer", "React Native app")[0], "NON_FLUTTER")
        self.assertEqual(classify_flutter_relevance("Kotlin Only Android Engineer")[0], "NON_FLUTTER")
        self.assertEqual(classify_flutter_relevance("Dart Engineer", "Build backend tools in Dart")[0], "DART_ONLY_REVIEW")
        self.assertEqual(classify_flutter_relevance("Android Engineer", "Nice to have Flutter")[0], "INCIDENTAL_FLUTTER")

    def test_7_greenhouse_listing_parsing(self) -> None:
        payload = {
            "jobs": [
                {
                    "id": 12345,
                    "title": "Junior Flutter Developer",
                    "absolute_url": "https://boards.greenhouse.io/acme/jobs/12345",
                    "location": {"name": "Remote - India"},
                    "content": "<p>Flutter, Dart, Firebase, 0-1 years.</p>",
                    "updated_at": "2026-12-20T10:00:00Z",
                }
            ]
        }
        vacs = GreenhouseProvider.parse_response(payload, slug="acme", company="Acme Corp", official_url="https://acme.io")
        self.assertEqual(len(vacs), 1)
        self.assertEqual(vacs[0].ats_provider, "greenhouse")
        self.assertEqual(vacs[0].ats_job_id, "12345")
        self.assertIn("Firebase", vacs[0].description)

    def test_8_lever_listing_parsing(self) -> None:
        payload = [
            {
                "id": "lev-99",
                "text": "Flutter Engineer",
                "hostedUrl": "https://jobs.lever.co/beta/lev-99",
                "applyUrl": "https://jobs.lever.co/beta/lev-99/apply",
                "categories": {"location": "Ahmedabad, India"},
                "workplaceType": "onsite",
                "descriptionPlain": "Flutter and Provider experience.",
                "createdAt": 1700000000000,
            }
        ]
        vacs = LeverProvider.parse_response(payload, slug="beta", company="Beta Labs", official_url="https://beta.in")
        self.assertEqual(len(vacs), 1)
        self.assertEqual(vacs[0].ats_provider, "lever")
        self.assertEqual(vacs[0].ats_job_id, "lev-99")
        self.assertEqual(vacs[0].workplace_type, "onsite")

    def test_9_ashby_listing_parsing(self) -> None:
        payload = {
            "jobs": [
                {
                    "id": "ash-1",
                    "title": "Mobile App Developer (Flutter)",
                    "jobUrl": "https://jobs.ashbyhq.com/gamma/ash-1",
                    "applyUrl": "https://jobs.ashbyhq.com/gamma/ash-1/application",
                    "location": "Remote, India",
                    "isRemote": True,
                    "isListed": True,
                    "descriptionPlain": "Flutter, Dart, REST APIs, Git.",
                    "publishedAt": "2026-12-22",
                }
            ]
        }
        vacs = AshbyProvider.parse_response(payload, slug="gamma", company="Gamma", official_url="https://gamma.dev")
        self.assertEqual(len(vacs), 1)
        self.assertEqual(vacs[0].ats_provider, "ashby")
        self.assertEqual(vacs[0].workplace_type, "remote")

    def test_10_official_career_page_jsonld_verification(self) -> None:
        html = """
        <html><head>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "JobPosting",
          "title": "Junior Flutter Developer",
          "description": "0-1 years Flutter and Firebase in Ahmedabad.",
          "datePosted": "2026-12-20",
          "hiringOrganization": {"name": "AhmTech"},
          "jobLocation": {"address": {"addressLocality": "Ahmedabad", "addressRegion": "Gujarat", "addressCountry": "IN"}},
          "url": "https://ahmtech.in/careers/flutter-dev"
        }
        </script>
        </head><body></body></html>
        """
        vacs = OfficialCareerPageProvider.parse_html(html, career_url="https://ahmtech.in/careers", official_url="https://ahmtech.in")
        self.assertEqual(len(vacs), 1)
        outcome = verify_vacancy(vacs[0])
        self.assertEqual(outcome.verification_status, "VERIFIED_ACTIVE")
        self.assertTrue(outcome.is_official)

    def test_11_expired_job_detection(self) -> None:
        vac = DiscoveredVacancy(
            company="Acme",
            title="Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/acme/jobs/1",
            ats_provider="greenhouse",
            ats_job_id="1",
            description="Sorry, this job has expired and is no longer accepting applications.",
        )
        self.assertEqual(verify_vacancy(vac).verification_status, "VERIFIED_CLOSED")

        vac_unlisted = DiscoveredVacancy(
            company="Gamma",
            title="Flutter Developer",
            source="ashby_api",
            listing_url="https://jobs.ashbyhq.com/gamma/2",
            ats_provider="ashby",
            ats_job_id="2",
            is_open=False,
        )
        self.assertEqual(verify_vacancy(vac_unlisted).verification_status, "VERIFIED_CLOSED")

    def test_12_invalid_and_auth_url_detection(self) -> None:
        bad = DiscoveredVacancy(company="X", title="Flutter", source="manual", listing_url="not-a-url")
        self.assertEqual(verify_vacancy(bad).verification_status, "INVALID_LISTING")

        auth = DiscoveredVacancy(company="X", title="Flutter", source="manual", listing_url="https://x.com/login?next=/apply")
        self.assertEqual(verify_vacancy(auth).verification_status, "NEEDS_REVIEW")

        generic = DiscoveredVacancy(company="X", title="Flutter", source="manual", listing_url="https://x.com/careers")
        self.assertEqual(verify_vacancy(generic).verification_status, "NEEDS_REVIEW")

    def test_13_url_normalization(self) -> None:
        u1 = normalize_url("https://www.acme.io/careers/flutter/?utm_source=indeed&ref=123")
        u2 = normalize_url("https://acme.io/careers/flutter")
        self.assertEqual(u1, u2)

    def test_14_and_15_deduplication_and_cross_source_tracking(self) -> None:
        v1 = DiscoveredVacancy(
            company="Acme Technologies Pvt Ltd",
            title="Junior Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/acme/jobs/777",
            ats_provider="greenhouse",
            ats_job_id="777",
            location="Ahmedabad, Gujarat",
            description="Flutter, Dart, 0-1 years",
        )
        v2 = DiscoveredVacancy(
            company="Acme Technologies",
            title="Junior Flutter Developer",
            source="simplyhired_in",
            listing_url="https://www.simplyhired.co.in/job/abc123",
            location="Ahmedabad, Gujarat",
            description="Flutter role",
        )
        s1 = ingest_vacancies(self.db_path, [v1, v2])
        self.assertEqual(s1["inserted"], 1)
        self.assertEqual(s1["duplicates"], 1)

        with get_conn(self.db_path) as conn:
            sources = conn.execute("SELECT source FROM job_sources").fetchall()
            self.assertEqual(len(sources), 2)

    def test_16_and_17_match_scoring_and_missing_experience(self) -> None:
        high = DiscoveredVacancy(
            company="AhmSoft",
            title="Junior Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/ahmsoft/jobs/1",
            ats_provider="greenhouse",
            ats_job_id="1",
            location="Ahmedabad, India",
            description="0-1 years experience in Flutter, Dart, Provider, Firebase, REST API, Git.",
            is_open=True,
        )
        res_high = score_vacancy(high, verification=verify_vacancy(high))
        self.assertEqual(res_high.category, "HIGH_MATCH")
        self.assertGreaterEqual(res_high.score, 80)

        no_exp = DiscoveredVacancy(
            company="AhmSoft",
            title="Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/ahmsoft/jobs/2",
            ats_provider="greenhouse",
            ats_job_id="2",
            location="Ahmedabad, India",
            description="Work on Flutter mobile apps with Firebase.",
            is_open=True,
        )
        res_no_exp = score_vacancy(no_exp, verification=verify_vacancy(no_exp))
        self.assertEqual(res_no_exp.category, "NEEDS_MANUAL_REVIEW")
        self.assertTrue(any("Experience requirement unclear" in m for m in res_no_exp.missing))

    def test_18_migration_idempotent_on_real_db_copy(self) -> None:
        real_db = BASE_DIR / "state.db"
        copy_db = self.tmp_dir / "real_copy.db"
        src = sqlite3.connect(f"file:{real_db}?mode=ro", uri=True)
        dst = sqlite3.connect(str(copy_db))
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()

        with get_conn(copy_db) as conn:
            before_cnt = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            blocklist_cnt = conn.execute("SELECT COUNT(*) FROM skipped_blocklist").fetchone()[0]
        init_db(copy_db)
        init_db(copy_db)
        with get_conn(copy_db) as conn:
            tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("companies", tables)
            self.assertIn("job_sources", tables)
            self.assertIn("skipped_blocklist", tables)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], before_cnt)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM skipped_blocklist").fetchone()[0], blocklist_cnt)
            self.assertGreaterEqual(before_cnt + blocklist_cnt, 516)

    def test_19_preserves_existing_application_status(self) -> None:
        insert_job_if_new(self.db_path, url="https://boards.greenhouse.io/acme/jobs/555", company="Acme", role="Flutter")
        with get_conn(self.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs WHERE url = 'https://boards.greenhouse.io/acme/jobs/555'").fetchone()["id"]
        update_job(self.db_path, jid, status="APPLIED_EMAIL")

        vac = DiscoveredVacancy(
            company="Acme",
            title="Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/acme/jobs/555",
            ats_provider="greenhouse",
            ats_job_id="555",
            location="Ahmedabad",
            description="Flutter, Dart",
        )
        ingest_vacancies(self.db_path, [vac])
        with get_conn(self.db_path) as conn:
            st = conn.execute("SELECT status, verification_status FROM jobs WHERE id = ?", (jid,)).fetchone()
        self.assertEqual(st["status"], "APPLIED_EMAIL")
        self.assertEqual(st["verification_status"], "DUPLICATE")

    def test_20_dashboard_includes_discovery_fields(self) -> None:
        from dashboard import _load_db_data

        vac = DiscoveredVacancy(
            company="DashCo",
            title="Junior Flutter Developer",
            source="greenhouse_api",
            listing_url="https://boards.greenhouse.io/dashco/jobs/42",
            ats_provider="greenhouse",
            ats_job_id="42",
            location="Ahmedabad, India",
            description="0-1 years Flutter, Dart, Firebase, Provider, Git.",
        )
        ingest_vacancies(self.db_path, [vac])
        data = _load_db_data(self.db_path, self.tmp_dir / "proofs")
        row = next(j for j in data["jobs"] if j["company"] == "DashCo")
        self.assertEqual(row["verification_status"], "VERIFIED_ACTIVE")
        self.assertEqual(row["ats_provider"], "greenhouse")
        self.assertTrue(row["match_category"])

    def test_21_provider_failure_isolation(self) -> None:
        good_vac = DiscoveredVacancy(company="OK", title="Flutter Developer", source="static", listing_url="https://ok.in/job/1")
        registry = ProviderRegistry([_FailingProvider(), _StaticProvider([good_vac])])
        vacs, stats = registry.run_all()
        self.assertEqual(len(vacs), 1)
        self.assertEqual(len(stats), 2)
        self.assertTrue(stats[0].errors)
        self.assertEqual(stats[1].listings_retrieved, 1)

    def test_22_repeated_scan_idempotency(self) -> None:
        vac = DiscoveredVacancy(
            company="RepeatCo",
            title="Junior Flutter Developer",
            source="lever_api",
            listing_url="https://jobs.lever.co/repeatco/r1",
            ats_provider="lever",
            ats_job_id="r1",
            location="Gandhinagar, Gujarat",
            description="0-1 years Flutter, Dart",
        )
        r1 = ingest_vacancies(self.db_path, [vac])
        r2 = ingest_vacancies(self.db_path, [vac])
        self.assertEqual(r1["inserted"], 1)
        self.assertEqual(r2["inserted"], 0)
        self.assertEqual(r2["duplicates"], 1)
        with get_conn(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
