from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import openpyxl
from pypdf import PdfReader

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from agents.executor_agent import ExecutorAgent
from ats_adapters import detect_adapter
from company_discovery import _clean_maps_company_name, _crawl_company_site, _is_valid_career_link, is_rejected_company_url
from config import Settings
from dashboard import generate_dashboard
from db import (
    VALID_STATUSES,
    compute_application_hash,
    create_approval_request,
    decide_approval_request,
    get_conn,
    get_discovery_health,
    init_db,
    insert_job_if_new,
    invalidate_stale_approvals,
    is_job_approved,
    record_discovery_run,
    update_job,
)
from discover import _extract_excel_leads, ingest_vacancies, sync_excel_companies_to_registry
from discovery_providers import KekaProvider, SimplyHiredProvider, detect_ats_from_url
from job_verifier import verify_vacancy
from serve_dashboard import make_handler
from sync_gmail_applications import match_event_to_job, sync_gmail_events
from tailor import (
    TailoredApplication,
    build_verified_application_answers,
    generate_cover_letter_pdf,
    generate_cover_letter_text,
)


def _settings(tmp_dir: Path, *, companies_xlsx: Path | None = None) -> Settings:
    pdf = tmp_dir / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 mock")
    return Settings(
        gemini_api_key="super-secret-mock-gemini-key-xyz",
        gmail_address="sender@example.com",
        gmail_app_password="super-secret-gmail-app-pw",
        resume_pdf_path=pdf,
        tracker_xlsx_path=tmp_dir / "none_tracker.xlsx",
        companies_xlsx_path=companies_xlsx or (tmp_dir / "none_companies.xlsx"),
        db_path=tmp_dir / "state.db",
        proofs_dir=tmp_dir / "proofs",
        reports_dir=tmp_dir / "reports",
        exports_dir=tmp_dir / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad"],
        max_daily_applications=10,
        auto_send_emails=True,
        auto_submit_forms=True,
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


class TestMasterCompletion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.settings = _settings(self.tmp_dir)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_valid_statuses_include_submitted_failed_cancelled(self) -> None:
        for st in ("DRAFT", "AWAITING_APPROVAL", "APPROVED", "SUBMITTED", "SUBMISSION_FAILED", "CANCELLED"):
            self.assertIn(st, VALID_STATUSES)

    def test_excel_header_detection_rejects_serial_numbers_and_deduplicates(self) -> None:
        xlsx = self.tmp_dir / "companies.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["400 + SERVICE BASED COMPANIES"])
        ws.append(["FOLLOW @handle on IG"])
        ws.append(["S. No.", "Company Name", "Website Link", "Email", "Location"])
        ws.append([1, "AhmSoft Pvt Ltd", "https://ahmsoft.in", "careers@ahmsoft.in", "Ahmedabad"])
        ws.append([2, "AhmSoft Duplicate", "https://www.ahmsoft.in", "", "Ahmedabad"])
        ws.append([3, "12345", "https://numeric.in", "", "Pune"])
        ws.append([4, "BadDirectory", "https://topappdevelopmentcompanies.com", "", "India"])
        ws.append([5, "GnrApps", "https://gnrapps.in", "", "Gandhinagar"])
        wb.save(xlsx)

        s = _settings(self.tmp_dir, companies_xlsx=xlsx)
        leads = _extract_excel_leads(s, applied_companies=set())
        companies = [it["company"] for it in leads]
        self.assertEqual(companies, ["AhmSoft Pvt Ltd", "GnrApps"])
        self.assertEqual(leads[0]["hr_email"], "careers@ahmsoft.in")
        self.assertEqual(leads[0]["priority_tier"], 1)

        res = sync_excel_companies_to_registry(s)
        self.assertEqual(res["upserted"], 2)
        with get_conn(s.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_google_maps_filters_aggregators_and_blogs(self) -> None:
        self.assertTrue(is_rejected_company_url("https://topappdevelopmentcompanies.com"))
        self.assertTrue(is_rejected_company_url("https://bit.ly/abc123"))
        self.assertTrue(is_rejected_company_url("https://geekyants.com/industry-expertise/hiring"))
        self.assertTrue(is_rejected_company_url("https://websenor.com/ai-development-company-india/"))
        self.assertFalse(is_rejected_company_url("https://genuine.in/careers"))
        self.assertTrue(_is_valid_career_link("https://genuine.in/careers", "genuine.in"))
        self.assertTrue(_is_valid_career_link("https://boards.greenhouse.io/genuine", "genuine.in"))
        self.assertFalse(_is_valid_career_link("https://other.com/careers", "genuine.in"))
        self.assertEqual(_clean_maps_company_name("AhmTech's website", "ahmtech.in"), "AhmTech")

        def _fake_get(url: str):
            req = httpx.Request("GET", url)
            if url.rstrip("/") == "https://genuine.in":
                return httpx.Response(200, text="<html><a href='/careers'>Careers</a><a href='/blog/ai'>Blog</a></html>", headers={"content-type": "text/html"}, request=req)
            if url.rstrip("/") == "https://genuine.in/careers":
                return httpx.Response(200, text="<html><body>We hire Flutter and Dart developers. Mail hr@genuine.in</body></html>", headers={"content-type": "text/html"}, request=req)
            return httpx.Response(404, text="", request=req)

        with patch("company_discovery.httpx.Client") as mock_cli:
            inst = mock_cli.return_value.__enter__.return_value
            inst.get.side_effect = _fake_get
            item = _crawl_company_site("Genuine's website", "https://genuine.in", city="Ahmedabad")
        self.assertIsNotNone(item)
        self.assertEqual(item["company"], "Genuine")
        self.assertEqual(item["official_url"], "https://genuine.in")
        self.assertEqual(item["career_url"], "https://genuine.in/careers")
        self.assertEqual(item["hr_email"], "hr@genuine.in")

    def test_keka_provider_detection_and_parsing_and_verification(self) -> None:
        self.assertEqual(detect_ats_from_url("https://webito.keka.com/careers"), ("keka", "webito"))
        self.assertEqual(detect_adapter("https://webito.keka.com/careers/jobdetails/1").name, "keka")

        ident, portal = KekaProvider.extract_portal_config(
            "window.khConfig = { identifier: 'fb55fee4-313c-40c0-b587-28269479f28a', portalName: 'default' };"
        )
        self.assertEqual(ident, "fb55fee4-313c-40c0-b587-28269479f28a")
        self.assertEqual(portal, "default")

        vacs = KekaProvider.parse_response(
            [
                {
                    "id": 901,
                    "title": "Junior Flutter Developer",
                    "description": "<p>0-1 years Flutter Dart Firebase</p>",
                    "jobLocations": [{"city": "Ahmedabad", "state": "Gujarat", "countryName": "India"}],
                    "publishedDate": "2026-12-20T00:00:00Z",
                    "jobTypeName": "Full-time",
                }
            ],
            slug="webito",
            company="Webito Infotech",
            official_url="https://webitoinfotech.com",
        )
        self.assertEqual(len(vacs), 1)
        self.assertEqual(vacs[0].ats_provider, "keka")
        ver = verify_vacancy(vacs[0])
        self.assertEqual(ver.verification_status, "VERIFIED_ACTIVE")
        self.assertTrue(ver.is_official)

        # Rescan of VERIFIED_ACTIVE records existing_active
        s1 = ingest_vacancies(self.settings.db_path, vacs)
        s2 = ingest_vacancies(self.settings.db_path, vacs)
        self.assertEqual(s1["inserted"], 1)
        self.assertEqual(s2["existing_active"], 1)

    def test_simplyhired_salary_employment_type_and_malformed_handling(self) -> None:
        self.assertIsNone(SimplyHiredProvider.parse_detail_html("<html><body>Broken</body></html>", listing_url="https://www.simplyhired.co.in/job/bad"))
        html = """
        <html><body>
        <script id="__NEXT_DATA__" type="application/json">{
          "props": {"pageProps": {
            "jobKey": "sh777",
            "jobFound": true,
            "expired": false,
            "jobTitle": "Flutter Intern",
            "employerName": "GIFTTech",
            "formattedLocation": "GIFT City, Gandhinagar, Gujarat",
            "compensation": "₹12,000 - ₹18,000 a month",
            "jobTypes": ["Internship", "Full-time"],
            "datePublished": 1797407745641,
            "jobDescriptionHtml": "<p>Fresher Flutter Intern with Dart & Firebase</p>"
          }}
        }</script>
        </body></html>
        """
        vac = SimplyHiredProvider.parse_detail_html(html, listing_url="https://www.simplyhired.co.in/job/sh777")
        self.assertIsNotNone(vac)
        self.assertEqual(vac.salary_text, "₹12,000 - ₹18,000 a month")
        self.assertEqual(vac.employment_type, "Internship, Full-time")

    def test_cover_letter_pdf_and_versioned_approval_invalidation(self) -> None:
        draft = TailoredApplication(
            match_score=9,
            should_apply=True,
            application_message="Flutter dev with 1 yr experience.",
            email_subject="Flutter Dev",
            email_body="Hi,\n\nI build Flutter apps.\n\nGitHub: https://github.com/test",
        )
        answers = build_verified_application_answers(self.settings)
        self.assertEqual(answers["salary_expectation"], "UNKNOWN")
        self.assertEqual(answers["work_authorization_legal"], "UNKNOWN")

        cl_text = generate_cover_letter_text(self.settings, company="Acme", role="Junior Flutter", draft=draft)
        cl_pdf = generate_cover_letter_pdf(cl_text, self.tmp_dir / "cl.pdf")
        self.assertTrue(cl_pdf.exists())
        reader = PdfReader(str(cl_pdf))
        self.assertEqual(len(reader.pages), 1)
        self.assertIn("Acme", reader.pages[0].extract_text())

        insert_job_if_new(self.settings.db_path, url="https://acme.in/apply", company="Acme", role="Flutter", hr_email="hr@acme.in")
        with get_conn(self.settings.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs LIMIT 1").fetchone()["id"]
        update_job(self.settings.db_path, jid, status="AWAITING_APPROVAL")

        h1 = compute_application_hash(channel="EMAIL", target="hr@acme.in", subject="Flutter Dev", preview_text=draft.email_body, cover_letter=cl_text)
        h2 = compute_application_hash(channel="EMAIL", target="hr@acme.in", subject="Flutter Dev", preview_text=draft.email_body, cover_letter=cl_text + "\nEdited")
        req_id = create_approval_request(self.settings.db_path, job_id=jid, channel="EMAIL", target="hr@acme.in", subject="Flutter Dev", preview_text=draft.email_body, cover_letter=cl_text, content_hash=h1)
        decide_approval_request(self.settings.db_path, req_id, approved=True, note="Approved v1")

        self.assertTrue(is_job_approved(self.settings.db_path, jid, expected_hash=h1))
        self.assertFalse(is_job_approved(self.settings.db_path, jid, expected_hash=h2))

        cancelled = invalidate_stale_approvals(self.settings.db_path, jid, h2)
        self.assertEqual(cancelled, 1)
        self.assertFalse(is_job_approved(self.settings.db_path, jid, expected_hash=h1))

        # Server rejects stale hash with 409
        req_id2 = create_approval_request(self.settings.db_path, job_id=jid, channel="EMAIL", target="hr@acme.in", subject="Flutter Dev", preview_text=draft.email_body, cover_letter=cl_text, content_hash=h1)
        srv = HTTPServer(("127.0.0.1", 0), make_handler(self.settings))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/approve_request",
                data=json.dumps({"request_id": req_id2, "content_hash": "wrong-hash"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_gmail_thread_matching_and_shared_domain_guard(self) -> None:
        jobs = [{"id": 55, "company": "AcmeLabs", "role": "Junior Flutter Developer", "hr_email": "hr@acmelabs.in", "company_domain": "acmelabs.in"}]
        # Shared ATS vendor domain should NOT falsely match unrelated company
        jid_bad, _ = match_event_to_job(jobs, sender="no-reply@greenhouse.io", subject="Thanks from BetaCorp")
        self.assertIsNone(jid_bad)

        # Thread matching works via sync_gmail_events
        insert_job_if_new(self.settings.db_path, url="https://acmelabs.in/careers", company="AcmeLabs", role="Junior Flutter Developer", hr_email="hr@acmelabs.in")
        with get_conn(self.settings.db_path) as conn:
            real_id = conn.execute("SELECT id FROM jobs LIMIT 1").fetchone()["id"]
        s1 = sync_gmail_events(
            self.settings,
            messages=[{"message_id": "<msg1@acmelabs.in>", "sender": "hr@acmelabs.in", "subject": "Application received", "body": "Thank you for applying", "date": "2026-12-26"}],
            apply_changes=True,
        )
        s2 = sync_gmail_events(
            self.settings,
            messages=[{"message_id": "<msg2@gmail.com>", "thread_id": "<msg1@acmelabs.in>", "sender": "recruiter@gmail.com", "subject": "Next step", "body": "Interview invitation scheduled", "date": "2026-12-27"}],
            apply_changes=True,
        )
        self.assertEqual(s1["matched"], 1)
        self.assertEqual(s2["matched"], 1)
        self.assertEqual(s2["updated_status"], 1)
        with get_conn(self.settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id = ?", (real_id,)).fetchone()["status"], "INTERVIEW")

    def test_discovery_health_and_dashboard_exclude_secrets(self) -> None:
        record_discovery_run(
            self.settings.db_path,
            provider="simplyhired_in",
            companies_scanned=10,
            listings_discovered=8,
            details_fetched=8,
            active_verified=0,
            flutter_verified=7,
            fresher_count=6,
            india_remote_count=2,
            duplicates=1,
            filtered_irrelevant=3,
            errors_count=0,
            duration_sec=2.5,
        )
        health = get_discovery_health(self.settings.db_path)
        self.assertEqual(len(health["providers"]), 1)
        self.assertEqual(health["providers"][0]["flutter_verified"], 7)

        out = generate_dashboard(self.settings.db_path, self.settings.exports_dir / "dashboard.html", self.settings.proofs_dir, resume_root=self.tmp_dir)
        html = out.read_text(encoding="utf-8")
        self.assertIn("Discovery Health", html)
        self.assertIn("Pending Approvals", html)
        self.assertIn("simplyhired_in", html)
        self.assertNotIn("super-secret-mock-gemini-key-xyz", html)
        self.assertNotIn("super-secret-gmail-app-pw", html)


if __name__ == "__main__":
    unittest.main()
