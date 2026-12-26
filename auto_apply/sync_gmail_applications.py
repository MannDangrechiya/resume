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
]

APPLIED_RE = re.compile(
    r"(your application (was|has been) (sent|submitted|received)|thank you for applying|"
    r"thanks for applying|application (received|submitted|confirmation)|successfully applied|"
    r"you applied (to|for))",
    re.IGNORECASE,
)
INTERVIEW_RE = re.compile(
    r"(interview (invitation|invite|scheduled|request)|shortlisted|next round|assessment invite|"
    r"schedule (a|an|your) (call|interview))",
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
    if INTERVIEW_RE.search(blob):
        return "INTERVIEW"
    if REJECTED_RE.search(blob):
        return "REJECTED"
    if is_sent_folder:
        return "SENT"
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
) -> tuple[int | None, str]:
    """Match an email event to a job using email/domain and role/company signals."""
    s_low = (sender or "").lower()
    email_match = re.search(r"[a-z0-9._%+-]+@([a-z0-9.-]+\.[a-z]{2,})", s_low)
    sender_email = email_match.group(0) if email_match else ""
    sender_dom = email_match.group(1) if email_match else ""
    text_low = f"{subject} {body}".lower()

    # 1. Exact HR email match
    if sender_email:
        for j in jobs:
            if (j.get("hr_email") or "").strip().lower() == sender_email:
                return int(j["id"]), "exact_hr_email"

    # 2. Company domain match
    if sender_dom and sender_dom not in ("gmail.com", "googlemail.com", "outlook.com", "yahoo.com", "linkedin.com", "naukri.com"):
        for j in jobs:
            dom = (j.get("company_domain") or "").strip().lower()
            if dom and (dom == sender_dom or sender_dom.endswith(f".{dom}")):
                return int(j["id"]), "company_domain"

    # 3. Company name + role keyword match
    for j in jobs:
        comp = (j.get("company") or "").strip().lower()
        if comp and len(comp) >= 4 and comp in text_low:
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Read-only Gmail IMAP sync for job application confirmations across all platforms."
    )
    parser.add_argument("--days", type=int, default=90, help="Look back N days (default: 90).")
    parser.add_argument("--max", type=int, default=250, help="Max recent messages to scan (default: 250).")
    parser.add_argument("--apply", action="store_true", help="Write new matches into state.db and refresh dashboard.html.")
    args = parser.parse_args()

    settings = get_settings()
    if not settings.gmail_address or not settings.gmail_app_password:
        raise SystemExit("GMAIL_ADDRESS / GMAIL_APP_PASSWORD missing in auto_apply/.env")

    since_date = (datetime.now() - timedelta(days=args.days)).strftime("%d-%b-%Y")
    print(f"Scanning Gmail INBOX (read-only) since {since_date} via server-side search...")

    # Fast server-side search avoids downloading unrelated emails
    search_terms = ["application", "applied", "interview", "shortlisted", "unfortunately", "regret"]
    matched_ids: set[bytes] = set()
    found: list[dict[str, str]] = []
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

            platform = _detect_platform(sender)
            if not platform:
                continue
            body = _body_text(msg)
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

    print(f"\nMatched {len(found)} job-platform email(s):")
    for item in found:
        print(f"  [{item['kind']:9s}] {item['platform']:12s} | {item['company'] or '(unknown)':28s} | {item['subject'][:65]}")

    if not args.apply:
        print("\nDry-run complete. Re-run with --apply to save new APPLIED entries into state.db and refresh dashboard.html.")
        return

    with get_conn(settings.db_path) as conn:
        existing_applied_norm = {
            _norm_company(r["company"])
            for r in conn.execute(
                "SELECT company FROM jobs WHERE status IN ('APPLIED_EMAIL', 'APPLIED_FORM') AND company != ''"
            ).fetchall()
        }

    inserted = 0
    for item in found:
        if item["kind"] != "APPLIED":
            continue
        norm = _norm_company(item["company"])
        if norm and norm in existing_applied_norm:
            continue
        is_new = insert_job_if_new(
            settings.db_path,
            url=item["url"],
            company=item["company"],
            role=item["role"] or "Mobile / Flutter Developer",
            source=f"gmail_sync_{item['platform']}",
        )
        if is_new:
            with get_conn(settings.db_path) as conn:
                row = conn.execute("SELECT id FROM jobs WHERE url = ?", (item["url"],)).fetchone()
            if row:
                update_job(
                    settings.db_path,
                    int(row["id"]),
                    status="APPLIED_FORM",
                    qa_notes=f"Auto-synced from Gmail ({item['platform']}): {item['subject'][:100]}",
                )
            if norm:
                existing_applied_norm.add(norm)
            inserted += 1

    dashboard_path = settings.exports_dir / "dashboard.html"
    generate_dashboard(settings.db_path, dashboard_path, settings.proofs_dir)
    print(f"\nSaved {inserted} new applied job(s) to state.db and refreshed {dashboard_path}")


if __name__ == "__main__":
    main()
