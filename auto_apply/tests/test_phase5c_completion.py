"""Offline regression tests for Phase 5C source recovery & dashboard visibility."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import httpx

import dashboard
import db
import source_recovery


class Phase5CCompletionTests(unittest.TestCase):
    def _setup_db(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "state.db"
        db.init_db(db_path)
        return db_path

    def test_recovery_selects_unknown_unscanned_with_inferred_url_and_fair_non_mnc_order(self) -> None:
        db_path = self._setup_db()
        with db.get_conn(db_path) as conn:
            # MNC with lower id should NOT starve non-MNC company
            conn.execute(
                """
                INSERT INTO companies (
                    id, company_domain, normalized_name, name, official_url, career_url,
                    is_mnc, first_discovered_at, last_checked_at
                ) VALUES (1, 'bigmnc.example', 'bigmnc', 'BigMNC', 'https://bigmnc.example',
                          'https://bigmnc.example/careers', 1,
                          '2026-04-01T09:00:00+05:30', '')
                """
            )
            conn.execute(
                """
                INSERT INTO companies (
                    id, company_domain, normalized_name, name, official_url, career_url,
                    is_mnc, first_discovered_at, last_checked_at
                ) VALUES (2, 'midapp.example', 'midapp', 'MidApp', 'https://midapp.example',
                          'https://midapp.example/careers', 0,
                          '2026-04-01T09:00:00+05:30', '')
                """
            )
            # Pre-staged BLOCKED domain should be excluded from reselection
            conn.execute(
                """
                INSERT INTO companies (
                    id, company_domain, normalized_name, name, official_url, career_url,
                    is_mnc, first_discovered_at, last_checked_at
                ) VALUES (3, 'blockedco.example', 'blockedco', 'BlockedCo', 'https://blockedco.example',
                          'https://blockedco.example/careers', 0,
                          '2026-04-01T09:00:00+05:30', '')
                """
            )

        db.upsert_staged_source(
            db_path,
            company_id=3,
            company_domain="blockedco.example",
            company_name="BlockedCo",
            source_kind="official_root",
            candidate_url="https://blockedco.example",
            state="BLOCKED",
            evidence_source_url="https://blockedco.example",
            error_category="HTTP_403",
        )

        requested_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            requested_urls.append(url)
            if url in ("https://midapp.example", "https://midapp.example/"):
                html = (
                    '<html><body>'
                    '<a href="https://jobs.ashbyhq.com/midapp">Careers</a>'
                    "</body></html>"
                )
                return httpx.Response(200, text=html, headers={"content-type": "text/html"})
            if url == "https://api.ashbyhq.com/posting-api/job-board/midapp":
                payload = {
                    "jobs": [
                        {
                            "id": "job-1",
                            "title": "Flutter Engineer",
                            "location": "Bengaluru, India",
                            "jobUrl": "https://jobs.ashbyhq.com/midapp/job-1",
                        }
                    ]
                }
                return httpx.Response(200, json=payload)
            if url in ("https://bigmnc.example", "https://bigmnc.example/"):
                return httpx.Response(403, text="Forbidden")
            return httpx.Response(404, text="Not Found")

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            res = source_recovery.run_staged_source_recovery(
                db_path,
                max_companies=10,
                max_ats_validations=6,
                stop_on_block_threshold=3,
                client=client,
            )

        # blockedco.example must not be requested
        self.assertFalse(any("blockedco.example" in u for u in requested_urls))
        # midapp.example (is_mnc=0) must be requested before bigmnc.example (is_mnc=1)
        mid_idx = next(i for i, u in enumerate(requested_urls) if "midapp.example" in u)
        mnc_idx = next(i for i, u in enumerate(requested_urls) if "bigmnc.example" in u)
        self.assertLess(mid_idx, mnc_idx)
        self.assertEqual(res["source_attempts"], 2)
        self.assertIsNone(res["actual_http_requests"])  # caller-owned client is not instrumented
        self.assertEqual(res["ats_validated"], 1)
        self.assertEqual(res["blocked"], 1)

        # Cooldown/next_retry_at must be persisted on attempted companies
        with db.get_conn(db_path) as conn:
            row_mid = conn.execute(
                "SELECT last_checked_at, next_retry_at, last_error_category FROM companies WHERE id = 2"
            ).fetchone()
            row_mnc = conn.execute(
                "SELECT last_checked_at, next_retry_at, last_error_category FROM companies WHERE id = 1"
            ).fetchone()
        self.assertTrue(row_mid["last_checked_at"])
        self.assertTrue(row_mid["next_retry_at"])
        self.assertTrue(row_mnc["last_checked_at"])
        self.assertTrue(row_mnc["next_retry_at"])

    def test_activate_validated_source_strictly_requires_validated_official(self) -> None:
        db_path = self._setup_db()
        with db.get_conn(db_path) as conn:
            conn.execute(
                """
                INSERT INTO companies (
                    id, company_domain, normalized_name, name, official_url, career_url,
                    ats_provider, ats_slug, last_error_category, first_discovered_at, last_checked_at
                ) VALUES (10, 'alpha.example', 'alpha', 'Alpha', 'https://alpha.example',
                          'https://alpha.example/old-jobs', '', '', 'HTTP_404',
                          '2026-04-01T09:00:00+05:30', '2026-04-01T09:00:00+05:30')
                """
            )

        non_valid_states = [
            "CANDIDATE",
            "BLOCKED",
            "REJECTED",
            "STALE",
            "NEEDS_MANUAL_REVIEW",
        ]
        for idx, state in enumerate(non_valid_states, start=1):
            sid = db.upsert_staged_source(
                db_path,
                company_id=10,
                company_domain="alpha.example",
                company_name="Alpha",
                source_kind="ats_board",
                candidate_url=f"https://boards.greenhouse.io/alpha{idx}",
                ats_provider="greenhouse",
                ats_slug=f"alpha{idx}",
                state=state,
                evidence_source_url="https://alpha.example",
                evidence_detail=json.dumps({"tenant_match": True}),
            )
            out = source_recovery.activate_validated_source(db_path, sid)
            self.assertFalse(out["activated"], f"State {state} must not activate")

        # Missing official evidence must also be rejected even if state is VALIDATED_OFFICIAL
        sid_no_ev = db.upsert_staged_source(
            db_path,
            company_id=10,
            company_domain="alpha.example",
            company_name="Alpha",
            source_kind="ats_board",
            candidate_url="https://boards.greenhouse.io/alpha-noev",
            ats_provider="greenhouse",
            ats_slug="alpha-noev",
            state="VALIDATED_OFFICIAL",
            evidence_source_url="",
            evidence_detail="{}",
        )
        self.assertFalse(source_recovery.activate_validated_source(db_path, sid_no_ev)["activated"])

        # Validated official ATS board with complete evidence activates cleanly & preserves history
        sid_ok = db.upsert_staged_source(
            db_path,
            company_id=10,
            company_domain="alpha.example",
            company_name="Alpha",
            source_kind="ats_board",
            candidate_url="https://boards.greenhouse.io/alpha",
            ats_provider="greenhouse",
            ats_slug="alpha",
            state="VALIDATED_OFFICIAL",
            evidence_source_url="https://alpha.example",
            evidence_detail=json.dumps({"tenant_match": True, "official_link": True}),
            validated_at="2026-04-15T10:00:00+05:30",
        )
        act = source_recovery.activate_validated_source(db_path, sid_ok)
        self.assertTrue(act["activated"])
        self.assertEqual(act["ats_provider"], "greenhouse")
        self.assertEqual(act["ats_slug"], "alpha")

        with db.get_conn(db_path) as conn:
            comp = conn.execute("SELECT * FROM companies WHERE id = 10").fetchone()
        self.assertEqual(comp["ats_provider"], "greenhouse")
        self.assertEqual(comp["ats_slug"], "alpha")
        self.assertEqual(comp["career_url"], "https://boards.greenhouse.io/alpha")
        self.assertIn("https://alpha.example/old-jobs", comp["source_evidence"] or "")

    def test_dashboard_surfaces_followups_and_stale_executing_readonly(self) -> None:
        db_path = self._setup_db()
        tmp_proofs = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_proofs.cleanup)
        proofs_dir = Path(tmp_proofs.name)
        out_html = proofs_dir / "dashboard.html"

        with db.get_conn(db_path) as conn:
            conn.execute(
                """
                INSERT INTO jobs (id, url, company, role, source, hr_email, status, created_at, updated_at)
                VALUES (101, 'https://beta.example/jobs/101', 'BetaCorp', 'Flutter Dev',
                        'official_career', 'jobs@beta.example', 'AWAITING_APPROVAL',
                        '2026-04-01T09:00:00+05:30', '2026-04-01T09:00:00+05:30')
                """
            )
            conn.execute(
                """
                INSERT INTO approval_requests (
                    id, job_id, channel, target, subject, preview_text, content_hash, status,
                    created_at, decided_at
                ) VALUES (55, 101, 'EMAIL', 'jobs@beta.example', 'App', 'Body', 'h55', 'EXECUTING',
                          '2026-04-01T09:00:00+05:30', '2026-04-01T09:00:00+05:30')
                """
            )
            conn.execute(
                """
                INSERT INTO follow_ups (
                    job_id, provenance_event_id, channel, target, subject, body, due_at, status,
                    created_at, updated_at
                ) VALUES (101, 1, 'EMAIL', 'jobs@beta.example', 'Follow up', 'Checking in',
                          '2026-04-22T09:00:00+05:30', 'DRAFT',
                          '2026-04-15T09:00:00+05:30', '2026-04-15T09:00:00+05:30')
                """
            )

        data = dashboard._load_db_data(db_path, proofs_dir)
        self.assertEqual(len(data["follow_ups"]), 1)
        self.assertEqual(data["follow_ups"][0]["status"], "DRAFT")
        self.assertEqual(len(data["stale_executing"]), 1)
        self.assertEqual(data["stale_executing"][0]["request_id"], 55)

        dashboard.generate_dashboard(db_path, out_html, proofs_dir)
        html_text = out_html.read_text(encoding="utf-8")
        self.assertIn("p46-followups-tbody", html_text)
        self.assertIn("p46-stale-exec-tbody", html_text)
        self.assertIn("jobs@beta.example", html_text)

        # Read-only guarantee: approval_requests and follow_ups remain unchanged
        with db.get_conn(db_path) as conn:
            ar_status = conn.execute("SELECT status FROM approval_requests WHERE id = 55").fetchone()[0]
            fu_status = conn.execute("SELECT status FROM follow_ups WHERE job_id = 101").fetchone()[0]
        self.assertEqual(ar_status, "EXECUTING")
        self.assertEqual(fu_status, "DRAFT")


if __name__ == "__main__":
    unittest.main()
