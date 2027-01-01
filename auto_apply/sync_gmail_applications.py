from __future__ import annotations

import argparse
import email
import hashlib
import imaplib
import re
import sys
from datetime import datetime, timedelta
from email.header import decode_header
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from config import get_settings
from dashboard import generate_dashboard
from db import get_conn, insert_job_if_new, update_job

PLATFORM_PATTERNS: list[tuple[str, str]] = [
    ("linkedin", "linkedin.com"),
    ("naukri", "naukri.com"),
    ("indeed", "indeed."),
    ("wellfound", "wellfound.com"),
    ("wellfound", "angel.co"),
    ("instahyre", "instahyre.com"),
    ("cutshort", "cutshort.io"),
    ("internshala", "internshala.com"),
    ("hirist", "hirist."),
    ("foundit", "foundit.in"),
    ("foundit", "monsterindia.com"),
    ("glassdoor", "glassdoor."),
    ("simplyhired", "simplyhired."),
    ("unstop", "unstop.com"),
    ("shine", "shine.com"),
    ("timesjobs", "timesjobs.com"),
    ("greenhouse", "greenhouse.io"),
    ("lever", "lever.co"),
    ("workday", "myworkday"),
    ("ashby", "ashbyhq.com"),
    ("smartrecruiters", "smartrecruiters.com"),
    ("keka", "keka.com"),
    ("zohorecruit", "zohorecruit."),
    ("freshteam", "freshteam.com"),
]

SHARED_PLATFORM_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "yahoo.com",
        "linkedin.com",
        "naukri.com",
        "indeed.com",
        "simplyhired.co.in",
        "simplyhired.com",
        "greenhouse.io",
        "lever.co",
        "ashbyhq.com",
        "smartrecruiters.com",
        "myworkday.com",
        "keka.com",
        "zohorecruit.com",
        "freshteam.com",
    }
)

APPLIED_RE = re.compile(
    r"(your application (was|has been) (sent|submitted|received)|thank you for applying|"
    r"thanks for applying|application (received|submitted|confirmation)|successfully applied|"
    r"you applied (to|for))",
    re.IGNORECASE,
)
INTERVIEW_RE = re.compile(
    r"(interview (invitation|invite|scheduled|request|round|slot)|"
    r"schedule (a|an|your) (call|interview)|would like to schedule.*interview|"
    r"shortlisted for (the )?(next round|interview))",
    re.IGNORECASE,
)
NEWSLETTER_OR_ALERT_RE = re.compile(
    r"(job alert|daily digest|weekly digest|newsletter|unsubscribe|"
    r"interview tips|interview questions|prepare for your interview|"
    r"top \d+ .*interview|jobs you might like|recommended jobs)",
    re.IGNORECASE,
)
REJECTED_RE = re.compile(
    r"(not moving forward|regret to inform|unfortunately.{0,40}(not|unable|other candidate)|"
    r"decided not to proceed|application.{0,20}(rejected|unsuccessful))",
    re.IGNORECASE,
)

# Best-effort extraction of "Role at Company" or "Company - Role"
AT_RE = re.compile(r"(?:for|to)\s+(?:the\s+)?(?P<role>[^|–—\n]{3,60}?)\s+(?:at|@)\s+(?P<company>[^|–—.,\n]{2,60})", re.IGNORECASE)
SENT_TO_RE = re.compile(r"application (?:was|has been) sent to\s+(?P<company>[^|–—.,\n]{2,60})", re.IGNORECASE)


def _decode(val: str | None) -> str:
    if not val:
        return ""
    parts = decode_header(val)
    out: list[str] = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(enc or "utf-8", errors="ignore"))
        else:
            out.append(str(chunk))
    return "".join(out).strip()


def _detect_platform(sender: str) -> str:
    low = sender.lower()
    for name, needle in PLATFORM_PATTERNS:
        if needle in low:
            return name
    return ""


def _norm_company(name: str) -> str:
    s = (name or "").lower().strip()
    s = re.sub(r"\(.*?\)", "", s)
    s = re.sub(r"\b(pvt|private|ltd|limited|llp|inc|solutions|technologies|technology|infotech|software|systems)\b\.?", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _classify(subject: str, body: str) -> str:
    text = f"{subject}\n{body}"
    if INTERVIEW_RE.search(text):
        return "INTERVIEW"
    if REJECTED_RE.search(text):
        return "REJECTED"
    if APPLIED_RE.search(text):
        return "APPLIED"
    return ""


BOUNCE_EVENT_RE = re.compile(
    r"(delivery status notification|mailer-daemon|550[\s-]+\d\.\d\.\d|554[\s-]+\d\.\d\.\d|user unknown|address not found|undeliverable)",
    re.IGNORECASE,
)
RECRUITER_REPLY_RE = re.compile(
    r"(thanks for reaching out|thank you for your interest|received your resume|would like to connect|"
    r"please share your|availability for|ctc|notice period)",
    re.IGNORECASE,
)


def classify_gmail_event(*, sender: str, subject: str, body: str, is_sent_folder: bool = False) -> str:
    """Classify email into distinct lifecycle states (never marks Sent as delivered)."""
    blob = f"{sender}\n{subject}\n{body}"
    if BOUNCE_EVENT_RE.search(blob):
        return "BOUNCED"
    if is_sent_folder:
        return "SENT"
    if NEWSLETTER_OR_ALERT_RE.search(blob):
        return "UNKNOWN"
    if INTERVIEW_RE.search(blob):
        return "INTERVIEW"
    if REJECTED_RE.search(blob):
        return "REJECTED"
    if APPLIED_RE.search(blob):
        return "DELIVERY_CONFIRMED"
    if RECRUITER_REPLY_RE.search(blob):
        return "RECRUITER_REPLIED"
    return "UNKNOWN"


def match_event_to_job(
    jobs: list[dict],
    *,
    sender: str = "",
    subject: str = "",
    body: str = "",
    thread_id: str = "",
    prior_thread_map: dict[str, int] | None = None,
) -> tuple[int | None, str]:
    """Match an email event to a job using thread refs, email/domain, ATS sender & company/role signals."""
    # 0. Thread / In-Reply-To / References correlation against prior tracked events
    if thread_id and prior_thread_map:
        for ref in re.findall(r"<[^>]+>", thread_id) or [thread_id.strip()]:
            if ref in prior_thread_map:
                return int(prior_thread_map[ref]), "thread_reference"

    s_low = (sender or "").lower()
    email_match = re.search(r"[a-z0-9._%+-]+@([a-z0-9.-]+\.[a-z]{2,})", s_low)
    sender_email = email_match.group(0) if email_match else ""
    sender_dom = email_match.group(1) if email_match else ""
    text_low = f"{sender} {subject} {body}".lower()

    # 1. Exact HR email match
    if sender_email:
        for j in jobs:
            if (j.get("hr_email") or "").strip().lower() == sender_email:
                return int(j["id"]), "exact_hr_email"

    # 2. Corporate domain match (never match shared personal or ATS vendor domains alone)
    if sender_dom and not any(sender_dom == d or sender_dom.endswith(f".{d}") for d in SHARED_PLATFORM_DOMAINS):
        for j in jobs:
            dom = (j.get("company_domain") or "").strip().lower()
            if dom and (dom == sender_dom or sender_dom.endswith(f".{dom}")):
                return int(j["id"]), "company_domain"

    # 3. Company name (word-boundary match) + optional role confirmation
    for j in jobs:
        comp = (j.get("company") or "").strip()
        if len(comp) < 4:
            continue
        if re.search(rf"\b{re.escape(comp.lower())}\b", text_low):
            role = (j.get("role") or "").strip().lower()
            if role and any(tok in text_low for tok in re.findall(r"[a-z]{4,}", role)):
                return int(j["id"]), "company_and_role_in_text"
            return int(j["id"]), "company_name_in_text"

    return None, ""


def _extract_meta(subject: str, body: str) -> tuple[str, str]:
    for text in (subject, body[:600]):
        m = AT_RE.search(text)
        if m:
            return m.group("company").strip(), m.group("role").strip()
        m2 = SENT_TO_RE.search(text)
        if m2:
            return m2.group("company").strip(), ""
    return "", subject[:80].strip()


def _body_text(msg: email.message.Message) -> str:
    chunks: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    chunks.append(payload.decode("utf-8", errors="ignore"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            chunks.append(payload.decode("utf-8", errors="ignore"))
    return "\n".join(chunks)[:2000]


def sync_gmail_events(
    settings,
    *,
    messages: list[dict[str, str]],
    apply_changes: bool = False,
) -> dict[str, int]:
    """Process parsed Gmail message dicts idempotently into `gmail_events` and update matched job statuses.

    Never sends replies and never marks Sent messages as delivered.
    """
    from db import init_db, record_gmail_event

    init_db(settings.db_path)
    with get_conn(settings.db_path) as conn:
        jobs = [dict(r) for r in conn.execute("SELECT id, company, role, hr_email, company_domain, status FROM jobs").fetchall()]
        prior_thread_map: dict[str, int] = {}
        for er in conn.execute("SELECT message_id, thread_id, job_id FROM gmail_events WHERE job_id IS NOT NULL").fetchall():
            for raw_id in (er["message_id"], er["thread_id"]):
                if raw_id:
                    for tok in re.findall(r"<[^>]+>", str(raw_id)) or [str(raw_id).strip()]:
                        prior_thread_map[tok] = int(er["job_id"])

    summary = {"processed": 0, "inserted": 0, "duplicates": 0, "matched": 0, "updated_status": 0}
    status_map = {
        "BOUNCED": "BOUNCED",
        "INTERVIEW": "INTERVIEW",
        "REJECTED": "REJECTED",
        "RECRUITER_REPLIED": "REPLIED",
    }

    for m in messages:
        summary["processed"] += 1
        sender = str(m.get("sender") or "")
        subject = str(m.get("subject") or "")
        body = str(m.get("body") or "")
        msg_id = str(m.get("message_id") or "")
        thread_id = str(m.get("thread_id") or "")
        received_at = str(m.get("date") or "")
        is_sent = bool(m.get("is_sent_folder", False))

        event_type = classify_gmail_event(sender=sender, subject=subject, body=body, is_sent_folder=is_sent)
        job_id, matched_by = match_event_to_job(
            jobs,
            sender=sender,
            subject=subject,
            body=body,
            thread_id=thread_id,
            prior_thread_map=prior_thread_map,
        )
        if job_id is not None:
            summary["matched"] += 1

        if not apply_changes:
            continue

        inserted = record_gmail_event(
            settings.db_path,
            message_id=msg_id,
            thread_id=thread_id,
            job_id=job_id,
            event_type=event_type,
            sender=sender,
            subject=subject,
            matched_by=matched_by,
            received_at=received_at,
        )
        if inserted:
            summary["inserted"] += 1
        else:
            summary["duplicates"] += 1
            continue

        new_status = status_map.get(event_type)
        if job_id is not None and new_status:
            from followup_scheduler import cancel_pending_follow_ups

            update_job(
                settings.db_path,
                job_id,
                status=new_status,
                qa_notes=f"Gmail event ({event_type}, matched by {matched_by}): {subject[:80]}",
            )
            cancel_pending_follow_ups(settings.db_path, job_id, reason=f"Gmail event: {event_type}")
            summary["updated_status"] += 1

    return summary


def sync_legacy_gmail_applied_leads(
    settings,
    *,
    found: list[dict[str, str]],
    apply_changes: bool = False,
) -> int:
    """Record legacy Gmail-detected application leads without fabricating applied_at or confirmed provenance."""
    if not apply_changes or not found:
        return 0
    from db import init_db, record_application_event

    init_db(settings.db_path)
    with get_conn(settings.db_path) as conn:
        existing_applied_norm = {
            _norm_company(r["company"])
            for r in conn.execute(
                "SELECT company FROM jobs WHERE status IN ('APPLIED_EMAIL', 'APPLIED_FORM', 'REPLIED', 'INTERVIEW') AND company != ''"
            ).fetchall()
        }

    inserted = 0
    for item in found:
        if item.get("kind") != "APPLIED":
            continue
        company = str(item.get("company") or "")
        norm = _norm_company(company)
        if norm and norm in existing_applied_norm:
            continue
        url = str(item.get("url") or "")
        platform = str(item.get("platform") or "")
        subject = str(item.get("subject") or "")
        role = str(item.get("role") or "Mobile / Flutter Developer")
        is_new = insert_job_if_new(
            settings.db_path,
            url=url,
            company=company,
            role=role,
            source=f"gmail_sync_{platform}",
        )
        if is_new:
            with get_conn(settings.db_path) as conn:
                row = conn.execute("SELECT id FROM jobs WHERE url = ?", (url,)).fetchone()
            if row:
                jid = int(row["id"])
                update_job(
                    settings.db_path,
                    jid,
                    status="APPLIED_FORM",
                    qa_notes=f"[LEGACY_UNVERIFIED] Auto-synced from Gmail ({platform}): {subject[:100]}",
                )
                record_application_event(
                    settings.db_path,
                    job_id=jid,
                    event_type="LEGACY_STATUS_UNVERIFIED",
                    channel="FORM",
                    target=url,
                    applied_at=None,
                    evidence=f"gmail_sync_legacy:{platform}",
                )
            if norm:
                existing_applied_norm.add(norm)
            inserted += 1
    return inserted


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Read-only Gmail IMAP sync for job application confirmations across all platforms."
    )
    parser.add_argument("--days", type=int, default=90, help="Look back N days (default: 90).")
    parser.add_argument("--max", type=int, default=250, help="Max recent messages to scan (default: 250).")
    parser.add_argument("--apply", action="store_true", help="Write new matches into state.db and refresh dashboard.html.")
    args = parser.parse_args(argv)

    settings = get_settings()
    if not settings.gmail_address or not settings.gmail_app_password:
        raise SystemExit("GMAIL_ADDRESS / GMAIL_APP_PASSWORD missing in auto_apply/.env")

    since_date = (datetime.now() - timedelta(days=args.days)).strftime("%d-%b-%Y")
    print(f"Scanning Gmail INBOX (read-only) since {since_date} via server-side search...")

    # Fast server-side search avoids downloading unrelated emails
    search_terms = ["application", "applied", "interview", "shortlisted", "unfortunately", "regret"]
    matched_ids: set[bytes] = set()
    found: list[dict[str, str]] = []
    parsed_events: list[dict[str, object]] = []
    with imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=25) as imap:
        imap.login(settings.gmail_address, settings.gmail_app_password)
        imap.select("INBOX", readonly=True)
        for term in search_terms:
            st, data = imap.search(None, "SINCE", since_date, "SUBJECT", term)
            if st == "OK" and data and data[0]:
                matched_ids.update(data[0].split())
        if not matched_ids:
            print("No application/interview/rejection emails found in date window.")
            return
        ids = sorted(matched_ids, key=lambda x: int(x))[-args.max :]
        print(f"Checking {len(ids)} candidate message(s)...")
        for mid in reversed(ids):
            fst, msg_data = imap.fetch(mid, "(RFC822)")
            if fst != "OK" or not msg_data or not msg_data[0]:
                continue
            raw = msg_data[0][1]
            if not isinstance(raw, (bytes, bytearray)):
                continue
            msg = email.message_from_bytes(raw)
            sender = _decode(msg.get("From"))
            subject = _decode(msg.get("Subject"))
            date_hdr = _decode(msg.get("Date"))
            msg_id = _decode(msg.get("Message-ID")) or f"{sender}|{subject}|{date_hdr}"
            thread_id = _decode(msg.get("In-Reply-To")) or _decode(msg.get("References")) or ""
            body = _body_text(msg)

            parsed_events.append(
                {
                    "message_id": msg_id,
                    "thread_id": thread_id,
                    "sender": sender,
                    "subject": subject,
                    "body": body,
                    "date": date_hdr,
                    "is_sent_folder": False,
                }
            )

            platform = _detect_platform(sender)
            if not platform:
                continue
            kind = _classify(subject, body)
            if not kind:
                continue

            company, role = _extract_meta(subject, body)
            key_hash = hashlib.sha1(msg_id.encode("utf-8", errors="ignore")).hexdigest()[:12]
            found.append(
                {
                    "platform": platform,
                    "kind": kind,
                    "company": company,
                    "role": role,
                    "subject": subject,
                    "date": date_hdr,
                    "url": f"gmail://sync/{platform}/{key_hash}",
                }
            )

    event_summary = sync_gmail_events(settings, messages=parsed_events, apply_changes=args.apply)
    print(f"\nGmail event sync summary (apply={args.apply}): {event_summary}")

    print(f"\nMatched {len(found)} job-platform email(s):")
    for item in found:
        print(f"  [{item['kind']:9s}] {item['platform']:12s} | {item['company'] or '(unknown)':28s} | {item['subject'][:65]}")

    if not args.apply:
        print("\nDry-run complete. Re-run with --apply to save new legacy-unverified APPLIED entries into state.db and refresh dashboard.html.")
        return

    inserted = sync_legacy_gmail_applied_leads(settings, found=found, apply_changes=True)

    dashboard_path = settings.exports_dir / "dashboard.html"
    generate_dashboard(settings.db_path, dashboard_path, settings.proofs_dir)
    print(f"\nSaved {inserted} new applied job(s) to state.db and refreshed {dashboard_path}")


if __name__ == "__main__":
    main()
