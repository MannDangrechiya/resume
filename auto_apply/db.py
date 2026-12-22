from __future__ import annotations

import csv
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    IST = timezone(timedelta(hours=5, minutes=30), "IST")

VALID_STATUSES = {
    "DISCOVERED",
    "QA_APPROVED",
    "QA_REJECTED",
    "APPLIED_FORM",
    "APPLIED_EMAIL",
    "NEEDS_CAPTCHA",
    "MANUAL_REVIEW",
    "SKIPPED",
    "ERROR",
}

IGNORED_EMAIL_DOMAINS = (
    "company.com",
    "example.com",
    "example.org",
    "domain.com",
    "test.com",
    "sentry.io",
    "wixpress.com",
    "googleapis.com",
    "w3.org",
    "schema.org",
)


TIER_1_RE = re.compile(
    r"\b(ahmedabad|amdavad|gandhinagar|gift\s*city|sg\s*highway|navrangpura|prahlad\s*nagar)\b",
    re.IGNORECASE,
)
TIER_2_GUJARAT_RE = re.compile(r"\b(surat|vadodara|baroda|rajkot|gujarat|remote|wfh|work\s+from\s+home)\b", re.IGNORECASE)
OTHER_INDIA_RE = re.compile(
    r"\b(bengaluru|bangalore|blr|mumbai|navi\s*mumbai|thane|pune|hyderabad|chennai|noida|gurgaon|gurugram|delhi|ncr|indore|jaipur|kolkata|kochi|chandigarh|mohali|coimbatore|nagpur|lucknow)\b",
    re.IGNORECASE,
)


def is_low_value_listing(url: str, hr_email: str = "", source: str = "") -> bool:
    """Return True for search-results listing pages or bare enterprise homepages without an HR email."""
    u = (url or "").strip()
    low = u.lower()
    if "simplyhired." in low and "/search" in low:
        return True
    if hr_email and hr_email.strip():
        return False
    if source == "companies_xlsx" and u.startswith(("http://", "https://")):
        try:
            path = (urlparse(u).path or "").strip("/")
        except ValueError:
            path = ""
        if not path:
            return True
    return False


def infer_priority_tier(
    *,
    company: str = "",
    role: str = "",
    url: str = "",
    source: str = "",
    hr_email: str = "",
    qa_notes: str = "",
    error: str = "",
) -> int:
    """Classify job row into priority tier: 1 (Ahm/Gnr/GIFT), 2 (Remote/Gujarat), 3 (Other India/Enterprise)."""
    low_url = (url or "").lower()
    if "simplyhired." in low_url and "/search" in low_url:
        haystack = company or ""
    else:
        netloc = urlparse(url).netloc if "://" in (url or "") else ""
        haystack = " ".join(x for x in (company, role, hr_email, netloc, qa_notes, error) if x)

    if TIER_1_RE.search(haystack):
        return 1
    if TIER_2_GUJARAT_RE.search(haystack):
        return 2
    if OTHER_INDIA_RE.search(haystack) or source == "companies_xlsx":
        return 3
    return 2


def backfill_priority_tiers(db_path: Path) -> dict[int, int]:
    """Idempotently backfill priority_tier on DISCOVERED and QA_APPROVED rows in state.db."""
    counts: dict[int, int] = {1: 0, 2: 0, 3: 0}
    if not db_path.exists():
        return counts
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, company, role, url, source, hr_email, qa_notes, error, priority_tier
            FROM jobs
            WHERE status IN ('DISCOVERED', 'QA_APPROVED')
            """
        ).fetchall()
        updates: list[tuple[int, int]] = []
        for r in rows:
            tier = infer_priority_tier(
                company=str(r["company"] or ""),
                role=str(r["role"] or ""),
                url=str(r["url"] or ""),
                source=str(r["source"] or ""),
                hr_email=str(r["hr_email"] or ""),
                qa_notes=str(r["qa_notes"] or ""),
                error=str(r["error"] or ""),
            )
            counts[tier] = counts.get(tier, 0) + 1
            if int(r["priority_tier"] or 0) != tier:
                updates.append((tier, int(r["id"])))
        if updates:
            conn.executemany("UPDATE jobs SET priority_tier = ? WHERE id = ?", updates)
    return counts


def is_blocked_email_domain(email: str) -> bool:
    """Return True if the email address belongs to a placeholder/ignored domain (or subdomain)."""
    low = (email or "").strip().lower()
    if "@" not in low:
        return False
    domain = low.rsplit("@", 1)[-1].strip()
    return any(domain == bad or domain.endswith(f".{bad}") for bad in IGNORED_EMAIL_DOMAINS)


def _ist_now() -> str:
    return datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S%z")


def ist_today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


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
                priority_tier INTEGER NOT NULL DEFAULT 2,
                role_family TEXT NOT NULL DEFAULT 'flutter',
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
                manual_review INTEGER NOT NULL DEFAULT 0,
                errors INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # Graceful migrations for existing state.db
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS invalid_emails (
                email TEXT PRIMARY KEY,
                company_domain TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                detected_at TEXT NOT NULL
            )
            """
        )
        job_cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "qa_notes" not in job_cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN qa_notes TEXT NOT NULL DEFAULT ''")
        if "priority_tier" not in job_cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN priority_tier INTEGER NOT NULL DEFAULT 2")
        if "role_family" not in job_cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN role_family TEXT NOT NULL DEFAULT 'flutter'")
        run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "qa_approved" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN qa_approved INTEGER NOT NULL DEFAULT 0")
        if "qa_rejected" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN qa_rejected INTEGER NOT NULL DEFAULT 0")
        if "manual_review" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN manual_review INTEGER NOT NULL DEFAULT 0")
    backfill_priority_tiers(db_path)


def insert_job_if_new(
    db_path: Path,
    *,
    url: str,
    company: str = "",
    role: str = "",
    source: str = "",
    hr_email: str = "",
    priority_tier: int = 2,
    role_family: str = "flutter",
) -> bool:
    now = _ist_now()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO jobs (
                url, company, role, source, hr_email, priority_tier, role_family,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'DISCOVERED', ?, ?)
            """,
            (
                url.strip(),
                company.strip(),
                role.strip(),
                source.strip(),
                hr_email.strip(),
                int(priority_tier),
                role_family.strip() or "flutter",
                now,
                now,
            ),
        )
        return cur.rowcount > 0


def get_jobs_by_status(db_path: Path, status: str, limit: int = 50) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = ?
            ORDER BY priority_tier ASC, COALESCE(match_score, 0) DESC, id ASC
            LIMIT ?
            """,
            (status, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def get_pending_jobs(db_path: Path, limit: int = 50) -> list[dict[str, Any]]:
    """Fetch DISCOVERED jobs ordered strictly by priority_tier ASC, match_score DESC, id ASC.

    Skips simplyhired.co.in/search?... listing URLs and bare enterprise homepages without HR emails
    so they do not consume batch --limit slots.
    """
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'DISCOVERED'
            ORDER BY priority_tier ASC, COALESCE(match_score, 0) DESC, id ASC
            """
        ).fetchall()
    selected: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        if is_low_value_listing(item.get("url", ""), item.get("hr_email", ""), item.get("source", "")):
            continue
        selected.append(item)
        if len(selected) >= limit:
            break
    return selected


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
    values: list[Any] = [_ist_now()]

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
    today_prefix = ist_today()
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
    manual_review: int = 0,
    errors: int,
) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO runs (
                run_date, found, applied_form, applied_email,
                qa_approved, qa_rejected, needs_captcha, manual_review, errors
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (run_date, found, applied_form, applied_email, qa_approved, qa_rejected, needs_captcha, manual_review, errors),
        )


def mark_email_invalid(db_path: Path, email: str, domain: str = "", reason: str = "") -> None:
    clean = (email or "").strip().lower()
    if not clean:
        return
    dom = (domain or (clean.split("@")[-1] if "@" in clean else "")).strip().lower()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO invalid_emails (email, company_domain, reason, detected_at)
            VALUES (?, ?, ?, ?)
            """,
            (clean, dom, reason.strip(), _ist_now()),
        )


def is_email_invalid(db_path: Path, email: str) -> bool:
    clean = (email or "").strip().lower()
    if not clean or not db_path.exists():
        return False
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM invalid_emails WHERE LOWER(email) = ? LIMIT 1",
            (clean,),
        ).fetchone()
        return row is not None


def count_invalid_emails(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM invalid_emails").fetchone()
        return int(row["cnt"]) if row else 0


def is_domain_in_cooldown(
    db_path: Path,
    *,
    hr_email: str = "",
    company: str = "",
    days: int = 30,
) -> bool:
    """Return True if APPLIED_EMAIL or APPLIED_FORM exists for the same domain/company within `days`."""
    if not db_path.exists():
        return False
    cutoff = (datetime.now(IST) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S%z")
    domain = hr_email.strip().lower().split("@")[-1] if "@" in hr_email else ""
    comp = company.strip().lower()
    if not domain and not comp:
        return False
    with get_conn(db_path) as conn:
        if domain:
            row = conn.execute(
                """
                SELECT 1 FROM jobs
                WHERE status IN ('APPLIED_EMAIL', 'APPLIED_FORM')
                  AND updated_at >= ?
                  AND (LOWER(hr_email) LIKE ? OR LOWER(url) LIKE ?)
                LIMIT 1
                """,
                (cutoff, f"%@{domain}", f"%{domain}%"),
            ).fetchone()
            if row is not None:
                return True
        if comp:
            row = conn.execute(
                """
                SELECT 1 FROM jobs
                WHERE status IN ('APPLIED_EMAIL', 'APPLIED_FORM')
                  AND updated_at >= ?
                  AND company != ''
                  AND LOWER(company) = ?
                LIMIT 1
                """,
                (cutoff, comp),
            ).fetchone()
            if row is not None:
                return True
    return False


def export_manual_queues(db_path: Path, exports_dir: Path) -> tuple[Path, Path]:
    """Export manual_queue.csv and manual_review_emails.csv from state.db."""
    exports_dir.mkdir(parents=True, exist_ok=True)
    manual_queue_path = exports_dir / "manual_queue.csv"
    manual_emails_path = exports_dir / "manual_review_emails.csv"

    generic_prefixes = ("info@", "admin@", "sales@", "support@", "hello@")

    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, company, role, url, hr_email, priority_tier, status, pitch, qa_notes, error, updated_at
            FROM jobs
            WHERE status IN ('MANUAL_REVIEW', 'NEEDS_CAPTCHA')
            ORDER BY priority_tier ASC, id DESC
            """
        ).fetchall()

    form_rows: list[list[Any]] = []
    email_rows: list[list[Any]] = []

    for r in rows:
        email = (r["hr_email"] or "").strip()
        low_email = email.lower()
        reason = r["error"] or r["qa_notes"] or r["status"]
        pitch_text = r["pitch"] or ""

        if email and (low_email.startswith(generic_prefixes) or "email" in reason.lower() or "cooldown" in reason.lower()):
            subj = ""
            if pitch_text.startswith("Subject: "):
                subj = pitch_text.splitlines()[0].replace("Subject: ", "", 1).strip()
            confidence = "LOW_GENERIC" if low_email.startswith(generic_prefixes) else "UNVERIFIED"
            email_rows.append(
                [
                    r["id"],
                    r["company"],
                    r["role"],
                    email,
                    r["url"],
                    confidence,
                    reason,
                    subj,
                    r["updated_at"],
                ]
            )
        else:
            form_rows.append(
                [
                    r["id"],
                    r["company"],
                    r["role"],
                    r["url"],
                    r["priority_tier"],
                    reason,
                    pitch_text,
                    r["updated_at"],
                ]
            )

    with manual_queue_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["job_id", "company", "role", "url", "priority_tier", "reason", "pitch", "updated_at"])
        writer.writerows(form_rows)

    with manual_emails_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["job_id", "company", "role", "hr_email", "source_url", "confidence", "reason", "subject", "updated_at"])
        writer.writerows(email_rows)

    return manual_queue_path, manual_emails_path
