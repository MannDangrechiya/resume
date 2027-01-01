from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from config import get_settings
from dashboard import generate_dashboard
from db import cancel_approval_request, decide_approval_request, export_manual_queues, get_conn, insert_job_if_new, purge_skipped_jobs, update_job


def make_handler(settings):
    exports_dir = settings.exports_dir.resolve()
    proofs_dir = settings.proofs_dir.resolve()
    dashboard_path = (exports_dir / "dashboard.html").resolve()
    resolved_root = settings.db_path.resolve().parent.parent
    legacy_root = resolved_root if (resolved_root / "resume").exists() else settings.db_path.resolve().parent

    def _refresh_dashboard() -> None:
        export_manual_queues(settings.db_path, exports_dir)
        generate_dashboard(settings.db_path, dashboard_path, proofs_dir, resume_root=legacy_root)

    class DashboardHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/", "/dashboard.html", "/exports/dashboard.html"):
                if not dashboard_path.exists():
                    _refresh_dashboard()
                data = dashboard_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path.startswith("/proofs/"):
                rel = path[len("/proofs/") :]
                target = (proofs_dir / rel).resolve()
                if target.parent == proofs_dir and target.is_file():
                    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                    data = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

            self.send_error(404, "Not found")

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if path not in (
                "/api/skip",
                "/api/update_job",
                "/api/add_job",
                "/api/approve_request",
                "/api/reject_request",
                "/api/cancel_approval",
            ):
                self._send_json(404, {"ok": False, "error": "Not found"})
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                return

            if path == "/api/skip":
                try:
                    job_id = int(body["id"])
                    reason = str(body.get("reason") or "No Flutter opening (removed via dashboard)").strip()
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"Invalid request: {exc}"})
                    return
                update_job(settings.db_path, job_id, status="SKIPPED", error=reason)
                purge_skipped_jobs(settings.db_path)
                _refresh_dashboard()
                self._send_json(200, {"ok": True, "id": job_id, "status": "SKIPPED", "reason": reason})
                return

            if path == "/api/update_job":
                allowed_statuses = {
                    "DISCOVERED",
                    "APPLIED_EMAIL",
                    "APPLIED_FORM",
                    "MANUAL_REVIEW",
                    "NEEDS_CAPTCHA",
                    "SKIPPED",
                }
                try:
                    job_id = int(body["id"])
                    new_status = str(body.get("status") or "").strip().upper()
                    if new_status not in allowed_statuses:
                        raise ValueError(f"Invalid status: {new_status}")
                    note = str(body.get("note") or f"Updated to {new_status} via dashboard").strip()
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"Invalid request: {exc}"})
                    return
                kwargs = {"status": new_status}
                if new_status == "SKIPPED":
                    kwargs["error"] = note
                else:
                    kwargs["qa_notes"] = note
                hr_email = str(body.get("hr_email") or "").strip()
                if hr_email:
                    kwargs["hr_email"] = hr_email
                update_job(settings.db_path, job_id, **kwargs)
                _refresh_dashboard()
                self._send_json(200, {"ok": True, "id": job_id, "status": new_status, "note": note})
                return

            if path in ("/api/approve_request", "/api/reject_request", "/api/cancel_approval"):
                try:
                    req_id = int(body["request_id"])
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"Invalid request_id: {exc}"})
                    return
                note = str(body.get("note") or "").strip()
                expected_hash = str(body.get("content_hash") or "").strip()
                with get_conn(settings.db_path) as conn:
                    req_row = conn.execute(
                        "SELECT id, job_id, status, content_hash FROM approval_requests WHERE id = ?",
                        (req_id,),
                    ).fetchone()
                    if not req_row:
                        self._send_json(404, {"ok": False, "error": f"Approval request #{req_id} not found"})
                        return
                    if req_row["status"] != "PENDING":
                        self._send_json(409, {"ok": False, "error": f"Request #{req_id} is already {req_row['status']}"})
                        return
                    if expected_hash and req_row["content_hash"] and expected_hash != req_row["content_hash"]:
                        self._send_json(409, {"ok": False, "error": "Application version changed; stale approval rejected"})
                        return
                    job_row = conn.execute(
                        "SELECT id, status FROM jobs WHERE id = ?",
                        (int(req_row["job_id"]),),
                    ).fetchone()
                    if not job_row or job_row["status"] not in ("AWAITING_APPROVAL", "QA_APPROVED"):
                        self._send_json(409, {"ok": False, "error": "Parent job is not QA_APPROVED/AWAITING_APPROVAL; cannot bypass QA"})
                        return

                jid = int(req_row["job_id"])
                if path == "/api/approve_request":
                    decide_approval_request(settings.db_path, req_id, approved=True, note=note or "Approved via dashboard")
                    final_req_status = "APPROVED"
                elif path == "/api/reject_request":
                    decide_approval_request(settings.db_path, req_id, approved=False, note=note or "Rejected via dashboard")
                    update_job(settings.db_path, jid, status="REJECTED", qa_notes=note or "Rejected by user in approval queue")
                    final_req_status = "REJECTED"
                else:
                    cancel_approval_request(settings.db_path, req_id, note=note or "Cancelled via dashboard")
                    update_job(settings.db_path, jid, status="CANCELLED", qa_notes=note or "Approval cancelled by user")
                    final_req_status = "CANCELLED"

                _refresh_dashboard()
                self._send_json(200, {"ok": True, "request_id": req_id, "job_id": jid, "status": final_req_status})
                return

            # /api/add_job
            company = str(body.get("company") or "").strip()
            url = str(body.get("url") or "").strip()
            hr_email = str(body.get("hr_email") or "").strip()
            role = str(body.get("role") or "Flutter Developer").strip()
            status = str(body.get("status") or "APPLIED_FORM").strip().upper()
            note = str(body.get("note") or "Added manually via dashboard").strip()
            tier = int(body.get("priority_tier") or 1)
            if not company:
                self._send_json(400, {"ok": False, "error": "Company name is required."})
                return
            if status not in {"DISCOVERED", "APPLIED_EMAIL", "APPLIED_FORM", "MANUAL_REVIEW", "SKIPPED"}:
                status = "APPLIED_FORM"
            if not url:
                slug = "".join(ch for ch in company.lower() if ch.isalnum() or ch == "-").strip("-") or "company"
                url = f"manual://{slug}"
            insert_job_if_new(
                settings.db_path,
                url=url,
                company=company,
                role=role,
                source="manual_dashboard",
                hr_email=hr_email,
                priority_tier=tier,
                role_family="flutter",
            )
            with get_conn(settings.db_path) as conn:
                row = conn.execute("SELECT id FROM jobs WHERE url = ?", (url,)).fetchone()
            if not row:
                self._send_json(500, {"ok": False, "error": "Could not insert/locate job row."})
                return
            job_id = int(row["id"])
            update_job(
                settings.db_path,
                job_id,
                company=company,
                role=role,
                hr_email=hr_email,
                status=status,
                qa_notes=note,
            )
            _refresh_dashboard()
            self._send_json(
                200,
                {
                    "ok": True,
                    "id": job_id,
                    "company": company,
                    "role": role,
                    "hr_email": hr_email,
                    "priority_tier": tier,
                    "status": status,
                    "url": url,
                    "note": note,
                },
            )
            return

        def log_message(self, format: str, *args) -> None:
            print(f"[dashboard] {format % args}")

    return DashboardHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve dashboard.html with live state.db sync.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    settings = get_settings()
    dashboard_path = settings.exports_dir / "dashboard.html"
    export_manual_queues(settings.db_path, settings.exports_dir)
    generate_dashboard(settings.db_path, dashboard_path, settings.proofs_dir)

    server = HTTPServer((args.host, args.port), make_handler(settings))
    print(f"Dashboard live server running at http://{args.host}:{args.port}/")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
