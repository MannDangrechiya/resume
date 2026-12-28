from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any

from config import get_settings
from dashboard import generate_dashboard
from db import get_conn


def collect_metrics(db_path: Path) -> dict[str, Any]:
    """Collect production health, discovery rate, ATS coverage, and alert metrics from state.db."""
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")

    with get_conn(db_path) as conn:
        total_jobs = int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status ORDER BY cnt DESC"
        ).fetchall()
        statuses = {str(r["status"]): int(r["cnt"]) for r in status_rows}

        blank_companies = int(
            conn.execute("SELECT COUNT(*) FROM jobs WHERE company IS NULL OR TRIM(company) = ''").fetchone()[0]
        )
        dup_company_role = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM (
                    SELECT LOWER(TRIM(company)) AS comp, LOWER(TRIM(role)) AS r
                    FROM jobs
                    WHERE TRIM(COALESCE(company, '')) != ''
                    GROUP BY comp, r
                    HAVING COUNT(*) > 1
                )
                """
            ).fetchone()[0]
        )

        total_companies = int(conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0])
        ats_populated = int(
            conn.execute(
                "SELECT COUNT(*) FROM companies WHERE ats_provider IS NOT NULL AND TRIM(ats_provider) != ''"
            ).fetchone()[0]
        )
        ats_coverage_pct = round((ats_populated / total_companies) * 100.0, 2) if total_companies else 0.0

        recent_runs = conn.execute(
            """
            SELECT provider, listings_discovered, flutter_verified, duplicates, errors_count, duration_sec
            FROM discovery_runs
            ORDER BY id DESC
            LIMIT 10
            """
        ).fetchall()
        total_listings = sum(int(r["listings_discovered"] or 0) for r in recent_runs)
        total_duration_sec = sum(float(r["duration_sec"] or 0.0) for r in recent_runs)
        discovery_rate_per_min = (
            round((total_listings / total_duration_sec) * 60.0, 2) if total_duration_sec > 0 else 0.0
        )

        email_jobs = int(
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE hr_email IS NOT NULL AND TRIM(hr_email) != ''"
            ).fetchone()[0]
        )
        email_allowed = int(
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE hr_email IS NOT NULL AND TRIM(hr_email) != '' AND email_send_allowed = 1"
            ).fetchone()[0]
        )
        email_validation_rate_pct = round((email_allowed / email_jobs) * 100.0, 2) if email_jobs else 0.0

    error_count = statuses.get("ERROR", 0)
    bounced_count = statuses.get("BOUNCED", 0)
    manual_review_count = statuses.get("MANUAL_REVIEW", 0)

    alerts: list[str] = []
    if error_count > 0:
        alerts.append(f"ALERT: ERROR job count is {error_count} (> 0)")
    if bounced_count > 5:
        alerts.append(f"ALERT: BOUNCED email count is {bounced_count} (> 5)")
    if discovery_rate_per_min < 10.0:
        alerts.append(f"ALERT: Discovery rate is {discovery_rate_per_min}/min (< 10/min)")
    if dup_company_role > 0 or blank_companies > 0:
        alerts.append(f"ALERT: Duplicate/blank company rows detected (dups={dup_company_role}, blank={blank_companies})")

    return {
        "total_jobs": total_jobs,
        "statuses": statuses,
        "blank_companies": blank_companies,
        "duplicate_company_role_groups": dup_company_role,
        "total_companies": total_companies,
        "ats_populated_companies": ats_populated,
        "ats_coverage_pct": ats_coverage_pct,
        "recent_discovery_listings": total_listings,
        "recent_discovery_duration_sec": round(total_duration_sec, 2),
        "discovery_rate_per_min": discovery_rate_per_min,
        "email_validation_rate_pct": email_validation_rate_pct,
        "error_count": error_count,
        "bounced_count": bounced_count,
        "manual_review_count": manual_review_count,
        "alerts": alerts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monitor auto_apply state.db health and alert thresholds.")
    parser.add_argument("--json", action="store_true", help="Print metrics as JSON.")
    parser.add_argument("--refresh-dashboard", action="store_true", help="Regenerate exports/dashboard.html.")
    args = parser.parse_args(argv)

    settings = get_settings()
    metrics = collect_metrics(settings.db_path)

    if args.refresh_dashboard:
        dashboard_path = settings.exports_dir / "dashboard.html"
        generate_dashboard(settings.db_path, dashboard_path, settings.proofs_dir)

    if args.json:
        print(json.dumps(metrics, indent=2))
    else:
        print(
            f"Jobs={metrics['total_jobs']} | ATS={metrics['ats_populated_companies']}/{metrics['total_companies']} "
            f"({metrics['ats_coverage_pct']}%) | DiscoveryRate={metrics['discovery_rate_per_min']}/min | "
            f"Errors={metrics['error_count']} | Bounced={metrics['bounced_count']} | "
            f"Dups={metrics['duplicate_company_role_groups']}"
        )
        for alert in metrics["alerts"]:
            print(alert)

    return 1 if metrics["error_count"] > 0 or metrics["duplicate_company_role_groups"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
