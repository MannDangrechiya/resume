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
from db import get_conn, insert_job_if_new, update_job


def make_handler(settings):
    exports_dir = settings.exports_dir.resolve()
    proofs_dir = settings.proofs_dir.resolve()
    dashboard_path = (exports_dir / "dashboard.html").resolve()

    class DashboardHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/", "/dashboard.html", "/exports/dashboard.html"):
                if not dashboard_path.exists():
                    generate_dashboard(settings.db_path, dashboard_path, proofs_dir)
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
            if path not in ("/api/skip", "/api/update_job", "/api/add_job"):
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
                generate_dashboard(settings.db_path, dashboard_path, proofs_dir)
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
                generate_dashboard(settings.db_path, dashboard_path, proofs_dir)
                self._send_json(200, {"ok": True, "id": job_id, "status": new_status, "note": note})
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
            generate_dashboard(settings.db_path, dashboard_path, proofs_dir)
            self._send_json(200, {"ok": True, "id": job_id, "company": company, "status": status, "url": url})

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
