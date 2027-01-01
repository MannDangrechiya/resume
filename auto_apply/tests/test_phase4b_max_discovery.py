from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from config import Settings
from db import get_conn, init_db, insert_job_if_new, update_job, upsert_company
from discovery_providers import DiscoveredVacancy, ProviderStats
from form_applier import FormResult
from max_discovery import run_max_discovery
from tailor import TailoredApplication


def _mock_mx() -> MagicMock:
    m = MagicMock()
    rec = MagicMock()
    rec.exchange = "aspmx.l.google.com."
    m.resolve.return_value = [rec]
    return m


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


def _draft(company: str = "RealCo") -> TailoredApplication:
    return TailoredApplication(
        match_score=9,
        should_apply=True,
        skip_reason="",
        application_message=f"Flutter developer applying to {company} with 1 year experience.",
        email_subject=f"Junior Flutter Developer at {company}",
        email_body=(
            f"Hi {company} Hiring Team,\n\n"
            "I am a Flutter developer with 1 year of experience and available from 1 January 2027.\n\n"
            "- Built Flutter apps with Provider and Firebase\n"
            "- Integrated REST APIs and Git workflows\n"
            "- Published 6 pub.dev packages\n\n"
            "GitHub: https://github.com/MannDangrechiya\n"
            "Best regards,\nMann Dangrechiya"
        ),
    )


class _StubProvider:
    def __init__(self, name: str, vacs: list[DiscoveredVacancy], stats: ProviderStats | None = None, exc: Exception | None = None) -> None:
        self.name = name
        self._vacs = vacs
        self._stats = stats or ProviderStats(provider=name, companies_scanned=1, listings_retrieved=len(vacs), outcome="SUCCESS" if vacs else "EMPTY")
        self._exc = exc

    def discover(self, client=None):
        if self._exc is not None:
            raise self._exc
        return list(self._vacs), self._stats


def _vac(
    *,
    company: str = "AcmeTech",
    title: str = "Junior Flutter Developer",
    source: str = "greenhouse_api",
    listing_url: str = "https://boards.greenhouse.io/acmetech/jobs/1",
    application_url: str = "",
    ats_provider: str = "greenhouse",
    ats_job_id: str = "1",
    location: str = "Ahmedabad, Gujarat, India",
    description: str = "0-1 years Flutter Dart Firebase REST API Git",
    hr_email: str = "",
    is_open: bool = True,
    source_evidence: str = "greenhouse_public_api:acmetech",
) -> DiscoveredVacancy:
    return DiscoveredVacancy(
        company=company,
        title=title,
        source=source,
        listing_url=listing_url,
        application_url=application_url or listing_url,
        ats_provider=ats_provider,
        ats_job_id=ats_job_id,
        location=location,
        description=description,
        hr_email=hr_email,
        is_open=is_open,
        source_evidence=source_evidence,
    )


class TestPhase4BMaxDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="p4b_max_"))
        self.settings = _make_settings(self.tmp)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_target_validation_and_counts_only_new_unique_qualified_vacancies(self) -> None:
        with self.assertRaises(ValueError):
            run_max_discovery(self.settings, target_new_qualified=0)

        # Pre-existing active job and pre-existing applied job must NOT count toward N
        insert_job_if_new(self.settings.db_path, url="https://boards.greenhouse.io/existing/jobs/10", company="ExistingCo", role="Flutter Developer")
        with get_conn(self.settings.db_path) as conn:
            ex_id = int(conn.execute("SELECT id FROM jobs").fetchone()["id"])
        update_job(self.settings.db_path, ex_id, status="APPLIED_FORM")
        with get_conn(self.settings.db_path) as conn:
            conn.execute("UPDATE jobs SET ats_provider='greenhouse', ats_job_id='10', applied_at='2026-12-20T10:00:00+0530' WHERE id = ?", (ex_id,))

        vacs = [
            # Pre-existing applied duplicate -> excluded
            _vac(company="ExistingCo", listing_url="https://boards.greenhouse.io/existing/jobs/10?utm_source=x", ats_job_id="10"),
            # Closed / irrelevant / senior / generic / guessed -> excluded
            _vac(company="ClosedCo", listing_url="https://boards.greenhouse.io/closed/jobs/11", ats_job_id="11", is_open=False),
            _vac(company="SeniorCo", title="Senior Flutter Lead", listing_url="https://boards.greenhouse.io/senior/jobs/12", ats_job_id="12"),
            _vac(company="BackendCo", title="Java Backend Developer", description="Spring Boot microservices", listing_url="https://boards.greenhouse.io/back/jobs/13", ats_job_id="13"),
            _vac(company="GenPage", source="official_career_page", ats_provider="", ats_job_id="", listing_url="https://genpage.in/careers", hr_email="careers@genpage.in", source_evidence="mailto:https://genpage.in/careers"),
            _vac(company="AggOnly", source="simplyhired_in", ats_provider="", ats_job_id="", listing_url="https://www.simplyhired.co.in/job/abc", hr_email="careers@aggonly.in", source_evidence="simplyhired_detail:abc"),
            # 2 genuinely different qualified vacancies at same company + 1 cross-provider duplicate + 1 URL-tracking duplicate + 1 published email vacancy
            _vac(company="MultiCo", title="Junior Flutter Developer", listing_url="https://boards.greenhouse.io/multico/jobs/21", ats_job_id="21"),
            _vac(company="MultiCo", title="Flutter Mobile Engineer", listing_url="https://boards.greenhouse.io/multico/jobs/22", ats_job_id="22"),
            _vac(company="MultiCo", title="Junior Flutter Developer", listing_url="https://boards.greenhouse.io/multico/jobs/21?utm_medium=social", ats_job_id="21"),
            _vac(company="EmailCo", source="official_career_jsonld", ats_provider="", ats_job_id="", listing_url="https://emailco.in/careers/flutter-1", hr_email="careers@emailco.in", source_evidence="mailto:https://emailco.in/careers/flutter-1"),
        ]
        cross_prov = _StubProvider(
            "official_career_page",
            [_vac(company="MultiCo", title="Junior Flutter Developer", source="official_career_jsonld", ats_provider="", ats_job_id="", listing_url="https://multico.in/careers/flutter", application_url="https://boards.greenhouse.io/multico/jobs/21", source_evidence="jsonld_jobposting:https://multico.in/careers")],
        )

        with patch("email_verifier.dns.resolver.Resolver", return_value=_mock_mx()):
            res = run_max_discovery(
                self.settings,
                target_new_qualified=4,
                providers_override=[_StubProvider("greenhouse", vacs), cross_prov],
            )

        self.assertFalse(res["target_reached"])
        self.assertEqual(res["stop_reason"], "SOURCE_EXHAUSTED")
        self.assertEqual(res["new_qualified_count"], 3)
        self.assertEqual(res["metrics"]["official_form_vacancies"], 2)
        self.assertEqual(res["metrics"]["published_email_vacancies"], 1)
        self.assertEqual(res["metrics"]["cross_provider_duplicates"], 2)
        self.assertEqual(res["metrics"]["existing_duplicates"], 1)
        # Existing applied job status and applied_at untouched
        with get_conn(self.settings.db_path) as conn:
            ex = conn.execute("SELECT status, applied_at FROM jobs WHERE id = ?", (ex_id,)).fetchone()
        self.assertEqual(ex["status"], "APPLIED_FORM")
        self.assertEqual(ex["applied_at"], "2026-12-20T10:00:00+0530")

    def test_2_stops_on_target_overshoot_source_exhausted_budgets_and_block_threshold(self) -> None:
        # 1) Overshoot reports real count (2 > target 1) and stops scheduling provider 2
        p1 = _StubProvider(
            "greenhouse",
            [
                _vac(company="Co1", listing_url="https://boards.greenhouse.io/co1/jobs/1", ats_job_id="1"),
                _vac(company="Co2", listing_url="https://boards.greenhouse.io/co2/jobs/2", ats_job_id="2"),
            ],
        )
        p2_called = False

        class _P2(_StubProvider):
            def discover(self, client=None):
                nonlocal p2_called
                p2_called = True
                return [], ProviderStats(provider="ashby")

        res_over = run_max_discovery(self.settings, target_new_qualified=1, providers_override=[p1, _P2("ashby", [])])
        self.assertTrue(res_over["target_reached"])
        self.assertEqual(res_over["new_qualified_count"], 2)
        self.assertFalse(p2_called)

        # 2) Zero results -> SOURCE_EXHAUSTED & target_reached=False
        res_empty = run_max_discovery(self.settings, target_new_qualified=5, providers_override=[_StubProvider("greenhouse", [])])
        self.assertFalse(res_empty["target_reached"])
        self.assertEqual(res_empty["stop_reason"], "SOURCE_EXHAUSTED")
        self.assertEqual(res_empty["new_qualified_count"], 0)

        # 3) Provider exception is isolated & stops cleanly without infinite retries
        res_err = run_max_discovery(
            self.settings,
            target_new_qualified=5,
            providers_override=[_StubProvider("greenhouse", [], exc=RuntimeError("boom")), _StubProvider("ashby", [])],
        )
        self.assertFalse(res_err["target_reached"])
        self.assertEqual(res_err["per_provider"]["greenhouse"]["errors"], 1)
        self.assertEqual(res_err["source_health"]["error_sources"], 1)

        # 4) Block threshold stops controller cleanly
        blk_stats = ProviderStats(provider="greenhouse", companies_scanned=1, outcome="BLOCKED", errors=["HTTP 403"])
        res_blk = run_max_discovery(
            self.settings,
            target_new_qualified=5,
            stop_on_block_threshold=1,
            providers_override=[_StubProvider("greenhouse", [], stats=blk_stats)],
        )
        self.assertEqual(res_blk["stop_reason"], "BLOCK_THRESHOLD_REACHED")

        # 5) Request budget enforced
        res_req = run_max_discovery(
            self.settings,
            target_new_qualified=5,
            max_total_requests=1,
            providers_override=[_StubProvider("greenhouse", []), _StubProvider("ashby", [])],
        )
        self.assertEqual(res_req["stop_reason"], "REQUEST_BUDGET_EXHAUSTED")

    def test_3_rotates_ats_and_skips_directory_domains_without_deleting_history(self) -> None:
        upsert_company(self.settings.db_path, company_domain="topappdevelopmentcompanies.com", name="TopAppDir", career_url="https://topappdevelopmentcompanies.com/directory")
        upsert_company(self.settings.db_path, company_domain="appdevelopmentcompanies.co", name="AppDevDir", career_url="https://appdevelopmentcompanies.co/list")
        upsert_company(self.settings.db_path, company_domain="realco.in", name="RealCo", career_url="https://realco.in/careers")
        upsert_company(self.settings.db_path, company_domain="gh1.in", name="GH1", ats_provider="greenhouse", ats_slug="gh1")
        upsert_company(self.settings.db_path, company_domain="gh2.in", name="GH2", ats_provider="greenhouse", ats_slug="gh2")

        seen_gh_slugs: list[str] = []
        seen_career_domains: list[str] = []

        def _fake_gh(self_p, client=None):
            for b in self_p.boards:
                seen_gh_slugs.append(b["slug"])
            return [], ProviderStats(provider="greenhouse", companies_scanned=len(self_p.boards), outcome="EMPTY")

        def _fake_cp(self_p, client=None):
            for s in self_p.sites:
                seen_career_domains.append(s["company_domain"])
            return [], ProviderStats(
                provider="official_career_page",
                companies_scanned=len(self_p.sites),
                outcome="EMPTY",
                site_outcomes=[{"company_domain": s["company_domain"], "career_url": s["career_url"], "ok": True, "listings": 0, "error": "", "error_category": "", "retryable": False, "status_code": 200} for s in self_p.sites],
            )

        with patch("discovery_providers.GreenhouseProvider.discover", _fake_gh), patch(
            "discovery_providers.OfficialCareerPageProvider.discover", _fake_cp
        ):
            res = run_max_discovery(
                self.settings,
                target_new_qualified=5,
                ats_boards_per_cycle=1,
                career_sites_per_cycle=1,
                max_cycles=3,
            )

        self.assertEqual(seen_gh_slugs, ["gh1", "gh2"])
        self.assertEqual(seen_career_domains, ["realco.in"])
        self.assertGreaterEqual(res["source_health"]["skipped_directory_sources"], 2)
        with get_conn(self.settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0], 5)

    def test_4_optional_incremental_preparation_never_executes_or_schedules_followups(self) -> None:
        vacs = [_vac(company="PrepCo", listing_url="https://boards.greenhouse.io/prepco/jobs/55", ats_job_id="55")]
        with patch("agents.tailor_agent.TailorAgent.draft", return_value=_draft("PrepCo")), patch(
            "agents.tailor_agent.extract_resume_text", return_value="Flutter Dart 1 year Firebase REST API Git"
        ), patch("agents.qa_agent.QAAgent._gemini_factuality_audit", return_value=[]), patch(
            "agents.executor_agent.send_cold_email"
        ) as mock_send, patch(
            "agents.executor_agent.apply_via_form",
            return_value=FormResult(status="APPLIED_FORM", proof_path="proof.png"),
        ) as mock_form, patch(
            "agents.executor_agent.schedule_followup_draft"
        ) as mock_fu:
            res = run_max_discovery(
                self.settings,
                target_new_qualified=1,
                prepare_incremental=True,
                providers_override=[_StubProvider("greenhouse", vacs)],
            )

        self.assertTrue(res["target_reached"])
        self.assertEqual(res["metrics"]["prepared_approval_requested"], 1)
        mock_send.assert_not_called()
        mock_form.assert_called_once()
        self.assertTrue(mock_form.call_args.kwargs.get("dry_run"))
        mock_fu.assert_not_called()
        with get_conn(self.settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT status FROM approval_requests").fetchone()[0], "PENDING")
            self.assertEqual(conn.execute("SELECT status FROM jobs").fetchone()[0], "AWAITING_APPROVAL")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM follow_ups").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
