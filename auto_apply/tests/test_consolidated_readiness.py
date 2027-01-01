from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from agents.manager_agent import ManagerAgent
from agents.scout_agent import ScoutAgent
from config import Settings, get_settings
from dashboard import generate_dashboard
from db import create_approval_request, get_conn, init_db, insert_job_if_new, update_job
from form_applier import apply_via_form
from serve_dashboard import make_handler


def _settings(tmp_dir: Path, *, auto_submit: bool = True) -> Settings:
    pdf = tmp_dir / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 mock")
    return Settings(
        gemini_api_key="mock-key",
        gmail_address="sender@example.com",
        gmail_app_password="mock",
        resume_pdf_path=pdf,
        tracker_xlsx_path=tmp_dir / "none.xlsx",
        companies_xlsx_path=tmp_dir / "none2.xlsx",
        db_path=tmp_dir / "state.db",
        proofs_dir=tmp_dir / "proofs",
        reports_dir=tmp_dir / "reports",
        exports_dir=tmp_dir / "exports",
        target_roles=["Flutter Developer"],
        target_locations=["Ahmedabad"],
        max_daily_applications=10,
        auto_send_emails=False,
        auto_submit_forms=auto_submit,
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


class TestConsolidatedReadiness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.settings = _settings(self.tmp_dir)
        init_db(self.settings.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_get_settings_enforces_safe_defaults_even_with_unsafe_env(self) -> None:
        with patch.dict(
            os.environ,
            {
                "AUTO_SEND_EMAILS": "true",
                "AUTO_SUBMIT_FORMS": "true",
                "REQUIRE_EXPLICIT_APPROVAL": "false",
                "ALLOW_LIVE_OUTREACH": "false",
            },
            clear=False,
        ):
            s = get_settings()
        self.assertFalse(s.auto_send_emails)
        self.assertFalse(s.auto_submit_forms)
        self.assertTrue(s.require_explicit_approval)

    def test_scout_and_manager_skip_irrelevant_and_pass_jd_text(self) -> None:
        insert_job_if_new(self.settings.db_path, url="https://boards.greenhouse.io/a/1", company="CoA", role="PHP Dev", priority_tier=1)
        insert_job_if_new(self.settings.db_path, url="https://boards.greenhouse.io/a/2", company="CoB", role="Flutter Dev", priority_tier=1)
        with get_conn(self.settings.db_path) as conn:
            id1 = conn.execute("SELECT id FROM jobs WHERE url = 'https://boards.greenhouse.io/a/1'").fetchone()["id"]
            id2 = conn.execute("SELECT id FROM jobs WHERE url = 'https://boards.greenhouse.io/a/2'").fetchone()["id"]
            conn.execute("UPDATE jobs SET match_category = 'NOT_RELEVANT' WHERE id = ?", (id1,))
            conn.execute("UPDATE jobs SET jd_text = 'Real Flutter JD snippet with Firebase' WHERE id = ?", (id2,))

        scout = ScoutAgent(self.settings)
        pending = scout.fetch_pending(limit=10)
        self.assertEqual(len(pending), 2)
        self.assertEqual(pending[1].jd_text, "Real Flutter JD snippet with Firebase")

        mgr = ManagerAgent(self.settings)
        draft_calls: list[str] = []

        def _fake_draft(*, company, role, job_url, job_snippet=""):
            draft_calls.append(job_snippet)
            from tailor import TailoredApplication
            return TailoredApplication(
                match_score=3,
                should_apply=False,
                skip_reason="Mock stop",
                application_message="Mock message text",
                email_subject="Mock",
                email_body="Hi,\n\nLine 2",
            )

        with patch.object(mgr.scout, "discover", return_value=0), patch(
            "agents.manager_agent.check_bounces", return_value=[]
        ), patch.object(mgr.tailor, "draft", side_effect=_fake_draft):
            mgr.run(dry_run=True, limit=10)

        # TailorAgent was called ONLY for CoB (NOT_RELEVANT CoA was skipped without Gemini call)
        self.assertEqual(draft_calls, ["Real Flutter JD snippet with Firebase"])
        with get_conn(self.settings.db_path) as conn:
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id = ?", (id1,)).fetchone()["status"], "SKIPPED")

    def test_serve_dashboard_approval_endpoints_and_qa_guard(self) -> None:
        import urllib.error
        import urllib.request

        insert_job_if_new(self.settings.db_path, url="https://co.in/careers", company="Co", role="Flutter", hr_email="hr@co.in")
        with get_conn(self.settings.db_path) as conn:
            jid = conn.execute("SELECT id FROM jobs WHERE url = 'https://co.in/careers'").fetchone()["id"]
        update_job(self.settings.db_path, jid, status="AWAITING_APPROVAL")
        req_id = create_approval_request(self.settings.db_path, job_id=jid, channel="EMAIL", target="hr@co.in")

        handler_cls = make_handler(self.settings)
        server = HTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/approve_request",
                data=json.dumps({"request_id": req_id}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["status"], "APPROVED")

            # Duplicate approval on non-PENDING request must return HTTP 409
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()

        # Dashboard HTML contains Pending Approvals and Gmail Events tabs
        html = (self.settings.exports_dir / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("Pending Approvals", html)
        self.assertIn("Gmail Events", html)
        self.assertIn("/api/approve_request", html)

    def test_playwright_local_fixtures_multistep_barriers_and_unsupported(self) -> None:
        fixture_dir = self.tmp_dir / "fixtures"
        fixture_dir.mkdir()
        (fixture_dir / "multistep.html").write_text(
            """
            <!doctype html><html><body>
              <form id="f1">
                <div id="step1">
                  <input name="name" required />
                  <input type="email" name="email" required />
                  <input type="tel" name="phone" />
                  <select name="experience"><option value="">Select</option><option value="1">0-1 years</option></select>
                  <input type="checkbox" name="privacy_consent" />
                  <button type="button" id="nextBtn" onclick="document.getElementById('step1').style.display='none';document.getElementById('step2').style.display='block';">Next</button>
                </div>
                <div id="step2" style="display:none;">
                  <input type="file" name="resume" />
                  <textarea name="message"></textarea>
                  <button type="button" onclick="document.body.innerHTML='<h1>Thank you, application submitted!</h1>';">Submit</button>
                </div>
              </form>
            </body></html>
            """,
            encoding="utf-8",
        )
        (fixture_dir / "legal.html").write_text(
            """
            <!doctype html><html><body>
              <form>
                <p>Are you legally authorized to work without visa sponsorship?</p>
                <input type="email" name="email" />
                <button type="submit">Submit</button>
              </form>
            </body></html>
            """,
            encoding="utf-8",
        )

        class _QuietHandler(SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(fixture_dir), **kwargs)
            def log_message(self, format, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _QuietHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            res_ok = apply_via_form(
                self.settings,
                job_id=901,
                url=f"http://127.0.0.1:{port}/multistep.html",
                message="Flutter developer pitch",
                dry_run=False,
            )
            self.assertEqual(res_ok.status, "APPLIED_FORM", res_ok.error)

            res_legal = apply_via_form(
                self.settings,
                job_id=902,
                url=f"http://127.0.0.1:{port}/legal.html",
                message="Flutter developer pitch",
                dry_run=False,
            )
            self.assertEqual(res_legal.status, "MANUAL_REVIEW")
            self.assertEqual(res_legal.error_code, "ERR_LEGAL_DECLARATION")
        finally:
            srv.shutdown()
            srv.server_close()

        res_wd = apply_via_form(
            self.settings,
            job_id=903,
            url="https://accenture.wd3.myworkdayjobs.com/AccentureCareers",
            message="Flutter",
            dry_run=False,
        )
        self.assertEqual(res_wd.status, "MANUAL_REVIEW")
        self.assertEqual(res_wd.error_code, "ERR_UNSUPPORTED_ATS_WORKDAY")


if __name__ == "__main__":
    unittest.main()
