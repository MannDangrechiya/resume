from __future__ import annotations

import csv
import hashlib
import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    IST = timezone(timedelta(hours=5, minutes=30), "IST")

VALID_STATUSES = {
    "DISCOVERED",
    "DRAFT",
    "QA_APPROVED",
    "QA_REJECTED",
    "AWAITING_APPROVAL",
    "APPROVED",
    "SUBMITTED",
    "SUBMISSION_FAILED",
    "CANCELLED",
    "APPLIED_FORM",
    "APPLIED_EMAIL",
    "BOUNCED",
    "REPLIED",
    "INTERVIEW",
    "REJECTED",
    "NEEDS_CAPTCHA",
    "MANUAL_REVIEW",
    "SKIPPED",
    "ERROR",
}

VERIFICATION_STATUSES = {
    "VERIFIED_ACTIVE",
    "VERIFIED_CLOSED",
    "NEEDS_REVIEW",
    "UNVERIFIED",
    "INVALID_LISTING",
    "DUPLICATE",
}

MATCH_CATEGORIES = {
    "HIGH_MATCH",
    "GOOD_MATCH",
    "POSSIBLE_MATCH",
    "NOT_RELEVANT",
    "NEEDS_MANUAL_REVIEW",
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
    job_location: str = "",
    workplace_type: str = "",
    india_remote_eligible: str = "UNKNOWN",
) -> int:
    """Classify job row into priority tier using the single unified location/tier classifier."""
    from job_verifier import classify_location_and_tier

    _city, tier, _ir = classify_location_and_tier(
        job_location=job_location,
        workplace_type=workplace_type,
        india_remote_eligible=india_remote_eligible,
        company=company,
        role=role,
        url=url,
        source=source,
        hr_email=hr_email,
    )
    return tier


def backfill_priority_tiers(db_path: Path) -> dict[int, int]:
    """Idempotently backfill priority_tier on DISCOVERED and QA_APPROVED rows in state.db."""
    counts: dict[int, int] = {1: 0, 2: 0, 3: 0}
    if not db_path.exists():
        return counts
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, company, role, url, source, hr_email, job_location,
                   workplace_type, india_remote_eligible, priority_tier
            FROM jobs
            WHERE status IN ('DISCOVERED', 'QA_APPROVED')
            """
        ).fetchall()
        updates: list[tuple[int, int]] = []
        for r in rows:
            has_structured_loc = bool(
                str(r["job_location"] or "").strip()
                or str(r["workplace_type"] or "").strip()
                or str(r["india_remote_eligible"] or "UNKNOWN").upper() != "UNKNOWN"
            )
            if not has_structured_loc and r["priority_tier"] in (1, 2, 3):
                tier = int(r["priority_tier"])
                counts[tier] = counts.get(tier, 0) + 1
                continue
            tier = infer_priority_tier(
                company=str(r["company"] or ""),
                role=str(r["role"] or ""),
                url=str(r["url"] or ""),
                source=str(r["source"] or ""),
                hr_email=str(r["hr_email"] or ""),
                job_location=str(r["job_location"] or ""),
                workplace_type=str(r["workplace_type"] or ""),
                india_remote_eligible=str(r["india_remote_eligible"] or "UNKNOWN"),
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
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = WAL")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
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
        job_migrations = [
            ("qa_notes", "ALTER TABLE jobs ADD COLUMN qa_notes TEXT NOT NULL DEFAULT ''"),
            ("priority_tier", "ALTER TABLE jobs ADD COLUMN priority_tier INTEGER NOT NULL DEFAULT 2"),
            ("role_family", "ALTER TABLE jobs ADD COLUMN role_family TEXT NOT NULL DEFAULT 'flutter'"),
            ("company_domain", "ALTER TABLE jobs ADD COLUMN company_domain TEXT NOT NULL DEFAULT ''"),
            ("email_confidence", "ALTER TABLE jobs ADD COLUMN email_confidence TEXT NOT NULL DEFAULT ''"),
            ("email_verified_at", "ALTER TABLE jobs ADD COLUMN email_verified_at TEXT NOT NULL DEFAULT ''"),
            ("email_mx_status", "ALTER TABLE jobs ADD COLUMN email_mx_status TEXT NOT NULL DEFAULT ''"),
            ("email_source_url", "ALTER TABLE jobs ADD COLUMN email_source_url TEXT NOT NULL DEFAULT ''"),
            ("email_evidence", "ALTER TABLE jobs ADD COLUMN email_evidence TEXT NOT NULL DEFAULT ''"),
            ("email_verify_error", "ALTER TABLE jobs ADD COLUMN email_verify_error TEXT NOT NULL DEFAULT ''"),
            ("email_send_allowed", "ALTER TABLE jobs ADD COLUMN email_send_allowed INTEGER NOT NULL DEFAULT 0"),
            # Phase 4 + Phase 5 discovery, verification & matching columns
            ("ats_provider", "ALTER TABLE jobs ADD COLUMN ats_provider TEXT NOT NULL DEFAULT ''"),
            ("ats_job_id", "ALTER TABLE jobs ADD COLUMN ats_job_id TEXT NOT NULL DEFAULT ''"),
            ("official_company_url", "ALTER TABLE jobs ADD COLUMN official_company_url TEXT NOT NULL DEFAULT ''"),
            ("career_page_url", "ALTER TABLE jobs ADD COLUMN career_page_url TEXT NOT NULL DEFAULT ''"),
            ("official_listing_url", "ALTER TABLE jobs ADD COLUMN official_listing_url TEXT NOT NULL DEFAULT ''"),
            ("application_url", "ALTER TABLE jobs ADD COLUMN application_url TEXT NOT NULL DEFAULT ''"),
            ("job_location", "ALTER TABLE jobs ADD COLUMN job_location TEXT NOT NULL DEFAULT ''"),
            ("workplace_type", "ALTER TABLE jobs ADD COLUMN workplace_type TEXT NOT NULL DEFAULT ''"),
            ("india_remote_eligible", "ALTER TABLE jobs ADD COLUMN india_remote_eligible TEXT NOT NULL DEFAULT 'UNKNOWN'"),
            ("experience_req", "ALTER TABLE jobs ADD COLUMN experience_req TEXT NOT NULL DEFAULT 'UNKNOWN'"),
            ("jd_text", "ALTER TABLE jobs ADD COLUMN jd_text TEXT NOT NULL DEFAULT ''"),
            ("company_size", "ALTER TABLE jobs ADD COLUMN company_size TEXT NOT NULL DEFAULT 'UNKNOWN'"),
            ("verification_status", "ALTER TABLE jobs ADD COLUMN verification_status TEXT NOT NULL DEFAULT ''"),
            ("verification_reason", "ALTER TABLE jobs ADD COLUMN verification_reason TEXT NOT NULL DEFAULT ''"),
            ("verification_evidence", "ALTER TABLE jobs ADD COLUMN verification_evidence TEXT NOT NULL DEFAULT ''"),
            ("verification_confidence", "ALTER TABLE jobs ADD COLUMN verification_confidence INTEGER NOT NULL DEFAULT 0"),
            ("last_checked_at", "ALTER TABLE jobs ADD COLUMN last_checked_at TEXT NOT NULL DEFAULT ''"),
            ("match_category", "ALTER TABLE jobs ADD COLUMN match_category TEXT NOT NULL DEFAULT ''"),
            ("match_breakdown_json", "ALTER TABLE jobs ADD COLUMN match_breakdown_json TEXT NOT NULL DEFAULT ''"),
            ("match_explanation", "ALTER TABLE jobs ADD COLUMN match_explanation TEXT NOT NULL DEFAULT ''"),
            ("published_at", "ALTER TABLE jobs ADD COLUMN published_at TEXT NOT NULL DEFAULT ''"),
            ("salary_text", "ALTER TABLE jobs ADD COLUMN salary_text TEXT NOT NULL DEFAULT ''"),
            ("employment_type", "ALTER TABLE jobs ADD COLUMN employment_type TEXT NOT NULL DEFAULT ''"),
            ("cover_letter_text", "ALTER TABLE jobs ADD COLUMN cover_letter_text TEXT NOT NULL DEFAULT ''"),
            ("cover_letter_pdf_path", "ALTER TABLE jobs ADD COLUMN cover_letter_pdf_path TEXT NOT NULL DEFAULT ''"),
            ("resume_path", "ALTER TABLE jobs ADD COLUMN resume_path TEXT NOT NULL DEFAULT ''"),
            ("application_answers_json", "ALTER TABLE jobs ADD COLUMN application_answers_json TEXT NOT NULL DEFAULT ''"),
            ("prepared_at", "ALTER TABLE jobs ADD COLUMN prepared_at TEXT NOT NULL DEFAULT ''"),
            ("retry_count", "ALTER TABLE jobs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"),
            ("last_error_at", "ALTER TABLE jobs ADD COLUMN last_error_at TEXT NOT NULL DEFAULT ''"),
            ("discovery_score", "ALTER TABLE jobs ADD COLUMN discovery_score INTEGER DEFAULT NULL"),
            ("tailor_score", "ALTER TABLE jobs ADD COLUMN tailor_score INTEGER DEFAULT NULL"),
            ("applied_at", "ALTER TABLE jobs ADD COLUMN applied_at TEXT DEFAULT NULL"),
        ]
        for col_name, ddl in job_migrations:
            if col_name not in job_cols:
                conn.execute(ddl)

        # Safe unambiguous backfill for separated score scales
        conn.execute(
            """
            UPDATE jobs
            SET discovery_score = match_score
            WHERE discovery_score IS NULL
              AND match_score BETWEEN 11 AND 100
            """
        )
        conn.execute(
            """
            UPDATE jobs
            SET discovery_score = match_score
            WHERE discovery_score IS NULL
              AND match_score BETWEEN 0 AND 10
              AND COALESCE(match_breakdown_json, '') != ''
              AND COALESCE(pitch, '') = ''
              AND COALESCE(prepared_at, '') = ''
              AND status = 'DISCOVERED'
            """
        )
        conn.execute(
            """
            UPDATE jobs
            SET tailor_score = match_score
            WHERE tailor_score IS NULL
              AND match_score BETWEEN 1 AND 10
              AND (
                  COALESCE(prepared_at, '') != ''
                  OR COALESCE(cover_letter_text, '') != ''
                  OR COALESCE(pitch, '') != ''
                  OR status IN ('QA_APPROVED', 'QA_REJECTED', 'AWAITING_APPROVAL', 'APPLIED_EMAIL', 'APPLIED_FORM', 'BOUNCED', 'REPLIED', 'INTERVIEW')
              )
            """
        )

        # Phase 4 company registry table
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS companies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_domain TEXT UNIQUE NOT NULL,
                normalized_name TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL DEFAULT '',
                official_url TEXT NOT NULL DEFAULT '',
                career_url TEXT NOT NULL DEFAULT '',
                ats_provider TEXT NOT NULL DEFAULT '',
                ats_slug TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                city TEXT NOT NULL DEFAULT '',
                company_size TEXT NOT NULL DEFAULT 'UNKNOWN',
                is_mnc INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT '',
                source_evidence TEXT NOT NULL DEFAULT '',
                verified INTEGER NOT NULL DEFAULT 0,
                first_discovered_at TEXT NOT NULL,
                last_checked_at TEXT NOT NULL,
                verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
                verification_reason TEXT NOT NULL DEFAULT '',
                last_success_at TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                retry_count INTEGER NOT NULL DEFAULT 0,
                next_retry_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        comp_cols = {r["name"] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
        comp_migrations = [
            ("verification_status", "ALTER TABLE companies ADD COLUMN verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED'"),
            ("verification_reason", "ALTER TABLE companies ADD COLUMN verification_reason TEXT NOT NULL DEFAULT ''"),
            ("last_success_at", "ALTER TABLE companies ADD COLUMN last_success_at TEXT NOT NULL DEFAULT ''"),
            ("last_error", "ALTER TABLE companies ADD COLUMN last_error TEXT NOT NULL DEFAULT ''"),
            ("retry_count", "ALTER TABLE companies ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"),
            ("next_retry_at", "ALTER TABLE companies ADD COLUMN next_retry_at TEXT NOT NULL DEFAULT ''"),
            ("confidence", "ALTER TABLE companies ADD COLUMN confidence INTEGER NOT NULL DEFAULT 0"),
            ("last_error_category", "ALTER TABLE companies ADD COLUMN last_error_category TEXT NOT NULL DEFAULT ''"),
        ]
        for col_name, ddl in comp_migrations:
            if col_name not in comp_cols:
                conn.execute(ddl)

        # Phase 4/5 cross-source tracking for deduplicated vacancies
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS job_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                source TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL DEFAULT '',
                ats_provider TEXT NOT NULL DEFAULT '',
                ats_job_id TEXT NOT NULL DEFAULT '',
                seen_at TEXT NOT NULL,
                UNIQUE(job_id, source, source_url)
            )
            """
        )

        # Master Implementation: mandatory approval gate queue
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS approval_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                channel TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                preview_text TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING',
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                decided_at TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL DEFAULT '',
                resume_path TEXT NOT NULL DEFAULT '',
                cover_letter TEXT NOT NULL DEFAULT '',
                answers_json TEXT NOT NULL DEFAULT ''
            )
            """
        )
        app_cols = {r["name"] for r in conn.execute("PRAGMA table_info(approval_requests)").fetchall()}
        for col_name, ddl in (
            ("content_hash", "ALTER TABLE approval_requests ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''"),
            ("resume_path", "ALTER TABLE approval_requests ADD COLUMN resume_path TEXT NOT NULL DEFAULT ''"),
            ("cover_letter", "ALTER TABLE approval_requests ADD COLUMN cover_letter TEXT NOT NULL DEFAULT ''"),
            ("answers_json", "ALTER TABLE approval_requests ADD COLUMN answers_json TEXT NOT NULL DEFAULT ''"),
        ):
            if col_name not in app_cols:
                conn.execute(ddl)

        # Discovery Health & per-source telemetry
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS discovery_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                companies_scanned INTEGER NOT NULL DEFAULT 0,
                listings_discovered INTEGER NOT NULL DEFAULT 0,
                details_fetched INTEGER NOT NULL DEFAULT 0,
                active_verified INTEGER NOT NULL DEFAULT 0,
                flutter_verified INTEGER NOT NULL DEFAULT 0,
                fresher_count INTEGER NOT NULL DEFAULT 0,
                india_remote_count INTEGER NOT NULL DEFAULT 0,
                duplicates INTEGER NOT NULL DEFAULT 0,
                filtered_irrelevant INTEGER NOT NULL DEFAULT 0,
                errors_count INTEGER NOT NULL DEFAULT 0,
                error_sample TEXT NOT NULL DEFAULT '',
                duration_sec REAL NOT NULL DEFAULT 0.0,
                recorded_at TEXT NOT NULL,
                run_id TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL DEFAULT 'SUCCESS',
                error_category TEXT NOT NULL DEFAULT '',
                retryable INTEGER NOT NULL DEFAULT 0,
                raw_fetched INTEGER NOT NULL DEFAULT 0,
                parsed_count INTEGER NOT NULL DEFAULT 0,
                prefiltered_count INTEGER NOT NULL DEFAULT 0,
                blocklist_matches INTEGER NOT NULL DEFAULT 0,
                filtered_reasons_json TEXT NOT NULL DEFAULT '{}',
                inserted_count INTEGER NOT NULL DEFAULT 0,
                new_companies_count INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        dr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(discovery_runs)").fetchall()}
        for col_name, ddl in (
            ("run_id", "ALTER TABLE discovery_runs ADD COLUMN run_id TEXT NOT NULL DEFAULT ''"),
            ("source", "ALTER TABLE discovery_runs ADD COLUMN source TEXT NOT NULL DEFAULT ''"),
            ("outcome", "ALTER TABLE discovery_runs ADD COLUMN outcome TEXT NOT NULL DEFAULT 'SUCCESS'"),
            ("error_category", "ALTER TABLE discovery_runs ADD COLUMN error_category TEXT NOT NULL DEFAULT ''"),
            ("retryable", "ALTER TABLE discovery_runs ADD COLUMN retryable INTEGER NOT NULL DEFAULT 0"),
            ("raw_fetched", "ALTER TABLE discovery_runs ADD COLUMN raw_fetched INTEGER NOT NULL DEFAULT 0"),
            ("parsed_count", "ALTER TABLE discovery_runs ADD COLUMN parsed_count INTEGER NOT NULL DEFAULT 0"),
            ("prefiltered_count", "ALTER TABLE discovery_runs ADD COLUMN prefiltered_count INTEGER NOT NULL DEFAULT 0"),
            ("blocklist_matches", "ALTER TABLE discovery_runs ADD COLUMN blocklist_matches INTEGER NOT NULL DEFAULT 0"),
            ("filtered_reasons_json", "ALTER TABLE discovery_runs ADD COLUMN filtered_reasons_json TEXT NOT NULL DEFAULT '{}'"),
            ("inserted_count", "ALTER TABLE discovery_runs ADD COLUMN inserted_count INTEGER NOT NULL DEFAULT 0"),
            ("new_companies_count", "ALTER TABLE discovery_runs ADD COLUMN new_companies_count INTEGER NOT NULL DEFAULT 0"),
            ("started_at", "ALTER TABLE discovery_runs ADD COLUMN started_at TEXT NOT NULL DEFAULT ''"),
            ("finished_at", "ALTER TABLE discovery_runs ADD COLUMN finished_at TEXT NOT NULL DEFAULT ''"),
        ):
            if col_name not in dr_cols:
                conn.execute(ddl)

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS discovery_query_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL DEFAULT '',
                query_id TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '',
                role_term TEXT NOT NULL DEFAULT '',
                location_term TEXT NOT NULL DEFAULT '',
                endpoint_url TEXT NOT NULL DEFAULT '',
                pages_requested INTEGER NOT NULL DEFAULT 0,
                pages_fetched INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT NOT NULL DEFAULT '',
                duration_sec REAL NOT NULL DEFAULT 0.0,
                outcome TEXT NOT NULL DEFAULT 'EMPTY',
                error_category TEXT NOT NULL DEFAULT '',
                retryable INTEGER NOT NULL DEFAULT 0,
                raw_listings INTEGER NOT NULL DEFAULT 0,
                parsed_listings INTEGER NOT NULL DEFAULT 0,
                prefiltered_listings INTEGER NOT NULL DEFAULT 0,
                duplicate_listings INTEGER NOT NULL DEFAULT 0,
                blocklist_matches INTEGER NOT NULL DEFAULT 0,
                filtered_reasons_json TEXT NOT NULL DEFAULT '{}',
                inserted_jobs INTEGER NOT NULL DEFAULT 0,
                new_companies INTEGER NOT NULL DEFAULT 0,
                recorded_at TEXT NOT NULL,
                stop_reason TEXT NOT NULL DEFAULT ''
            )
            """
        )
        dqr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(discovery_query_runs)").fetchall()}
        if "stop_reason" not in dqr_cols:
            conn.execute("ALTER TABLE discovery_query_runs ADD COLUMN stop_reason TEXT NOT NULL DEFAULT ''")

        # Master Implementation: idempotent Gmail event tracking
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gmail_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id TEXT UNIQUE NOT NULL,
                thread_id TEXT NOT NULL DEFAULT '',
                job_id INTEGER DEFAULT NULL,
                event_type TEXT NOT NULL,
                sender TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                matched_by TEXT NOT NULL DEFAULT '',
                received_at TEXT NOT NULL DEFAULT '',
                synced_at TEXT NOT NULL
            )
            """
        )

        # Phase 3A: Append-only application provenance events
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS application_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT '',
                target TEXT NOT NULL DEFAULT '',
                approval_request_id INTEGER DEFAULT NULL,
                content_hash TEXT NOT NULL DEFAULT '',
                applied_at TEXT DEFAULT NULL,
                evidence TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )

        # Phase 3A: Safe follow-up drafts (never auto-sent)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS follow_ups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                provenance_event_id INTEGER NOT NULL,
                channel TEXT NOT NULL DEFAULT 'EMAIL',
                target TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                due_at TEXT NOT NULL,
                timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata (IST, +05:30)',
                status TEXT NOT NULL DEFAULT 'DRAFT',
                content_hash TEXT NOT NULL DEFAULT '',
                approval_request_id INTEGER DEFAULT NULL,
                cancel_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(job_id, provenance_event_id)
            )
            """
        )

        # Blocklist of permanently skipped URLs so discovery never re-adds them
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS skipped_blocklist (
                url TEXT PRIMARY KEY,
                company TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                skipped_at TEXT NOT NULL
            )
            """
        )

        # Phase 5A: Staged official career-source & ATS board candidates (never auto-activated)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS staged_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT NULL,
                company_domain TEXT NOT NULL DEFAULT '',
                company_name TEXT NOT NULL DEFAULT '',
                source_kind TEXT NOT NULL,
                candidate_url TEXT NOT NULL,
                ats_provider TEXT NOT NULL DEFAULT '',
                ats_slug TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'CANDIDATE',
                evidence_source_url TEXT NOT NULL DEFAULT '',
                evidence_detail TEXT NOT NULL DEFAULT '',
                error_category TEXT NOT NULL DEFAULT '',
                validated_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(company_domain, source_kind, candidate_url)
            )
            """
        )

        run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "qa_approved" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN qa_approved INTEGER NOT NULL DEFAULT 0")
        if "qa_rejected" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN qa_rejected INTEGER NOT NULL DEFAULT 0")
        if "manual_review" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN manual_review INTEGER NOT NULL DEFAULT 0")

        existing_indexes = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        index_ddls = [
            ("idx_jobs_status", "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)"),
            ("idx_jobs_tier_status", "CREATE INDEX IF NOT EXISTS idx_jobs_tier_status ON jobs(priority_tier, status)"),
            ("idx_jobs_hr_email_lower", "CREATE INDEX IF NOT EXISTS idx_jobs_hr_email_lower ON jobs(LOWER(hr_email))"),
            (
                "idx_jobs_company_domain_lower",
                "CREATE INDEX IF NOT EXISTS idx_jobs_company_domain_lower ON jobs(LOWER(company_domain))",
            ),
            ("idx_jobs_verification_status", "CREATE INDEX IF NOT EXISTS idx_jobs_verification_status ON jobs(verification_status)"),
            ("idx_jobs_match_category", "CREATE INDEX IF NOT EXISTS idx_jobs_match_category ON jobs(match_category)"),
            ("idx_jobs_ats_provider_id", "CREATE INDEX IF NOT EXISTS idx_jobs_ats_provider_id ON jobs(ats_provider, ats_job_id)"),
            ("idx_job_sources_job_id", "CREATE INDEX IF NOT EXISTS idx_job_sources_job_id ON job_sources(job_id)"),
            ("idx_companies_norm_name", "CREATE INDEX IF NOT EXISTS idx_companies_norm_name ON companies(normalized_name)"),
            ("idx_approval_job_status", "CREATE INDEX IF NOT EXISTS idx_approval_job_status ON approval_requests(job_id, status)"),
            ("idx_gmail_events_job_id", "CREATE INDEX IF NOT EXISTS idx_gmail_events_job_id ON gmail_events(job_id)"),
            ("idx_discovery_runs_provider", "CREATE INDEX IF NOT EXISTS idx_discovery_runs_provider ON discovery_runs(provider, recorded_at)"),
            ("idx_discovery_query_runs_run", "CREATE INDEX IF NOT EXISTS idx_discovery_query_runs_run ON discovery_query_runs(run_id, provider)"),
            ("idx_application_events_job", "CREATE INDEX IF NOT EXISTS idx_application_events_job ON application_events(job_id, event_type)"),
            ("idx_follow_ups_job_status", "CREATE INDEX IF NOT EXISTS idx_follow_ups_job_status ON follow_ups(job_id, status)"),
            ("idx_staged_sources_state", "CREATE INDEX IF NOT EXISTS idx_staged_sources_state ON staged_sources(state, company_domain)"),
        ]
        for idx_name, ddl in index_ddls:
            if idx_name not in existing_indexes:
                conn.execute(ddl)
    backfill_priority_tiers(db_path)
    reconcile_approval_requests(db_path)


def _is_confirmed_bounce_evidence(job_error: str, inv_reason: str) -> bool:
    """Return True only when text contains actual delivery-failure / DSN evidence."""
    blob = f"{job_error or ''} {inv_reason or ''}".lower()
    markers = ("bounce:", "bounce detected", "delivery status notification", "gmail dsn", "550", "554", "nxdomain", "servfail")
    return any(m in blob for m in markers)


def backfill_confirmed_bounces(db_path: Path) -> list[dict[str, Any]]:
    """Idempotently transition APPLIED_EMAIL rows to BOUNCED when confirmed DSN/bounce evidence exists."""
    if not db_path.exists():
        return []
    updated: list[dict[str, Any]] = []
    now = _ist_now()
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT j.id, j.company, j.hr_email, j.error, i.reason AS inv_reason, i.detected_at
            FROM jobs j
            JOIN invalid_emails i ON LOWER(TRIM(j.hr_email)) = LOWER(TRIM(i.email))
            WHERE j.status = 'APPLIED_EMAIL'
            ORDER BY j.id ASC
            """
        ).fetchall()
        for r in rows:
            job_err = str(r["error"] or "")
            inv_reason = str(r["inv_reason"] or "")
            if not _is_confirmed_bounce_evidence(job_err, inv_reason):
                continue
            final_err = job_err if job_err.startswith("BOUNCE:") else f"BOUNCE: {inv_reason}"
            conn.execute(
                """
                UPDATE jobs
                SET status = 'BOUNCED',
                    error = ?,
                    email_confidence = 'BOUNCED',
                    email_send_allowed = 0,
                    email_verify_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (final_err, inv_reason, now, int(r["id"])),
            )
            updated.append(
                {
                    "id": int(r["id"]),
                    "company": str(r["company"] or ""),
                    "hr_email": str(r["hr_email"] or ""),
                    "reason": inv_reason,
                    "detected_at": str(r["detected_at"] or ""),
                }
            )
    return updated


_GENERIC_URL_SUBDOMAINS = frozenset({
    "www", "jobs", "job", "careers", "career", "apply", "hire", "hiring",
    "boards", "job-boards", "app", "api", "portal", "talent", "work",
    "join", "hr", "wd1", "wd2", "wd3", "wd4", "wd5",
})

_PATH_ATS_HOSTS = frozenset({
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "jobs.lever.co",
    "jobs.ashbyhq.com",
    "jobs.smartrecruiters.com",
    "careers.smartrecruiters.com",
    "apply.workable.com",
})

_SUBDOMAIN_ATS_SUFFIXES = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "workable.com",
    "breezy.hr",
    "recruitee.com",
    "keka.com",
    "darwinbox.in",
    "darwinbox.com",
    "myworkdayjobs.com",
    "bamboohr.com",
    "applytojob.com",
    "pinpointhq.com",
    "teamtailor.com",
    "rippling-ats.com",
    "personio.de",
    "personio.com",
    "zohorecruit.com",
    "zohorecruit.in",
    "freshteam.com",
    "greythr.com",
)

_GENERIC_JOB_BOARDS = (
    "simplyhired.com",
    "simplyhired.co.in",
    "indeed.com",
    "naukri.com",
    "linkedin.com",
    "glassdoor.com",
    "glassdoor.co.in",
    "monster.com",
    "foundit.in",
    "shine.com",
    "timesjobs.com",
    "internshala.com",
    "wellfound.com",
    "angel.co",
    "cutshort.io",
    "instahyre.com",
    "hirist.tech",
    "hirist.com",
    "hirect.in",
    "apna.co",
    "workindia.in",
    "ziprecruiter.com",
    "dice.com",
    "upwork.com",
    "freelancer.com",
    "fiverr.com",
    "remotive.com",
    "weworkremotely.com",
    "remoteok.com",
    "turing.com",
    "toptal.com",
    "arc.dev",
    "freshersworld.com",
    "ambitionbox.com",
    "google.com",
    "bing.com",
    "duckduckgo.com",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "youtube.com",
    "github.com",
    "gitlab.com",
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "lnkd.in",
    "localhost",
)

_MULTIPART_TLDS = frozenset({
    "co.in", "co.uk", "com.au", "com.br", "org.in", "net.in",
    "co.za", "co.jp", "ac.in", "gov.in", "edu.in", "com.sg",
    "com.hk", "co.nz",
})


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower()).strip()


def _extract_host_domain(url: str) -> str:
    raw = (url or "").strip().lower()
    if not raw or any(ch.isspace() for ch in raw):
        return ""
    if "://" not in raw:
        if "." not in raw or raw.startswith(("mailto:", "javascript:", "tel:", "data:")):
            return ""
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https"):
        return ""
    return (parsed.netloc or "").split(":")[0].lower().removeprefix("www.").strip(".")


def extract_company_from_url(url: str) -> str:
    """Extract a clean company name from a URL's subdomain/root domain or ATS path.

    Returns "" if the URL is invalid or points to a generic job board without company info.
    """
    raw = (url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return ""
    if "://" not in raw:
        if "." not in raw or raw.startswith(("mailto:", "javascript:", "tel:", "data:")):
            return ""
        raw_for_parse = f"https://{raw}"
    else:
        raw_for_parse = raw

    try:
        parsed = urlparse(raw_for_parse)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https"):
        return ""

    host = (parsed.netloc or "").split(":")[0].lower().removeprefix("www.").strip(".")
    if not host or "." not in host:
        return ""

    # 1. Path-based ATS boards (e.g., boards.greenhouse.io/acme/jobs/123)
    if host in _PATH_ATS_HOSTS:
        segments = [s for s in (parsed.path or "").split("/") if s]
        if segments:
            seg = re.sub(r"[^a-z0-9]+", " ", segments[0].lower()).strip()
            if len(seg) >= 2 and not seg.isdigit() and seg not in _GENERIC_URL_SUBDOMAINS and seg not in ("embed", "v1", "search"):
                return seg
        return ""

    # 2. Subdomain-based ATS hosts (e.g., acme.greenhouse.io)
    for ats in _SUBDOMAIN_ATS_SUFFIXES:
        if host == ats:
            return ""
        if host.endswith(f".{ats}"):
            sub = host[: -(len(ats) + 1)]
            parts = [p for p in sub.split(".") if p and p not in _GENERIC_URL_SUBDOMAINS]
            if parts:
                clean = re.sub(r"[^a-z0-9]+", " ", parts[0].lower()).strip()
                if len(clean) >= 2 and not clean.isdigit():
                    return clean
            return ""

    # 3. Generic job boards / aggregators without company info
    for gb in _GENERIC_JOB_BOARDS:
        if host == gb or host.endswith(f".{gb}"):
            return ""

    # 4. Standard company domain (e.g., https://www.company.com/careers -> 'company')
    labels = [lbl for lbl in host.split(".") if lbl]
    while len(labels) > 2 and labels[0] in _GENERIC_URL_SUBDOMAINS:
        labels.pop(0)

    if len(labels) >= 3 and f"{labels[-2]}.{labels[-1]}" in _MULTIPART_TLDS:
        root_label = labels[-3]
    elif len(labels) >= 2:
        root_label = labels[-2]
    else:
        return ""

    clean = re.sub(r"[^a-z0-9]+", " ", root_label.lower()).strip()
    if len(clean) < 2 or clean.isdigit() or clean in _GENERIC_URL_SUBDOMAINS:
        return ""
    return clean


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
    clean_url = (url or "").strip()
    clean_company = (company or "").strip()
    if not clean_company:
        clean_company = extract_company_from_url(clean_url)
    if not clean_company:
        logger.warning("Rejecting job with empty company (url=%s, role=%s)", clean_url, role)
        return False

    norm_company = _normalize_text(clean_company)
    norm_role = _normalize_text(role)
    domain = _extract_host_domain(clean_url)

    with get_conn(db_path) as conn:
        blocked = conn.execute(
            "SELECT 1 FROM skipped_blocklist WHERE url = ?",
            (clean_url,),
        ).fetchone()
        if blocked:
            return False

        existing_rows = conn.execute(
            "SELECT id, company, role, url, company_domain FROM jobs WHERE COALESCE(TRIM(company), '') != ''"
        ).fetchall()
        for r in existing_rows:
            r_company = _normalize_text(str(r["company"] or ""))
            r_role = _normalize_text(str(r["role"] or ""))
            r_domain = _normalize_text(str(r["company_domain"] or "")) or _extract_host_domain(str(r["url"] or ""))
            if r_company == norm_company and r_role == norm_role and r_domain == domain:
                logger.info(
                    "Skipping duplicate job (%s, %s, %s) matching job id=%s",
                    norm_company,
                    norm_role,
                    domain,
                    r["id"],
                )
                return False

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO jobs (
                url, company, role, source, hr_email, priority_tier, role_family,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'DISCOVERED', ?, ?)
            """,
            (
                clean_url,
                clean_company,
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


def cleanup_blank_companies(db_path: Path, dry_run: bool = False) -> dict[str, int]:
    """Backfill or remove jobs with blank/NULL company names.

    For each row with company = '' or company IS NULL:
    - Try extract_company_from_url(url).
    - If extracted and not a duplicate (normalized_company, normalized_role, company_domain), update company.
    - Otherwise delete the duplicate or unrecoverable row.
    """
    now = _ist_now()
    counts = {
        "scanned": 0,
        "updated": 0,
        "duplicates_removed": 0,
        "unrecoverable_removed": 0,
    }
    with get_conn(db_path) as conn:
        existing_rows = conn.execute(
            "SELECT company, role, url, company_domain FROM jobs WHERE COALESCE(TRIM(company), '') != ''"
        ).fetchall()
        existing_keys: set[tuple[str, str, str]] = set()
        for r in existing_rows:
            k = (
                _normalize_text(str(r["company"] or "")),
                _normalize_text(str(r["role"] or "")),
                _normalize_text(str(r["company_domain"] or "")) or _extract_host_domain(str(r["url"] or "")),
            )
            existing_keys.add(k)

        blank_rows = conn.execute(
            "SELECT id, url, role, company_domain FROM jobs WHERE company IS NULL OR TRIM(company) = '' ORDER BY id ASC"
        ).fetchall()

        for r in blank_rows:
            counts["scanned"] += 1
            job_id = int(r["id"])
            job_url = str(r["url"] or "")
            extracted = extract_company_from_url(job_url)
            if not extracted:
                counts["unrecoverable_removed"] += 1
                if not dry_run:
                    conn.execute("DELETE FROM job_sources WHERE job_id = ?", (job_id,))
                    conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
                continue

            domain = _normalize_text(str(r["company_domain"] or "")) or _extract_host_domain(job_url)
            key = (_normalize_text(extracted), _normalize_text(str(r["role"] or "")), domain)
            if key in existing_keys:
                counts["duplicates_removed"] += 1
                if not dry_run:
                    conn.execute("DELETE FROM job_sources WHERE job_id = ?", (job_id,))
                    conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
                continue

            existing_keys.add(key)
            counts["updated"] += 1
            if not dry_run:
                conn.execute(
                    "UPDATE jobs SET company = ?, updated_at = ? WHERE id = ?",
                    (extracted, now, job_id),
                )

    logger.info("cleanup_blank_companies(dry_run=%s): %s", dry_run, counts)
    return counts


def purge_skipped_jobs(db_path: Path) -> int:
    """Archive all SKIPPED jobs into skipped_blocklist and delete them from jobs."""
    now = _ist_now()
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT id, url, company, role, error, qa_notes FROM jobs WHERE status = 'SKIPPED'"
        ).fetchall()
        if not rows:
            return 0
        for r in rows:
            reason = (r["error"] or r["qa_notes"] or "Skipped").strip()
            conn.execute(
                """
                INSERT OR IGNORE INTO skipped_blocklist (url, company, role, reason, skipped_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                ((r["url"] or "").strip(), r["company"] or "", r["role"] or "", reason, now),
            )
        conn.execute("DELETE FROM job_sources WHERE job_id IN (SELECT id FROM jobs WHERE status = 'SKIPPED')")
        cur = conn.execute("DELETE FROM jobs WHERE status = 'SKIPPED'")
        return int(cur.rowcount or 0)


def get_jobs_by_status(db_path: Path, status: str, limit: int = 50) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = ?
            ORDER BY priority_tier ASC, COALESCE(discovery_score, CASE WHEN tailor_score IS NULL THEN match_score ELSE NULL END, 0) DESC, id ASC
            LIMIT ?
            """,
            (status, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def get_pending_jobs(db_path: Path, limit: int = 50) -> list[dict[str, Any]]:
    """Fetch DISCOVERED jobs ordered strictly by priority_tier ASC, discovery_score DESC, id ASC.

    Skips simplyhired.co.in/search?... listing URLs and bare enterprise homepages without HR emails
    so they do not consume batch --limit slots.
    """
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'DISCOVERED'
               OR (status = 'ERROR' AND COALESCE(retry_count, 0) < 3)
            ORDER BY (status = 'DISCOVERED') DESC, priority_tier ASC, COALESCE(discovery_score, CASE WHEN tailor_score IS NULL THEN match_score ELSE NULL END, 0) DESC, id ASC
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
    discovery_score: int | None = None,
    tailor_score: int | None = None,
    pitch: str | None = None,
    qa_notes: str | None = None,
    hr_email: str | None = None,
    error: str | None = None,
    company_domain: str | None = None,
    email_confidence: str | None = None,
    email_verified_at: str | None = None,
    email_mx_status: str | None = None,
    email_source_url: str | None = None,
    email_evidence: str | None = None,
    email_verify_error: str | None = None,
    email_send_allowed: bool | int | None = None,
    cover_letter_text: str | None = None,
    cover_letter_pdf_path: str | None = None,
    resume_path: str | None = None,
    application_answers_json: str | None = None,
    prepared_at: str | None = None,
    retry_count: int | None = None,
    last_error_at: str | None = None,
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
    if discovery_score is not None:
        fields.append("discovery_score = ?")
        values.append(int(discovery_score))
    if tailor_score is not None:
        fields.append("tailor_score = ?")
        values.append(int(tailor_score))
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
    if company_domain is not None:
        fields.append("company_domain = ?")
        values.append(company_domain)
    if email_confidence is not None:
        fields.append("email_confidence = ?")
        values.append(email_confidence)
    if email_verified_at is not None:
        fields.append("email_verified_at = ?")
        values.append(email_verified_at)
    if email_mx_status is not None:
        fields.append("email_mx_status = ?")
        values.append(email_mx_status)
    if email_source_url is not None:
        fields.append("email_source_url = ?")
        values.append(email_source_url)
    if email_evidence is not None:
        fields.append("email_evidence = ?")
        values.append(email_evidence)
    if email_verify_error is not None:
        fields.append("email_verify_error = ?")
        values.append(email_verify_error)
    if email_send_allowed is not None:
        fields.append("email_send_allowed = ?")
        values.append(1 if email_send_allowed else 0)
    if cover_letter_text is not None:
        fields.append("cover_letter_text = ?")
        values.append(cover_letter_text)
    if cover_letter_pdf_path is not None:
        fields.append("cover_letter_pdf_path = ?")
        values.append(cover_letter_pdf_path)
    if resume_path is not None:
        fields.append("resume_path = ?")
        values.append(resume_path)
    if application_answers_json is not None:
        fields.append("application_answers_json = ?")
        values.append(application_answers_json)
    if prepared_at is not None:
        fields.append("prepared_at = ?")
        values.append(prepared_at)
    if retry_count is not None:
        fields.append("retry_count = ?")
        values.append(int(retry_count))
    if last_error_at is not None:
        fields.append("last_error_at = ?")
        values.append(last_error_at)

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


def upsert_company(
    db_path: Path,
    *,
    company_domain: str,
    normalized_name: str = "",
    name: str = "",
    official_url: str = "",
    career_url: str = "",
    ats_provider: str = "",
    ats_slug: str = "",
    location: str = "",
    city: str = "",
    company_size: str = "UNKNOWN",
    is_mnc: bool = False,
    source: str = "",
    source_evidence: str = "",
    verified: bool = False,
    verification_status: str = "",
    verification_reason: str = "",
    last_success_at: str = "",
    last_error: str = "",
    retry_count: int | None = None,
    next_retry_at: str = "",
    confidence: int | None = None,
    last_error_category: str = "",
) -> int | None:
    import unicodedata
    dom = unicodedata.normalize("NFKC", company_domain or "").strip().lower().removeprefix("www.")
    dom = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2212]", "-", dom)
    if not dom:
        return None
    now = _ist_now()
    eff_vstatus = verification_status or ("VERIFIED" if verified else "UNVERIFIED")
    with get_conn(db_path) as conn:
        existing = conn.execute("SELECT id FROM companies WHERE LOWER(company_domain) = ?", (dom,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE companies
                SET normalized_name = CASE WHEN ? != '' THEN ? ELSE normalized_name END,
                    name = CASE WHEN ? != '' THEN ? ELSE name END,
                    official_url = CASE WHEN ? != '' THEN ? ELSE official_url END,
                    career_url = CASE WHEN ? != '' THEN ? ELSE career_url END,
                    ats_provider = CASE WHEN ? != '' THEN ? ELSE ats_provider END,
                    ats_slug = CASE WHEN ? != '' THEN ? ELSE ats_slug END,
                    location = CASE WHEN ? != '' THEN ? ELSE location END,
                    city = CASE WHEN ? != '' THEN ? ELSE city END,
                    company_size = CASE WHEN ? != 'UNKNOWN' THEN ? ELSE company_size END,
                    is_mnc = CASE WHEN ? = 1 THEN 1 ELSE is_mnc END,
                    source_evidence = CASE WHEN ? != '' THEN ? ELSE source_evidence END,
                    verified = CASE WHEN ? = 1 THEN 1 ELSE verified END,
                    verification_status = CASE WHEN ? != '' THEN ? ELSE verification_status END,
                    verification_reason = CASE WHEN ? != '' THEN ? ELSE verification_reason END,
                    last_success_at = CASE WHEN ? != '' THEN ? ELSE last_success_at END,
                    last_error = ?,
                    last_error_category = ?,
                    retry_count = COALESCE(?, retry_count),
                    next_retry_at = ?,
                    confidence = COALESCE(?, confidence),
                    last_checked_at = ?
                WHERE id = ?
                """,
                (
                    normalized_name, normalized_name,
                    name, name,
                    official_url, official_url,
                    career_url, career_url,
                    ats_provider, ats_provider,
                    ats_slug, ats_slug,
                    location, location,
                    city, city,
                    company_size, company_size,
                    1 if is_mnc else 0,
                    source_evidence, source_evidence,
                    1 if verified else 0,
                    verification_status, verification_status,
                    verification_reason, verification_reason,
                    last_success_at, last_success_at,
                    last_error,
                    last_error_category,
                    retry_count,
                    next_retry_at,
                    confidence,
                    now,
                    int(existing["id"]),
                ),
            )
            return int(existing["id"])
        cur = conn.execute(
            """
            INSERT INTO companies (
                company_domain, normalized_name, name, official_url, career_url,
                ats_provider, ats_slug, location, city, company_size, is_mnc,
                source, source_evidence, verified, verification_status, verification_reason,
                last_success_at, last_error, last_error_category, retry_count, next_retry_at, confidence,
                first_discovered_at, last_checked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                dom, normalized_name, name, official_url, career_url,
                ats_provider, ats_slug, location, city, company_size or "UNKNOWN",
                1 if is_mnc else 0, source, source_evidence, 1 if verified else 0,
                eff_vstatus, verification_reason, last_success_at, last_error, last_error_category,
                int(retry_count or 0), next_retry_at, int(confidence or 0), now, now,
            ),
        )
        return int(cur.lastrowid)


def get_companies_for_enrichment(
    db_path: Path,
    *,
    limit: int = 25,
    offset: int = 0,
    include_verified: bool = False,
    min_recheck_hours: int = 0,
    force: bool = False,
) -> list[dict[str, Any]]:
    now_dt = datetime.now(IST)
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%S%z")
    recheck_cutoff = (
        (now_dt - timedelta(hours=max(1, int(min_recheck_hours)))).strftime("%Y-%m-%dT%H:%M:%S%z")
        if min_recheck_hours > 0 and not force
        else ""
    )
    order_clause = """
        ORDER BY
            CASE
                WHEN LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, '')) LIKE '%ahmedabad%'
                  OR LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, '')) LIKE '%gandhinagar%'
                  OR LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, '')) LIKE '%gift%'
                  OR LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, '')) LIKE '%gujarat%'
                THEN 0 ELSE 1
            END ASC,
            retry_count ASC,
            last_checked_at ASC,
            id ASC
    """
    with get_conn(db_path) as conn:
        if include_verified:
            if recheck_cutoff:
                rows = conn.execute(
                    f"SELECT * FROM companies WHERE (last_checked_at = '' OR last_checked_at <= ?) {order_clause} LIMIT ? OFFSET ?",
                    (recheck_cutoff, int(limit), int(offset)),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT * FROM companies {order_clause} LIMIT ? OFFSET ?",
                    (int(limit), int(offset)),
                ).fetchall()
        else:
            where_parts = ["verified = 0"]
            params: list[Any] = []
            if not force:
                where_parts.append("(next_retry_at = '' OR next_retry_at <= ?)")
                params.append(now)
                if recheck_cutoff:
                    where_parts.append("(last_checked_at = '' OR last_checked_at <= ?)")
                    params.append(recheck_cutoff)
            params.extend([int(limit), int(offset)])
            rows = conn.execute(
                f"SELECT * FROM companies WHERE {' AND '.join(where_parts)} {order_clause} LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]


def get_discovery_coverage_stats(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        return {}
    with get_conn(db_path) as conn:
        total_companies = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
        verified_companies = conn.execute("SELECT COUNT(*) FROM companies WHERE verified = 1").fetchone()[0]
        reachable_official = conn.execute(
            "SELECT COUNT(*) FROM companies WHERE last_success_at != ''"
        ).fetchone()[0]
        configured_career_urls = conn.execute(
            """
            SELECT COUNT(*) FROM companies
            WHERE TRIM(COALESCE(career_url, '')) != ''
              AND TRIM(REPLACE(REPLACE(LOWER(career_url), 'https://', ''), 'http://', '')) LIKE '%/%'
              AND RTRIM(SUBSTR(career_url, INSTR(career_url, '://') + 3), '/') LIKE '%/%'
            """
        ).fetchone()[0]
        reachable_career_pages = conn.execute(
            """
            SELECT COUNT(*) FROM companies
            WHERE TRIM(COALESCE(career_url, '')) != ''
              AND RTRIM(SUBSTR(career_url, INSTR(career_url, '://') + 3), '/') LIKE '%/%'
              AND last_success_at != ''
            """
        ).fetchone()[0]
        validated_career_pages = conn.execute(
            """
            SELECT COUNT(*) FROM companies
            WHERE TRIM(COALESCE(career_url, '')) != ''
              AND RTRIM(SUBSTR(career_url, INSTR(career_url, '://') + 3), '/') LIKE '%/%'
              AND verified = 1
            """
        ).fetchone()[0]
        plausible_career = reachable_career_pages
        validated_ats = conn.execute(
            """
            SELECT COUNT(*) FROM companies
            WHERE verified = 1
              AND LOWER(COALESCE(ats_provider, '')) IN ('greenhouse', 'lever', 'ashby', 'smartrecruiters', 'keka')
              AND TRIM(COALESCE(ats_slug, '')) != ''
            """
        ).fetchone()[0]
        review_companies = conn.execute(
            "SELECT COUNT(*) FROM companies WHERE verification_status IN ('NEEDS_REVIEW', 'UNVERIFIED')"
        ).fetchone()[0]
        scanned_companies = conn.execute("SELECT COUNT(*) FROM companies WHERE last_success_at != ''").fetchone()[0]
        failed_companies = conn.execute("SELECT COUNT(*) FROM companies WHERE last_error != ''").fetchone()[0]
        last_scan_row = conn.execute("SELECT MAX(last_success_at) FROM companies").fetchone()[0]
        verified_active = conn.execute("SELECT COUNT(*) FROM jobs WHERE verification_status = 'VERIFIED_ACTIVE'").fetchone()[0]
        india_remote = conn.execute("SELECT COUNT(*) FROM jobs WHERE india_remote_eligible = 'YES'").fetchone()[0]
        fresher_jobs = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE experience_req IN ('FRESHER', 'ENTRY_LEVEL', 'JUNIOR', 'INTERNSHIP', '0_1_YEARS', '0_2_YEARS', 'FRESHER_0_1')"
        ).fetchone()[0]
        total_jobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        return {
            "total_companies": int(total_companies),
            "registered_companies": int(total_companies),
            "reachable_official_sites": int(reachable_official),
            "configured_career_urls": int(configured_career_urls),
            "reachable_career_pages": int(reachable_career_pages),
            "validated_career_pages": int(validated_career_pages),
            "plausible_career_pages": int(plausible_career),
            "validated_supported_ats_boards": int(validated_ats),
            "verified_companies": int(verified_companies),
            "review_companies": int(review_companies),
            "scanned_companies": int(scanned_companies),
            "failed_companies": int(failed_companies),
            "last_successful_scan": str(last_scan_row or ""),
            "total_jobs": int(total_jobs),
            "verified_active_jobs": int(verified_active),
            "india_remote_jobs": int(india_remote),
            "fresher_jobs": int(fresher_jobs),
        }


def record_job_source(
    db_path: Path,
    *,
    job_id: int,
    source: str,
    source_url: str,
    ats_provider: str = "",
    ats_job_id: str = "",
) -> None:
    now = _ist_now()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO job_sources (job_id, source, source_url, ats_provider, ats_job_id, seen_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (int(job_id), source.strip(), source_url.strip(), ats_provider.strip(), ats_job_id.strip(), now),
        )


def upsert_verified_vacancy(
    db_path: Path,
    *,
    url: str,
    company: str = "",
    role: str = "",
    source: str = "",
    hr_email: str = "",
    priority_tier: int = 2,
    role_family: str = "flutter",
    company_domain: str = "",
    ats_provider: str = "",
    ats_job_id: str = "",
    official_company_url: str = "",
    career_page_url: str = "",
    official_listing_url: str = "",
    application_url: str = "",
    job_location: str = "",
    workplace_type: str = "",
    india_remote_eligible: str = "UNKNOWN",
    experience_req: str = "UNKNOWN",
    jd_text: str = "",
    company_size: str = "UNKNOWN",
    verification_status: str = "UNVERIFIED",
    verification_reason: str = "",
    verification_evidence: str = "",
    verification_confidence: int = 0,
    match_score: int | None = None,
    discovery_score: int | None = None,
    match_category: str = "",
    match_breakdown_json: str = "",
    match_explanation: str = "",
    published_at: str = "",
    salary_text: str = "",
    employment_type: str = "",
    email_source_url: str = "",
    email_evidence: str = "",
    duplicate_of_id: int | None = None,
) -> tuple[int, bool]:
    """Insert or idempotently update a discovered vacancy WITHOUT overwriting application history.

    Returns (job_id, is_new_insert).
    """
    if verification_status and verification_status not in VERIFICATION_STATUSES:
        raise ValueError(f"Invalid verification_status: {verification_status}")
    if match_category and match_category not in MATCH_CATEGORIES:
        raise ValueError(f"Invalid match_category: {match_category}")

    now = _ist_now()
    canonical_url = url.strip()
    is_new = False
    eff_discovery_score = discovery_score if discovery_score is not None else match_score
    eff_compat_score = match_score if match_score is not None else discovery_score

    with get_conn(db_path) as conn:
        target_id = duplicate_of_id
        if target_id is None and ats_provider and ats_job_id:
            row = conn.execute(
                "SELECT id FROM jobs WHERE ats_provider = ? AND ats_job_id = ? LIMIT 1",
                (ats_provider.strip(), ats_job_id.strip()),
            ).fetchone()
            if row:
                target_id = int(row["id"])
        if target_id is None:
            row = conn.execute("SELECT id FROM jobs WHERE url = ? LIMIT 1", (canonical_url,)).fetchone()
            if row:
                target_id = int(row["id"])

        if target_id is not None:
            # Update verification/discovery metadata ONLY — NEVER overwrite jobs.status!
            conn.execute(
                """
                UPDATE jobs
                SET company = CASE WHEN company = '' AND ? != '' THEN ? ELSE company END,
                    company_domain = CASE WHEN company_domain = '' AND ? != '' THEN ? ELSE company_domain END,
                    ats_provider = CASE WHEN ats_provider = '' AND ? != '' THEN ? ELSE ats_provider END,
                    ats_job_id = CASE WHEN ats_job_id = '' AND ? != '' THEN ? ELSE ats_job_id END,
                    official_company_url = CASE WHEN ? != '' THEN ? ELSE official_company_url END,
                    career_page_url = CASE WHEN ? != '' THEN ? ELSE career_page_url END,
                    official_listing_url = CASE WHEN ? != '' THEN ? ELSE official_listing_url END,
                    application_url = CASE WHEN ? != '' THEN ? ELSE application_url END,
                    job_location = CASE WHEN ? != '' THEN ? ELSE job_location END,
                    workplace_type = CASE WHEN ? != '' THEN ? ELSE workplace_type END,
                    india_remote_eligible = CASE WHEN ? != 'UNKNOWN' THEN ? ELSE india_remote_eligible END,
                    experience_req = CASE WHEN ? != 'UNKNOWN' THEN ? ELSE experience_req END,
                    jd_text = CASE WHEN ? != '' THEN ? ELSE jd_text END,
                    company_size = CASE WHEN ? != 'UNKNOWN' THEN ? ELSE company_size END,
                    verification_status = CASE WHEN ? = 'DUPLICATE' AND verification_status IN ('VERIFIED_ACTIVE', 'VERIFIED_CLOSED', 'NEEDS_REVIEW', 'UNVERIFIED', 'INVALID_LISTING') THEN verification_status ELSE ? END,
                    verification_reason = CASE WHEN ? = 'DUPLICATE' AND verification_status IN ('VERIFIED_ACTIVE', 'VERIFIED_CLOSED', 'NEEDS_REVIEW', 'UNVERIFIED', 'INVALID_LISTING') THEN verification_reason ELSE ? END,
                    verification_evidence = CASE WHEN ? = 'DUPLICATE' AND verification_status IN ('VERIFIED_ACTIVE', 'VERIFIED_CLOSED', 'NEEDS_REVIEW', 'UNVERIFIED', 'INVALID_LISTING') THEN verification_evidence ELSE ? END,
                    verification_confidence = CASE WHEN ? = 'DUPLICATE' AND verification_status IN ('VERIFIED_ACTIVE', 'VERIFIED_CLOSED', 'NEEDS_REVIEW', 'UNVERIFIED', 'INVALID_LISTING') THEN verification_confidence ELSE ? END,
                    discovery_score = COALESCE(?, discovery_score),
                    match_score = COALESCE(match_score, ?),
                    match_category = CASE WHEN ? != '' THEN ? ELSE match_category END,
                    match_breakdown_json = CASE WHEN ? != '' THEN ? ELSE match_breakdown_json END,
                    match_explanation = CASE WHEN ? != '' THEN ? ELSE match_explanation END,
                    published_at = CASE WHEN ? != '' THEN ? ELSE published_at END,
                    salary_text = CASE WHEN ? != '' THEN ? ELSE salary_text END,
                    employment_type = CASE WHEN ? != '' THEN ? ELSE employment_type END,
                    email_source_url = CASE WHEN email_source_url = '' AND ? != '' THEN ? ELSE email_source_url END,
                    email_evidence = CASE WHEN email_evidence = '' AND ? != '' THEN ? ELSE email_evidence END,
                    last_checked_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    company.strip(), company.strip(),
                    company_domain.strip(), company_domain.strip(),
                    ats_provider.strip(), ats_provider.strip(),
                    ats_job_id.strip(), ats_job_id.strip(),
                    official_company_url.strip(), official_company_url.strip(),
                    career_page_url.strip(), career_page_url.strip(),
                    official_listing_url.strip(), official_listing_url.strip(),
                    application_url.strip(), application_url.strip(),
                    job_location.strip(), job_location.strip(),
                    workplace_type.strip(), workplace_type.strip(),
                    india_remote_eligible, india_remote_eligible,
                    experience_req, experience_req,
                    jd_text, jd_text,
                    company_size, company_size,
                    verification_status, verification_status,
                    verification_status, verification_reason,
                    verification_status, verification_evidence,
                    verification_status, int(verification_confidence),
                    eff_discovery_score,
                    eff_compat_score,
                    match_category, match_category,
                    match_breakdown_json, match_breakdown_json,
                    match_explanation, match_explanation,
                    published_at, published_at,
                    salary_text.strip(), salary_text.strip(),
                    employment_type.strip(), employment_type.strip(),
                    email_source_url.strip(), email_source_url.strip(),
                    email_evidence.strip(), email_evidence.strip(),
                    now,
                    now,
                    target_id,
                ),
            )
            job_id = target_id
        else:
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    url, company, role, source, hr_email, priority_tier, role_family,
                    status, match_score, discovery_score, company_domain,
                    ats_provider, ats_job_id, official_company_url, career_page_url,
                    official_listing_url, application_url, job_location, workplace_type,
                    india_remote_eligible, experience_req, jd_text, company_size,
                    verification_status, verification_reason, verification_evidence,
                    verification_confidence, last_checked_at, match_category,
                    match_breakdown_json, match_explanation, published_at,
                    salary_text, employment_type,
                    email_source_url, email_evidence,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    'DISCOVERED', ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?
                )
                """,
                (
                    canonical_url, company.strip(), role.strip(), source.strip(), hr_email.strip(),
                    int(priority_tier), role_family.strip() or "flutter", eff_compat_score, eff_discovery_score, company_domain.strip(),
                    ats_provider.strip(), ats_job_id.strip(), official_company_url.strip(), career_page_url.strip(),
                    official_listing_url.strip(), application_url.strip(), job_location.strip(), workplace_type.strip(),
                    india_remote_eligible, experience_req, jd_text, company_size,
                    verification_status, verification_reason, verification_evidence,
                    int(verification_confidence), now, match_category,
                    match_breakdown_json, match_explanation, published_at,
                    salary_text.strip(), employment_type.strip(),
                    email_source_url.strip(), email_evidence.strip(),
                    now, now,
                ),
            )
            job_id = int(cur.lastrowid)
            is_new = True

        conn.execute(
            """
            INSERT OR IGNORE INTO job_sources (job_id, source, source_url, ats_provider, ats_job_id, seen_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (job_id, source.strip(), canonical_url, ats_provider.strip(), ats_job_id.strip(), now),
        )
    return job_id, is_new


def _file_sha256_if_exists(path_str: str) -> str:
    """Return hex SHA-256 digest when `path_str` points to a readable local file, else ''."""
    p_str = str(path_str or "").strip()
    if not p_str:
        return ""
    try:
        p = Path(p_str)
        if p.is_file():
            return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return ""
    return ""


def compute_application_hash(
    *,
    channel: str = "",
    target: str = "",
    subject: str = "",
    preview_text: str = "",
    cover_letter: str = "",
    resume_path: str = "",
    answers_json: str = "",
) -> str:
    """Deterministic SHA-256 hash tying an explicit approval to the exact reviewed application artifacts."""
    payload = json.dumps(
        {
            "channel": (channel or "").strip().upper(),
            "target": (target or "").strip(),
            "subject": (subject or "").strip(),
            "preview_text": (preview_text or "").strip(),
            "cover_letter": (cover_letter or "").strip(),
            "resume_path": str(resume_path or "").strip(),
            "resume_sha256": _file_sha256_if_exists(resume_path),
            "answers_json": (answers_json or "").strip(),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def invalidate_stale_approvals(
    db_path: Path,
    job_id: int,
    new_hash: str,
    *,
    reason: str = "Application content changed after review; re-approval required",
) -> int:
    """Cancel prior PENDING or APPROVED requests for `job_id` whose content_hash differs from `new_hash`."""
    if not db_path.exists():
        return 0
    now = _ist_now()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE approval_requests
            SET status = 'CANCELLED', note = ?, decided_at = ?
            WHERE job_id = ?
              AND status IN ('PENDING', 'APPROVED')
              AND content_hash != ''
              AND content_hash != ?
            """,
            (reason.strip(), now, int(job_id), (new_hash or "").strip()),
        )
        return cur.rowcount


def create_approval_request(
    db_path: Path,
    *,
    job_id: int,
    channel: str,
    target: str = "",
    subject: str = "",
    preview_text: str = "",
    note: str = "",
    content_hash: str = "",
    resume_path: str = "",
    cover_letter: str = "",
    answers_json: str = "",
) -> int:
    """Create or reuse a PENDING approval request bound to `content_hash`.

    If resume, cover letter, answers, or message change later, prior approvals for that job
    are invalidated before creating the new PENDING request.
    """
    now = _ist_now()
    eff_hash = content_hash.strip() or compute_application_hash(
        channel=channel,
        target=target,
        subject=subject,
        preview_text=preview_text,
        cover_letter=cover_letter,
        resume_path=resume_path,
        answers_json=answers_json,
    )
    with get_conn(db_path) as conn:
        existing = conn.execute(
            "SELECT id, content_hash FROM approval_requests WHERE job_id = ? AND status = 'PENDING' ORDER BY id DESC LIMIT 1",
            (int(job_id),),
        ).fetchone()
        if existing and (not existing["content_hash"] or existing["content_hash"] == eff_hash):
            return int(existing["id"])
        conn.execute(
            """
            UPDATE approval_requests
            SET status = 'CANCELLED', note = 'Superseded by updated application draft', decided_at = ?
            WHERE job_id = ? AND status IN ('PENDING', 'APPROVED') AND content_hash != ?
            """,
            (now, int(job_id), eff_hash),
        )
        cur = conn.execute(
            """
            INSERT INTO approval_requests (
                job_id, channel, target, subject, preview_text, status, note, created_at,
                content_hash, resume_path, cover_letter, answers_json
            ) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?)
            """,
            (
                int(job_id),
                channel.strip(),
                target.strip(),
                subject.strip(),
                preview_text.strip(),
                note.strip(),
                now,
                eff_hash,
                str(resume_path or "").strip(),
                cover_letter.strip(),
                answers_json.strip(),
            ),
        )
        return int(cur.lastrowid)


def decide_approval_request(
    db_path: Path,
    request_id: int,
    *,
    approved: bool,
    note: str = "",
) -> bool:
    """Approve or reject a queued approval request explicitly."""
    new_status = "APPROVED" if approved else "REJECTED"
    now = _ist_now()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            "UPDATE approval_requests SET status = ?, note = ?, decided_at = ? WHERE id = ?",
            (new_status, note.strip(), now, int(request_id)),
        )
        return cur.rowcount > 0


def is_job_approved(db_path: Path, job_id: int, *, expected_hash: str = "") -> bool:
    """Return True ONLY if an explicit APPROVED approval_request matches `expected_hash` (when supplied)."""
    if not db_path.exists():
        return False
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT content_hash FROM approval_requests WHERE job_id = ? AND status = 'APPROVED' ORDER BY id DESC LIMIT 1",
            (int(job_id),),
        ).fetchone()
        if row is None:
            return False
        if expected_hash:
            stored = str(row["content_hash"] or "").strip()
            if not stored or stored != expected_hash.strip():
                return False
        return True


def sanitize_endpoint_url(url: str) -> str:
    """Strip secret query parameters (api_key, token, key, secret, password, auth) from endpoint URLs."""
    raw = (url or "").strip()
    if not raw or "?" not in raw:
        return raw
    import urllib.parse

    parsed = urllib.parse.urlparse(raw)
    secret_keys = {"api_key", "apikey", "token", "access_token", "key", "secret", "password", "auth"}
    qs = [
        (k, "<REDACTED>" if k.lower() in secret_keys else v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    ]
    return urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path, parsed.params, urllib.parse.urlencode(qs), "")
    )


def record_discovery_run(
    db_path: Path,
    *,
    provider: str,
    companies_scanned: int = 0,
    listings_discovered: int = 0,
    details_fetched: int = 0,
    active_verified: int = 0,
    flutter_verified: int = 0,
    fresher_count: int = 0,
    india_remote_count: int = 0,
    duplicates: int = 0,
    filtered_irrelevant: int = 0,
    errors_count: int = 0,
    error_sample: str = "",
    duration_sec: float = 0.0,
    run_id: str = "",
    source: str = "",
    outcome: str = "",
    error_category: str = "",
    retryable: bool = False,
    raw_fetched: int = 0,
    parsed_count: int = 0,
    prefiltered_count: int = 0,
    blocklist_matches: int = 0,
    filtered_reasons_json: str = "{}",
    inserted_count: int = 0,
    new_companies_count: int = 0,
    started_at: str = "",
    finished_at: str = "",
) -> None:
    now = _ist_now()
    eff_outcome = (outcome or "").strip().upper()
    if not eff_outcome:
        if errors_count > 0 and listings_discovered == 0:
            eff_outcome = "FAILED"
        elif errors_count > 0 and listings_discovered > 0:
            eff_outcome = "PARTIAL"
        elif listings_discovered == 0:
            eff_outcome = "EMPTY"
        else:
            eff_outcome = "SUCCESS"
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO discovery_runs (
                provider, companies_scanned, listings_discovered, details_fetched,
                active_verified, flutter_verified, fresher_count, india_remote_count,
                duplicates, filtered_irrelevant, errors_count, error_sample, duration_sec, recorded_at,
                run_id, source, outcome, error_category, retryable, raw_fetched, parsed_count,
                prefiltered_count, blocklist_matches, filtered_reasons_json, inserted_count,
                new_companies_count, started_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                provider.strip(),
                int(companies_scanned),
                int(listings_discovered),
                int(details_fetched),
                int(active_verified),
                int(flutter_verified),
                int(fresher_count),
                int(india_remote_count),
                int(duplicates),
                int(filtered_irrelevant),
                int(errors_count),
                (error_sample or "")[:400],
                round(float(duration_sec), 2),
                now,
                run_id.strip(),
                (source or provider).strip(),
                eff_outcome,
                error_category.strip(),
                1 if retryable else 0,
                int(raw_fetched),
                int(parsed_count),
                int(prefiltered_count),
                int(blocklist_matches),
                filtered_reasons_json or "{}",
                int(inserted_count),
                int(new_companies_count),
                started_at or now,
                finished_at or now,
            ),
        )


def record_discovery_query_run(
    db_path: Path,
    *,
    run_id: str = "",
    query_id: str = "",
    provider: str,
    source: str = "",
    role_term: str = "",
    location_term: str = "",
    endpoint_url: str = "",
    pages_requested: int = 0,
    pages_fetched: int = 0,
    started_at: str = "",
    finished_at: str = "",
    duration_sec: float = 0.0,
    outcome: str = "EMPTY",
    error_category: str = "",
    retryable: bool = False,
    raw_listings: int = 0,
    parsed_listings: int = 0,
    prefiltered_listings: int = 0,
    duplicate_listings: int = 0,
    blocklist_matches: int = 0,
    filtered_reasons_json: str = "{}",
    inserted_jobs: int = 0,
    new_companies: int = 0,
    stop_reason: str = "",
) -> None:
    now = _ist_now()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO discovery_query_runs (
                run_id, query_id, provider, source, role_term, location_term, endpoint_url,
                pages_requested, pages_fetched, started_at, finished_at, duration_sec,
                outcome, error_category, retryable, raw_listings, parsed_listings,
                prefiltered_listings, duplicate_listings, blocklist_matches,
                filtered_reasons_json, inserted_jobs, new_companies, recorded_at, stop_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id.strip(),
                query_id.strip(),
                provider.strip(),
                (source or provider).strip(),
                role_term.strip(),
                location_term.strip(),
                sanitize_endpoint_url(endpoint_url),
                int(pages_requested),
                int(pages_fetched),
                started_at or now,
                finished_at or now,
                round(float(duration_sec), 3),
                outcome.strip().upper(),
                error_category.strip(),
                1 if retryable else 0,
                int(raw_listings),
                int(parsed_listings),
                int(prefiltered_listings),
                int(duplicate_listings),
                int(blocklist_matches),
                filtered_reasons_json or "{}",
                int(inserted_jobs),
                int(new_companies),
                now,
                stop_reason.strip(),
            ),
        )


def explain_discovery_run(db_path: Path, *, run_id: str = "") -> dict[str, Any]:
    """Summarize why a discovery run produced or failed to produce new jobs.

    Stage counts are NOT an exact partition because a listing can pass through multiple stages.
    Distinguishes: empty source, all-already-known, filtered, provider failure, and disabled.
    """
    if not db_path.exists():
        return {"run_id": run_id, "providers": [], "note": "Database not found"}
    with get_conn(db_path) as conn:
        if not run_id:
            row = conn.execute(
                "SELECT run_id FROM discovery_runs WHERE run_id != '' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            run_id = str(row["run_id"]) if row else ""
        if run_id:
            rows = conn.execute(
                "SELECT * FROM discovery_runs WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM discovery_runs ORDER BY id DESC LIMIT 10"
            ).fetchall()

    providers_out: list[dict[str, Any]] = []
    totals = {
        "fetched": 0,
        "already_known": 0,
        "filtered": 0,
        "inserted": 0,
        "errors": 0,
    }
    for r in rows:
        d = dict(r)
        fetched = int(d.get("raw_fetched") or d.get("listings_discovered") or 0)
        known = int(d.get("duplicates") or 0) + int(d.get("blocklist_matches") or 0)
        filtered = int(d.get("filtered_irrelevant") or 0) + int(d.get("prefiltered_count") or 0)
        inserted = int(d.get("inserted_count") or 0)
        errors = int(d.get("errors_count") or 0)
        outcome = str(d.get("outcome") or "EMPTY").upper()

        if outcome == "DISABLED":
            zero_reason = "Provider disabled / credentials unconfigured"
        elif outcome in ("FAILED", "RATE_LIMITED", "BLOCKED"):
            zero_reason = f"Provider/configuration failure ({outcome}: {d.get('error_category') or d.get('error_sample') or 'error'})"
        elif inserted > 0:
            zero_reason = f"Produced {inserted} new job(s)"
        elif fetched == 0 and known == 0:
            zero_reason = "No results returned by source"
        elif known > 0 and filtered == 0:
            zero_reason = "Results returned but all already known (duplicates/blocklist)"
        elif filtered > 0 and known == 0:
            zero_reason = "Results returned but all filtered (irrelevant/senior/closed/stale)"
        else:
            zero_reason = "Results returned but all already known or filtered"

        totals["fetched"] += fetched
        totals["already_known"] += known
        totals["filtered"] += filtered
        totals["inserted"] += inserted
        totals["errors"] += errors
        providers_out.append(
            {
                "provider": d["provider"],
                "outcome": outcome,
                "fetched": fetched,
                "already_known": known,
                "filtered": filtered,
                "inserted": inserted,
                "errors": errors,
                "zero_reason": zero_reason,
                "filtered_reasons": d.get("filtered_reasons_json") or "{}",
            }
        )
    return {
        "run_id": run_id,
        "note": "Stage counts are overlapping pipeline checkpoints, not a strict partition.",
        "totals": totals,
        "providers": providers_out,
    }


def get_discovery_health(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        return {"providers": [], "missing_fields": {}}
    with get_conn(db_path) as conn:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        providers_out: list[dict[str, Any]] = []
        if "discovery_runs" in tables:
            for r in conn.execute(
                """
                SELECT provider,
                       COUNT(*) AS runs_count,
                       MAX(recorded_at) AS last_run_at,
                       SUM(companies_scanned) AS companies_scanned,
                       SUM(listings_discovered) AS listings_discovered,
                       SUM(details_fetched) AS details_fetched,
                       SUM(active_verified) AS active_verified,
                       SUM(flutter_verified) AS flutter_verified,
                       SUM(fresher_count) AS fresher_count,
                       SUM(india_remote_count) AS india_remote_count,
                       SUM(duplicates) AS duplicates,
                       SUM(filtered_irrelevant) AS filtered_irrelevant,
                       SUM(errors_count) AS errors_count,
                       ROUND(AVG(duration_sec), 2) AS avg_duration_sec
                FROM discovery_runs
                GROUP BY provider
                ORDER BY last_run_at DESC
                """
            ).fetchall():
                providers_out.append(dict(r))
        missing = {}
        if "jobs" in tables:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN COALESCE(company,'')='' THEN 1 ELSE 0 END) AS missing_company,
                       SUM(CASE WHEN COALESCE(jd_text,'')='' THEN 1 ELSE 0 END) AS missing_jd,
                       SUM(CASE WHEN COALESCE(application_url,'')='' THEN 1 ELSE 0 END) AS missing_apply_url,
                       SUM(CASE WHEN COALESCE(verification_status,'')='' THEN 1 ELSE 0 END) AS missing_verification
                FROM jobs
                """
            ).fetchone()
            missing = dict(row) if row else {}
        return {"providers": providers_out, "missing_fields": missing}


def mark_approval_executed(db_path: Path, job_id: int, *, request_id: int | None = None) -> None:
    now = _ist_now()
    with get_conn(db_path) as conn:
        if request_id is not None:
            conn.execute(
                """
                UPDATE approval_requests
                SET status = 'EXECUTED', decided_at = COALESCE(NULLIF(decided_at, ''), ?)
                WHERE id = ? AND job_id = ? AND status IN ('APPROVED', 'EXECUTING')
                """,
                (now, int(request_id), int(job_id)),
            )
        else:
            conn.execute(
                "UPDATE approval_requests SET status = 'EXECUTED' WHERE job_id = ? AND status IN ('APPROVED', 'EXECUTING')",
                (int(job_id),),
            )


def claim_approval_for_execution(
    db_path: Path,
    request_id: int,
    *,
    expected_hash: str,
) -> tuple[bool, str]:
    """Atomically transition an APPROVED request -> EXECUTING inside a SQLite BEGIN IMMEDIATE transaction.

    Prevents concurrent workers or repeated runs from executing the same approval twice.
    """
    if not db_path.exists():
        return False, "db_missing"
    eff_hash = (expected_hash or "").strip()
    if not eff_hash:
        return False, "missing_expected_hash"
    now = _ist_now()
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        req = conn.execute(
            "SELECT id, job_id, status, content_hash FROM approval_requests WHERE id = ?",
            (int(request_id),),
        ).fetchone()
        if req is None:
            conn.execute("ROLLBACK")
            return False, "request_not_found"
        req_status = str(req["status"] or "")
        if req_status == "EXECUTING":
            conn.execute("ROLLBACK")
            return False, "already_executing"
        if req_status == "EXECUTED":
            conn.execute("ROLLBACK")
            return False, "already_executed"
        if req_status != "APPROVED":
            conn.execute("ROLLBACK")
            return False, f"invalid_request_status:{req_status}"
        stored_hash = str(req["content_hash"] or "").strip()
        if not stored_hash or stored_hash != eff_hash:
            conn.execute("ROLLBACK")
            return False, "content_hash_mismatch"

        job = conn.execute(
            "SELECT id, status FROM jobs WHERE id = ?",
            (int(req["job_id"]),),
        ).fetchone()
        if job is None:
            conn.execute("ROLLBACK")
            return False, "job_not_found"
        if str(job["status"] or "") != "AWAITING_APPROVAL":
            conn.execute("ROLLBACK")
            return False, f"invalid_job_status:{job['status']}"

        cur = conn.execute(
            """
            UPDATE approval_requests
            SET status = 'EXECUTING', note = ?
            WHERE id = ? AND status = 'APPROVED' AND content_hash = ?
            """,
            (f"Claimed for execution at {now}", int(request_id), eff_hash),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return False, "claim_conflict"
        conn.execute("COMMIT")
        return True, "claimed"
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def is_approval_claimed_for_execution(
    db_path: Path,
    request_id: int,
    job_id: int,
    *,
    expected_hash: str,
) -> bool:
    """Return True ONLY when `request_id` is in EXECUTING state for `job_id` with matching `expected_hash`."""
    if not db_path.exists() or not expected_hash:
        return False
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT status, content_hash FROM approval_requests WHERE id = ? AND job_id = ?",
            (int(request_id), int(job_id)),
        ).fetchone()
        if row is None:
            return False
        return str(row["status"] or "") == "EXECUTING" and str(row["content_hash"] or "").strip() == expected_hash.strip()


def mark_approval_manual_review(
    db_path: Path,
    request_id: int,
    job_id: int,
    *,
    reason: str,
) -> None:
    """Route an interrupted/uncertain/failed approval request and its job to MANUAL_REVIEW."""
    now = _ist_now()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            UPDATE approval_requests
            SET status = 'MANUAL_REVIEW', note = ?, decided_at = COALESCE(NULLIF(decided_at, ''), ?)
            WHERE id = ? AND status IN ('APPROVED', 'EXECUTING')
            """,
            (reason.strip(), now, int(request_id)),
        )
        conn.execute(
            """
            UPDATE jobs
            SET status = 'MANUAL_REVIEW', error = ?, updated_at = ?
            WHERE id = ? AND status IN ('AWAITING_APPROVAL', 'QA_APPROVED')
            """,
            (reason.strip(), now, int(job_id)),
        )


def list_stale_executing_approvals(
    db_path: Path,
    *,
    stale_after_minutes: int = 15,
) -> list[dict[str, Any]]:
    """Read-only report of interrupted/stale EXECUTING approval requests (never retries or mutates)."""
    if not db_path.exists():
        return []
    now = datetime.now(IST)
    out: list[dict[str, Any]] = []
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT a.id AS request_id, a.job_id, a.channel, a.target, a.note,
                   a.created_at, a.decided_at, j.company, j.role, j.updated_at AS job_updated_at
            FROM approval_requests a
            LEFT JOIN jobs j ON j.id = a.job_id
            WHERE a.status = 'EXECUTING'
            ORDER BY a.id ASC
            """
        ).fetchall()
    for r in rows:
        note = str(r["note"] or "")
        claimed_ts = ""
        m = re.search(r"Claimed for execution at\s+(\S+)", note)
        if m:
            claimed_ts = m.group(1).strip()
        ref_ts = claimed_ts or str(r["job_updated_at"] or "") or str(r["decided_at"] or "") or str(r["created_at"] or "")
        age_minutes: float | None = None
        is_stale = True
        if ref_ts:
            try:
                dt = datetime.fromisoformat(ref_ts)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=IST)
                age_minutes = round(max(0.0, (now - dt.astimezone(IST)).total_seconds() / 60.0), 1)
                is_stale = age_minutes >= max(0, int(stale_after_minutes))
            except ValueError:
                pass
        out.append(
            {
                "request_id": int(r["request_id"]),
                "job_id": int(r["job_id"]),
                "company": str(r["company"] or ""),
                "role": str(r["role"] or ""),
                "channel": str(r["channel"] or ""),
                "target": str(r["target"] or ""),
                "claimed_at": ref_ts,
                "age_minutes": age_minutes,
                "is_stale": is_stale,
                "note": note,
            }
        )
    return out


STAGED_SOURCE_STATES = frozenset(
    {"CANDIDATE", "VALIDATED_OFFICIAL", "NEEDS_MANUAL_REVIEW", "REJECTED", "BLOCKED", "STALE"}
)


def upsert_staged_source(
    db_path: Path,
    *,
    company_id: int | None = None,
    company_domain: str,
    company_name: str = "",
    source_kind: str,
    candidate_url: str,
    ats_provider: str = "",
    ats_slug: str = "",
    state: str = "CANDIDATE",
    evidence_source_url: str = "",
    evidence_detail: str = "",
    error_category: str = "",
    validated_at: str = "",
) -> int:
    """Idempotently stage or update a recovered career-page or ATS board candidate."""
    st = state.strip().upper()
    if st not in STAGED_SOURCE_STATES:
        raise ValueError(f"Invalid staged_source state: {state}")
    import unicodedata
    dom = unicodedata.normalize("NFKC", company_domain or "").strip().lower().removeprefix("www.")
    dom = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2212]", "-", dom)
    kind = source_kind.strip().upper()
    url = candidate_url.strip()
    now = _ist_now()
    with get_conn(db_path) as conn:
        existing = conn.execute(
            "SELECT id FROM staged_sources WHERE company_domain = ? AND source_kind = ? AND candidate_url = ?",
            (dom, kind, url),
        ).fetchone()
        if existing is not None:
            conn.execute(
                """
                UPDATE staged_sources
                SET company_id = COALESCE(?, company_id),
                    company_name = CASE WHEN ? != '' THEN ? ELSE company_name END,
                    ats_provider = CASE WHEN ? != '' THEN ? ELSE ats_provider END,
                    ats_slug = CASE WHEN ? != '' THEN ? ELSE ats_slug END,
                    state = ?,
                    evidence_source_url = CASE WHEN ? != '' THEN ? ELSE evidence_source_url END,
                    evidence_detail = CASE WHEN ? != '' THEN ? ELSE evidence_detail END,
                    error_category = ?,
                    validated_at = CASE WHEN ? != '' THEN ? ELSE validated_at END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    company_id,
                    company_name.strip(), company_name.strip(),
                    ats_provider.strip(), ats_provider.strip(),
                    ats_slug.strip(), ats_slug.strip(),
                    st,
                    evidence_source_url.strip(), evidence_source_url.strip(),
                    evidence_detail.strip(), evidence_detail.strip(),
                    error_category.strip(),
                    validated_at.strip(), validated_at.strip(),
                    now,
                    int(existing["id"]),
                ),
            )
            return int(existing["id"])
        cur = conn.execute(
            """
            INSERT INTO staged_sources (
                company_id, company_domain, company_name, source_kind, candidate_url,
                ats_provider, ats_slug, state, evidence_source_url, evidence_detail,
                error_category, validated_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                company_id,
                dom,
                company_name.strip(),
                kind,
                url,
                ats_provider.strip(),
                ats_slug.strip(),
                st,
                evidence_source_url.strip(),
                evidence_detail.strip(),
                error_category.strip(),
                validated_at.strip(),
                now,
                now,
            ),
        )
        return int(cur.lastrowid)


def list_staged_sources(db_path: Path, *, state: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    with get_conn(db_path) as conn:
        if state:
            rows = conn.execute(
                "SELECT * FROM staged_sources WHERE state = ? ORDER BY id DESC LIMIT ?",
                (state.strip().upper(), int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM staged_sources ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]


def cancel_approval_request(db_path: Path, request_id: int, *, note: str = "Cancelled by user") -> bool:
    """Cancel a PENDING approval request without modifying job application history."""
    now = _ist_now()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            "UPDATE approval_requests SET status = 'CANCELLED', note = ?, decided_at = ? WHERE id = ? AND status = 'PENDING'",
            (note.strip(), now, int(request_id)),
        )
        return cur.rowcount > 0


def list_approval_requests(db_path: Path, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    with get_conn(db_path) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM approval_requests WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status.strip().upper(), int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM approval_requests ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]


def record_gmail_event(
    db_path: Path,
    *,
    message_id: str,
    event_type: str,
    thread_id: str = "",
    job_id: int | None = None,
    sender: str = "",
    subject: str = "",
    matched_by: str = "",
    received_at: str = "",
) -> bool:
    """Idempotently record a Gmail tracking event (returns True if newly inserted)."""
    mid = (message_id or "").strip()
    if not mid:
        return False
    now = _ist_now()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO gmail_events (
                message_id, thread_id, job_id, event_type, sender, subject, matched_by, received_at, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (mid, thread_id.strip(), job_id, event_type.strip().upper(), sender.strip(), subject.strip(), matched_by.strip(), received_at.strip(), now),
        )
        return cur.rowcount > 0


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


VALID_PROVENANCE_TYPES = frozenset({
    "SYSTEM_EMAIL_SEND_CONFIRMED",
    "SYSTEM_FORM_SUBMISSION_CONFIRMED",
    "LEGACY_STATUS_UNVERIFIED",
    "MANUAL_USER_CONFIRMED",
    "BOUNCED",
    "CANCELLED_OR_STALE",
})


def record_application_event(
    db_path: Path,
    *,
    job_id: int,
    event_type: str,
    channel: str = "",
    target: str = "",
    approval_request_id: int | None = None,
    content_hash: str = "",
    applied_at: str | None = None,
    evidence: str = "",
) -> int:
    """Append an application provenance event; sets jobs.applied_at immutably only on confirmed application."""
    etype = event_type.strip().upper()
    if etype not in VALID_PROVENANCE_TYPES:
        raise ValueError(f"Invalid application provenance event_type: {event_type}")
    now = _ist_now()
    eff_applied = (applied_at or "").strip() or None
    with get_conn(db_path) as conn:
        existing = conn.execute(
            """
            SELECT id FROM application_events
            WHERE job_id = ? AND event_type = ? AND channel = ? AND target = ? AND content_hash = ?
            LIMIT 1
            """,
            (int(job_id), etype, channel.strip(), target.strip(), content_hash.strip()),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])
        cur = conn.execute(
            """
            INSERT INTO application_events (
                job_id, event_type, channel, target, approval_request_id,
                content_hash, applied_at, evidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(job_id),
                etype,
                channel.strip(),
                target.strip(),
                approval_request_id,
                content_hash.strip(),
                eff_applied,
                evidence.strip(),
                now,
            ),
        )
        if etype in ("SYSTEM_EMAIL_SEND_CONFIRMED", "SYSTEM_FORM_SUBMISSION_CONFIRMED", "MANUAL_USER_CONFIRMED") and eff_applied:
            conn.execute(
                "UPDATE jobs SET applied_at = ? WHERE id = ? AND (applied_at IS NULL OR TRIM(applied_at) = '')",
                (eff_applied, int(job_id)),
            )
        return int(cur.lastrowid)


def audit_historical_provenance(db_path: Path) -> dict[str, Any]:
    """Read-only provenance classification of existing jobs without mutating statuses or fabricating dates."""
    counts: dict[str, int] = {
        "SYSTEM_EMAIL_SEND_CONFIRMED": 0,
        "SYSTEM_FORM_SUBMISSION_CONFIRMED": 0,
        "LEGACY_STATUS_UNVERIFIED": 0,
        "MANUAL_USER_CONFIRMED": 0,
        "BOUNCED": 0,
        "CANCELLED_OR_STALE": 0,
    }
    conflicts: list[dict[str, Any]] = []
    if not db_path.exists():
        return {"counts": counts, "conflicts": conflicts}
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT j.id, j.company, j.status, j.hr_email, j.email_send_allowed, j.applied_at,
                   (SELECT COUNT(*) FROM approval_requests a WHERE a.job_id = j.id AND a.status = 'EXECUTED') AS exec_cnt,
                   (SELECT COUNT(*) FROM approval_requests a WHERE a.job_id = j.id AND a.status IN ('APPROVED', 'PENDING')) AS open_app_cnt
            FROM jobs j
            WHERE j.status IN ('APPLIED_EMAIL', 'APPLIED_FORM', 'BOUNCED', 'REPLIED', 'INTERVIEW', 'CANCELLED', 'REJECTED')
            ORDER BY j.id ASC
            """
        ).fetchall()
        for r in rows:
            st = str(r["status"])
            if st == "BOUNCED":
                counts["BOUNCED"] += 1
            elif st in ("CANCELLED", "REJECTED"):
                counts["CANCELLED_OR_STALE"] += 1
            elif st in ("APPLIED_EMAIL", "APPLIED_FORM", "REPLIED", "INTERVIEW"):
                counts["LEGACY_STATUS_UNVERIFIED"] += 1
                if int(r["open_app_cnt"] or 0) > 0:
                    conflicts.append({
                        "job_id": int(r["id"]),
                        "company": str(r["company"] or ""),
                        "status": st,
                        "reason": "Applied/terminal status coexists with open APPROVED/PENDING approval_request",
                    })
                if st == "APPLIED_EMAIL" and not int(r["email_send_allowed"] or 0):
                    conflicts.append({
                        "job_id": int(r["id"]),
                        "company": str(r["company"] or ""),
                        "status": st,
                        "reason": "APPLIED_EMAIL without email_send_allowed=1 (historical unverified send)",
                    })


def reconcile_approval_requests(db_path: Path) -> dict[str, int]:
    """Idempotently reconcile orphan or terminal-job open approval_requests."""
    if not db_path.exists():
        return {"cancelled_orphans": 0, "marked_executed": 0, "cancelled_terminal": 0}
    now = _ist_now()
    with get_conn(db_path) as conn:
        c1 = conn.execute(
            """
            UPDATE approval_requests
            SET status = 'CANCELLED',
                decided_at = CASE WHEN COALESCE(decided_at, '') = '' THEN ? ELSE decided_at END,
                note = CASE WHEN COALESCE(note, '') = '' THEN 'Auto-cancelled: associated job missing' ELSE note END
            WHERE status IN ('PENDING', 'APPROVED')
              AND job_id NOT IN (SELECT id FROM jobs)
            """,
            (now,),
        ).rowcount
        c2 = conn.execute(
            """
            UPDATE approval_requests
            SET status = 'EXECUTED',
                decided_at = CASE WHEN COALESCE(decided_at, '') = '' THEN ? ELSE decided_at END
            WHERE status IN ('PENDING', 'APPROVED')
              AND job_id IN (
                  SELECT id FROM jobs
                  WHERE status IN ('APPLIED_EMAIL', 'APPLIED_FORM', 'APPLIED_LEGACY', 'SUBMITTED', 'REPLIED', 'INTERVIEW')
              )
            """,
            (now,),
        ).rowcount
        c3 = conn.execute(
            """
            UPDATE approval_requests
            SET status = 'CANCELLED',
                decided_at = CASE WHEN COALESCE(decided_at, '') = '' THEN ? ELSE decided_at END,
                note = CASE WHEN COALESCE(note, '') = '' THEN 'Auto-cancelled: job in terminal non-applied state' ELSE note END
            WHERE status IN ('PENDING', 'APPROVED')
              AND job_id IN (
                  SELECT id FROM jobs
                  WHERE status IN ('REJECTED', 'QA_REJECTED', 'SKIPPED', 'BOUNCED', 'CANCELLED')
              )
            """,
            (now,),
        ).rowcount
        conn.execute(
            """
            UPDATE jobs
            SET email_send_allowed = 0
            WHERE status = 'BOUNCED' AND COALESCE(email_send_allowed, 0) != 0
            """
        )
    return {"cancelled_orphans": int(c1 or 0), "marked_executed": int(c2 or 0), "cancelled_terminal": int(c3 or 0)}


_HOSTED_ATS_DOMAINS = frozenset(
    {
        "boards.greenhouse.io",
        "job-boards.greenhouse.io",
        "jobs.lever.co",
        "jobs.ashbyhq.com",
        "jobs.smartrecruiters.com",
        "careers.smartrecruiters.com",
        "validate.perfdrive.com",
    }
)


def deduplicate_companies(db_path: Path, excluded_keywords: tuple[str, ...] = ()) -> dict[str, int]:
    """Idempotently remove excluded companies, normalize Unicode dashes, and merge duplicate normalized_name groups."""
    if not db_path.exists():
        return {"removed_excluded": 0, "merged_duplicates": 0, "normalized_domains": 0}
    import unicodedata

    removed_excluded = 0
    merged_duplicates = 0
    normalized_domains = 0
    ex_lower = tuple(k.strip().lower() for k in excluded_keywords if k and k.strip())

    with get_conn(db_path) as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM companies ORDER BY id ASC").fetchall()]
        # 1. Remove excluded companies
        for r in rows:
            blob = f"{r.get('name') or ''} {r.get('normalized_name') or ''} {r.get('company_domain') or ''}".lower()
            if ex_lower and any(k in blob for k in ex_lower):
                conn.execute("DELETE FROM staged_sources WHERE company_id = ? OR LOWER(company_domain) = ?", (r["id"], str(r["company_domain"]).lower()))
                conn.execute("DELETE FROM companies WHERE id = ?", (r["id"],))
                removed_excluded += 1

        # 2. Normalize Unicode dashes in company_domain
        rows = [dict(r) for r in conn.execute("SELECT * FROM companies ORDER BY id ASC").fetchall()]
        for r in rows:
            raw_dom = str(r["company_domain"] or "")
            clean_dom = unicodedata.normalize("NFKC", raw_dom).strip().lower().removeprefix("www.")
            clean_dom = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2212]", "-", clean_dom)
            if clean_dom and clean_dom != raw_dom:
                conflict = conn.execute("SELECT id FROM companies WHERE LOWER(company_domain) = ? AND id != ?", (clean_dom, r["id"])).fetchone()
                if not conflict:
                    conn.execute("UPDATE companies SET company_domain = ? WHERE id = ?", (clean_dom, r["id"]))
                    normalized_domains += 1

        # 3. Merge duplicate normalized_name groups
        rows = [dict(r) for r in conn.execute("SELECT * FROM companies WHERE TRIM(COALESCE(normalized_name, '')) != '' ORDER BY id ASC").fetchall()]
        by_name: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_name.setdefault(str(r["normalized_name"]).strip().lower(), []).append(r)

        def _score_row(row: dict[str, Any]) -> tuple[int, int, int, int, int]:
            dom = str(row.get("company_domain") or "").lower()
            is_real_dom = 0 if (dom in _HOSTED_ATS_DOMAINS or "keka.com" in dom or "perfdrive.com" in dom or any(ord(ch) > 127 for ch in dom)) else 1
            is_verified = 1 if (row.get("verified") or row.get("verification_status") == "VERIFIED") else 0
            has_ats = 1 if (row.get("ats_provider") and row.get("ats_slug")) else 0
            has_career = 1 if row.get("career_url") else 0
            return (is_real_dom, is_verified, has_ats, has_career, -int(row["id"]))

        for _nname, group in by_name.items():
            if len(group) < 2:
                continue
            group_sorted = sorted(group, key=_score_row, reverse=True)
            keeper = dict(group_sorted[0])
            for dup in group_sorted[1:]:
                for col in ("official_url", "career_url", "ats_provider", "ats_slug", "location", "city"):
                    if not keeper.get(col) and dup.get(col):
                        keeper[col] = dup[col]
                if not keeper.get("verified") and dup.get("verified"):
                    keeper["verified"] = 1
                    keeper["verification_status"] = "VERIFIED"
                conn.execute("DELETE FROM staged_sources WHERE company_id = ?", (dup["id"],))
                conn.execute("DELETE FROM companies WHERE id = ?", (dup["id"],))
                merged_duplicates += 1
            conn.execute(
                """
                UPDATE companies
                SET official_url = ?, career_url = ?, ats_provider = ?, ats_slug = ?,
                    location = ?, city = ?, verified = ?, verification_status = ?
                WHERE id = ?
                """,
                (
                    keeper.get("official_url") or "",
                    keeper.get("career_url") or "",
                    keeper.get("ats_provider") or "",
                    keeper.get("ats_slug") or "",
                    keeper.get("location") or "",
                    keeper.get("city") or "",
                    int(keeper.get("verified") or 0),
                    keeper.get("verification_status") or "UNVERIFIED",
                    keeper["id"],
                ),
            )
    return {
        "removed_excluded": removed_excluded,
        "merged_duplicates": merged_duplicates,
        "normalized_domains": normalized_domains,
    }
    return {"counts": counts, "conflicts": conflicts}
