from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

VALID_STATUSES = {
    "DISCOVERED",
    "QA_APPROVED",
    "QA_REJECTED",
    "APPLIED_FORM",
    "APPLIED_EMAIL",
    "NEEDS_CAPTCHA",
    "SKIPPED",
    "ERROR",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def get_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT UNIQUE NOT NULL,
                company TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                hr_email TEXT NOT NULL DEFAULT '',
                match_score INTEGER DEFAULT NULL,
                status TEXT NOT NULL DEFAULT 'DISCOVERED',
                pitch TEXT NOT NULL DEFAULT '',
                qa_notes TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_date TEXT NOT NULL,
                found INTEGER NOT NULL DEFAULT 0,
                applied_form INTEGER NOT NULL DEFAULT 0,
                applied_email INTEGER NOT NULL DEFAULT 0,
                qa_approved INTEGER NOT NULL DEFAULT 0,
                qa_rejected INTEGER NOT NULL DEFAULT 0,
                needs_captcha INTEGER NOT NULL DEFAULT 0,
                errors INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # Graceful migrations for existing state.db
        job_cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "qa_notes" not in job_cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN qa_notes TEXT NOT NULL DEFAULT ''")
        run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "qa_approved" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN qa_approved INTEGER NOT NULL DEFAULT 0")
        if "qa_rejected" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN qa_rejected INTEGER NOT NULL DEFAULT 0")


def insert_job_if_new(
    db_path: Path,
    *,
    url: str,
    company: str = "",
    role: str = "",
    source: str = "",
    hr_email: str = "",
) -> bool:
    now = _utc_now()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO jobs (
                url, company, role, source, hr_email, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'DISCOVERED', ?, ?)
            """,
            (url.strip(), company.strip(), role.strip(), source.strip(), hr_email.strip(), now, now),
        )
        return cur.rowcount > 0


def get_jobs_by_status(db_path: Path, status: str, limit: int = 50) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY id ASC LIMIT ?",
            (status, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def update_job(
    db_path: Path,
    job_id: int,
    *,
    status: str | None = None,
    match_score: int | None = None,
    pitch: str | None = None,
    qa_notes: str | None = None,
    hr_email: str | None = None,
    error: str | None = None,
) -> None:
    fields: list[str] = ["updated_at = ?"]
    values: list[Any] = [_utc_now()]

    if status is not None:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid job status: {status}")
        fields.append("status = ?")
        values.append(status)
    if match_score is not None:
        fields.append("match_score = ?")
        values.append(match_score)
    if pitch is not None:
        fields.append("pitch = ?")
        values.append(pitch)
    if qa_notes is not None:
        fields.append("qa_notes = ?")
        values.append(qa_notes)
    if hr_email is not None:
        fields.append("hr_email = ?")
        values.append(hr_email)
    if error is not None:
        fields.append("error = ?")
        values.append(error)

    values.append(job_id)
    with get_conn(db_path) as conn:
        conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?", values)


def count_applied_today(db_path: Path) -> int:
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM jobs
            WHERE status IN ('APPLIED_FORM', 'APPLIED_EMAIL')
              AND updated_at LIKE ?
            """,
            (f"{today_prefix}%",),
        ).fetchone()
        return int(row["cnt"]) if row else 0


def record_run(
    db_path: Path,
    *,
    run_date: str,
    found: int,
    applied_form: int,
    applied_email: int,
    qa_approved: int = 0,
    qa_rejected: int = 0,
    needs_captcha: int,
    errors: int,
) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO runs (
                run_date, found, applied_form, applied_email,
                qa_approved, qa_rejected, needs_captcha, errors
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (run_date, found, applied_form, applied_email, qa_approved, qa_rejected, needs_captcha, errors),
        )
