from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from db import IST, _ist_now, compute_application_hash, get_conn
from email_verifier import is_generic_local_part, is_valid_syntax, normalize_email

CONFIRMED_PROVENANCE_TYPES = frozenset({
    "SYSTEM_EMAIL_SEND_CONFIRMED",
    "SYSTEM_FORM_SUBMISSION_CONFIRMED",
    "MANUAL_USER_CONFIRMED",
})
DISQUALIFYING_JOB_STATUSES = frozenset({"BOUNCED", "REPLIED", "INTERVIEW", "REJECTED", "CANCELLED"})
FOLLOWUP_TIMEZONE = "Asia/Kolkata (IST, +05:30)"


def _parse_iso_dt(raw: str) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(IST)
    except ValueError:
        return None


def check_followup_eligibility(db_path: Path, job_id: int) -> tuple[bool, str, dict[str, Any] | None]:
    """Verify strict eligibility for creating a follow-up draft (never sends)."""
    if not db_path.exists():
        return False, "db_missing", None
    with get_conn(db_path) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (int(job_id),)).fetchone()
        if job is None:
            return False, "job_not_found", None
        status = str(job["status"] or "")
        if status in DISQUALIFYING_JOB_STATUSES:
            return False, f"disqualifying_status:{status}", None

        applied_at_str = str(job["applied_at"] or "").strip()
        applied_dt = _parse_iso_dt(applied_at_str)
        if not applied_at_str or applied_dt is None:
            return False, "missing_verified_applied_at", None

        events = conn.execute(
            "SELECT * FROM application_events WHERE job_id = ? ORDER BY id DESC",
            (int(job_id),),
        ).fetchall()
        if not events:
            return False, "no_provenance_event", None

        event_types = {str(e["event_type"]) for e in events}
        if "BOUNCED" in event_types or "CANCELLED_OR_STALE" in event_types:
            return False, "provenance_conflict_bounced_or_cancelled", None

        confirmed = next((dict(e) for e in events if str(e["event_type"]) in CONFIRMED_PROVENANCE_TYPES), None)
        if confirmed is None:
            return False, "unverified_legacy_provenance", None

        channel = str(confirmed.get("channel") or "EMAIL").upper()
        target = str(confirmed.get("target") or job["hr_email"] or "").strip()
        if channel == "EMAIL":
            clean_email = normalize_email(target)
            if not is_valid_syntax(clean_email) or is_generic_local_part(clean_email.split("@")[0]):
                return False, "invalid_or_generic_recipient", None
            target = clean_email

        existing_fu = conn.execute(
            "SELECT id FROM follow_ups WHERE job_id = ? AND provenance_event_id = ?",
            (int(job_id), int(confirmed["id"])),
        ).fetchone()
        if existing_fu is not None:
            return False, "already_scheduled", None

    return True, "eligible", {
        "job": dict(job),
        "provenance_event": confirmed,
        "applied_dt": applied_dt,
        "channel": channel,
        "target": target,
    }


def schedule_followup_draft(
    db_path: Path,
    job_id: int,
    *,
    candidate_name: str = "<CANDIDATE_NAME>",
) -> dict[str, Any]:
    """Create at most one factual follow-up draft (due applied_at + 7 calendar days IST). Never sends."""
    ok, reason, ctx = check_followup_eligibility(db_path, job_id)
    if not ok or ctx is None:
        return {"created": False, "reason": reason}

    job = ctx["job"]
    prov = ctx["provenance_event"]
    applied_dt: datetime = ctx["applied_dt"]
    due_dt = applied_dt + timedelta(days=7)
    due_str = due_dt.strftime("%Y-%m-%dT%H:%M:%S%z")
    applied_date_label = applied_dt.strftime("%Y-%m-%d")
    company = str(job.get("company") or "Hiring Team").strip()
    role = str(job.get("role") or "Flutter Developer").strip()

    subject = f"Follow-up: {role} application at {company}"
    body = (
        f"Hello {company} Hiring Team,\n\n"
        f"I am following up on my application for the {role} position submitted on {applied_date_label}.\n\n"
        f"Please let me know if any additional information is needed from my side.\n\n"
        f"Best regards,\n{candidate_name}"
    )
    f_hash = compute_application_hash(
        channel=f"FOLLOWUP_{ctx['channel']}",
        target=ctx["target"],
        subject=subject,
        preview_text=body,
    )
    now = _ist_now()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO follow_ups (
                job_id, provenance_event_id, channel, target, subject, body,
                due_at, timezone, status, content_hash, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'DRAFT', ?, ?, ?)
            """,
            (
                int(job_id),
                int(prov["id"]),
                ctx["channel"],
                ctx["target"],
                subject,
                body,
                due_str,
                FOLLOWUP_TIMEZONE,
                f_hash,
                now,
                now,
            ),
        )
        created = cur.rowcount > 0
        row = conn.execute(
            "SELECT * FROM follow_ups WHERE job_id = ? AND provenance_event_id = ?",
            (int(job_id), int(prov["id"])),
        ).fetchone()
    return {"created": created, "reason": "created" if created else "already_scheduled", "follow_up": dict(row) if row else None}


def cancel_pending_follow_ups(db_path: Path, job_id: int, *, reason: str = "Lifecycle event") -> int:
    """Cancel any DRAFT or PENDING_APPROVAL follow-ups for job_id."""
    if not db_path.exists():
        return 0
    now = _ist_now()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE follow_ups
            SET status = 'CANCELLED', cancel_reason = ?, updated_at = ?
            WHERE job_id = ? AND status IN ('DRAFT', 'PENDING_APPROVAL')
            """,
            (reason.strip(), now, int(job_id)),
        )
        return int(cur.rowcount or 0)


def audit_historical_followup_eligibility(db_path: Path) -> dict[str, Any]:
    """Read-only audit of follow-up eligibility across all applied/terminal jobs."""
    eligible = 0
    ineligible = 0
    reasons: dict[str, int] = {}
    if not db_path.exists():
        return {"eligible": 0, "ineligible": 0, "reasons": reasons}
    with get_conn(db_path) as conn:
        ids = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM jobs WHERE status IN ('APPLIED_EMAIL', 'APPLIED_FORM', 'BOUNCED', 'REPLIED', 'INTERVIEW')"
            ).fetchall()
        ]
    for jid in ids:
        ok, reason, _ = check_followup_eligibility(db_path, jid)
        if ok:
            eligible += 1
        else:
            ineligible += 1
            reasons[reason] = reasons.get(reason, 0) + 1
    return {"eligible": eligible, "ineligible": ineligible, "reasons": reasons}
