from __future__ import annotations

import email
import html
import imaplib
import logging
import random
import re
import smtplib
import time
from datetime import datetime, timedelta
from email import encoders
from email.message import EmailMessage
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from config import Settings
from db import get_conn, is_domain_in_cooldown, mark_email_invalid, update_job
from email_verifier import CLASS_VERIFIED_RECRUITING, verify_email

logger = logging.getLogger(__name__)

BOUNCE_MARKER_RE = re.compile(
    r"(mail delivery subsystem|mailer-daemon|postmaster|delivery status notification|"
    r"undeliverable|550[\s-]+\d\.\d\.\d|554[\s-]+\d\.\d\.\d|550\s+no\s+such\s+user|"
    r"user unknown|address not found|does not exist|nxdomain|servfail)",
    re.IGNORECASE,
)
DSN_RECIPIENT_RE = re.compile(
    r"(?:Final-Recipient|Original-Recipient)\s*:\s*(?:rfc822\s*;\s*)?([^\s;<>]+@[^\s;<>]+)",
    re.IGNORECASE,
)
EMAIL_IN_TEXT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_RE = re.compile(r"(https?://[^\s<>,;)]+)")


def _linkify_escaped(text: str) -> str:
    """Escape HTML and convert bare http(s) URLs into clean clickable links."""
    escaped = html.escape(text)
    return URL_RE.sub(lambda m: f'<a href="{m.group(1)}">{m.group(1)}</a>', escaped)


def format_email_body_html(body: str) -> str:
    """Convert structured plain-text cold email body into minimal semantic HTML."""
    normalized = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return "<html><body></body></html>"

    lines = normalized.split("\n")
    parts: list[str] = []
    para_lines: list[str] = []
    bullet_lines: list[str] = []

    def flush_para() -> None:
        if para_lines:
            joined = "<br>\n".join(_linkify_escaped(line) for line in para_lines)
            parts.append(f"<p>{joined}</p>")
            para_lines.clear()

    def flush_bullets() -> None:
        if bullet_lines:
            items = "\n".join(f"  <li>{_linkify_escaped(item)}</li>" for item in bullet_lines)
            parts.append(f"<ul>\n{items}\n</ul>")
            bullet_lines.clear()

    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            flush_para()
            flush_bullets()
            continue
        if re.match(r"^[-*•]\s+", stripped):
            flush_para()
            bullet_lines.append(re.sub(r"^[-*•]\s+", "", stripped))
        else:
            flush_bullets()
            para_lines.append(stripped)

    flush_para()
    flush_bullets()

    content = "\n".join(parts)
    return (
        "<!DOCTYPE html>\n"
        "<html>\n"
        '<body style="font-family: Arial, sans-serif; font-size: 14px; line-height: 1.5; color: #222;">\n'
        f"{content}\n"
        "</body>\n"
        "</html>"
    )


def send_cold_email(
    settings: Settings,
    *,
    to_email: str,
    subject: str,
    body: str,
    source_url: str = "",
    evidence: str = "",
    check_mx: bool = True,
    dry_run: bool = False,
    manual_verified: bool = False,
) -> bool:
    verification = verify_email(
        to_email,
        source_url=source_url,
        evidence=evidence,
        db_path=settings.db_path,
        check_mx=check_mx,
        manual_verified=manual_verified,
    )
    if verification.classification != CLASS_VERIFIED_RECRUITING or not verification.send_allowed:
        raise RuntimeError(
            f"ERR_EMAIL_VERIFICATION_BLOCKED ({verification.classification}, mx={verification.mx_status}): "
            f"{verification.error or verification.email}"
        )
    target_email = verification.email
    if is_domain_in_cooldown(settings.db_path, hr_email=target_email, days=30):
        raise RuntimeError(f"ERR_COOLDOWN: 30-day send cooldown active for {target_email}")

    pdf = settings.resume_pdf_path
    if not pdf.exists() or pdf.stat().st_size == 0 or pdf.suffix.lower() != ".pdf":
        raise FileNotFoundError(f"Verified Resume PDF not found or invalid: {pdf}")

    plain_body = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()

    if dry_run:
        logger.info("[DRY-RUN] Would send MIME email to %s | Subject: %s", target_email, subject)
        return True

    if not settings.gmail_address or not settings.gmail_app_password:
        raise ValueError("GMAIL_ADDRESS and GMAIL_APP_PASSWORD must be set in .env")

    msg = MIMEMultipart("mixed")
    msg["From"] = f"{settings.applicant_name} <{settings.gmail_address}>"
    msg["To"] = target_email
    msg["Subject"] = subject

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain_body, "plain", "utf-8"))
    alt.attach(MIMEText(format_email_body_html(plain_body), "html", "utf-8"))
    msg.attach(alt)

    pdf_bytes = settings.resume_pdf_path.read_bytes()
    pdf_part = MIMEBase("application", "pdf")
    pdf_part.set_payload(pdf_bytes)
    encoders.encode_base64(pdf_part)
    pdf_part.add_header("Content-Disposition", "attachment", filename=settings.resume_pdf_path.name)
    msg.attach(pdf_part)

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(settings.gmail_address, settings.gmail_app_password)
            smtp.send_message(msg)
    except smtplib.SMTPException as exc:
        raise RuntimeError(f"ERR_SMTP: {exc}") from exc

    delay = random.randint(20, 45)
    logger.info("Sent email to %s. Sleeping %ds before next action.", to_email, delay)
    time.sleep(delay)
    return True


def send_summary_email(
    settings: Settings,
    *,
    subject: str,
    body: str,
    dashboard_path: Path | None = None,
) -> bool:
    """Send the daily run summary report to the user's own Gmail, attaching dashboard.html if available."""
    if not settings.gmail_address or not settings.gmail_app_password:
        logger.warning("Skipping summary email: Gmail credentials not set.")
        return False

    msg = EmailMessage()
    msg["From"] = f"Auto-Apply Bot <{settings.gmail_address}>"
    msg["To"] = settings.gmail_address
    msg["Subject"] = subject
    msg.set_content(body)

    attach_path = dashboard_path or (settings.exports_dir / "dashboard.html")
    if attach_path.exists() and attach_path.stat().st_size > 0:
        msg.add_attachment(
            attach_path.read_bytes(),
            maintype="text",
            subtype="html",
            filename=attach_path.name,
        )

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(settings.gmail_address, settings.gmail_app_password)
            smtp.send_message(msg)
    except smtplib.SMTPException as exc:
        raise RuntimeError(f"ERR_SMTP: {exc}") from exc

    logger.info("Sent daily summary email to %s (dashboard attached: %s).", settings.gmail_address, attach_path.exists())
    return True


def _extract_bounce_recipients(parsed: email.message.Message) -> tuple[str, list[str]]:
    """Extract (blob_text, failed_recipients) from a parsed bounce/DSN email."""
    subj = str(parsed.get("Subject", ""))
    frm = str(parsed.get("From", ""))
    parts: list[str] = [subj, frm]
    dsn_recipients: list[str] = []

    for part in parsed.walk():
        ctype = part.get_content_type()
        if ctype in ("text/plain", "message/delivery-status", "text/rfc822-headers"):
            payload = part.get_payload(decode=True)
            decoded = ""
            if payload:
                decoded = payload.decode("utf-8", errors="ignore")
            else:
                # message/delivery-status may contain sub-messages
                raw_payload = part.get_payload()
                if isinstance(raw_payload, list):
                    decoded = "\n".join(str(p) for p in raw_payload)
                elif isinstance(raw_payload, str):
                    decoded = raw_payload
            if decoded:
                parts.append(decoded)
                if ctype == "message/delivery-status":
                    dsn_recipients.extend(m.strip().lower() for m in DSN_RECIPIENT_RE.findall(decoded))

    blob = "\n".join(parts)
    if not dsn_recipients:
        dsn_recipients.extend(m.strip().lower() for m in DSN_RECIPIENT_RE.findall(blob))
    candidates = dsn_recipients if dsn_recipients else [m.strip().lower() for m in EMAIL_IN_TEXT_RE.findall(blob)]
    deduped = list(dict.fromkeys(candidates))
    return blob, deduped


def check_bounces(
    settings: Settings,
    *,
    days: int = 30,
    max_messages: int = 200,
) -> list[dict[str, str]]:
    """Read-only server-side IMAP check for DSN/bounce notifications matching APPLIED_EMAIL/BOUNCED jobs."""
    if not settings.gmail_address or not settings.gmail_app_password or not settings.db_path.exists():
        return []

    with get_conn(settings.db_path) as conn:
        sent_rows = conn.execute(
            "SELECT id, hr_email, status FROM jobs WHERE status IN ('APPLIED_EMAIL', 'BOUNCED') AND hr_email != ''"
        ).fetchall()
    sent_map: dict[str, list[tuple[int, str]]] = {}
    for r in sent_rows:
        key = r["hr_email"].strip().lower()
        sent_map.setdefault(key, []).append((int(r["id"]), str(r["status"])))
    if not sent_map:
        return []

    since_date = (datetime.now() - timedelta(days=max(1, days))).strftime("%d-%b-%Y")
    search_queries = [
        ("SINCE", since_date, "FROM", "mailer-daemon"),
        ("SINCE", since_date, "FROM", "postmaster"),
        ("SINCE", since_date, "SUBJECT", '"Delivery Status"'),
        ("SINCE", since_date, "SUBJECT", "Undeliverable"),
        ("SINCE", since_date, "SUBJECT", '"Mail Delivery"'),
    ]

    bounces: list[dict[str, str]] = []
    seen_bounce_ids: set[int] = set()
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=25) as imap:
            imap.login(settings.gmail_address, settings.gmail_app_password)
            imap.select("INBOX", readonly=True)

            matched_ids: set[bytes] = set()
            for criteria in search_queries:
                st, data = imap.search(None, *criteria)
                if st == "OK" and data and data[0]:
                    matched_ids.update(data[0].split())

            if not matched_ids:
                return []

            msg_ids = sorted(matched_ids, key=lambda x: int(x))[-max_messages:]
            for mid in reversed(msg_ids):
                st, msg_data = imap.fetch(mid, "(RFC822)")
                if st != "OK" or not msg_data or not msg_data[0]:
                    continue
                raw = msg_data[0][1]
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                parsed = email.message_from_bytes(raw)
                subj = str(parsed.get("Subject", ""))
                date_hdr = str(parsed.get("Date", ""))
                blob, recipients = _extract_bounce_recipients(parsed)
                if not BOUNCE_MARKER_RE.search(blob):
                    continue
                for low in recipients:
                    if low not in sent_map:
                        continue
                    reason = f"Bounce detected in inbox ({subj[:60]})"
                    if date_hdr:
                        reason = f"{reason} [{date_hdr[:25]}]"
                    domain = low.split("@")[-1]
                    mark_email_invalid(settings.db_path, low, domain=domain, reason=reason)
                    for job_id, prev_status in sent_map[low]:
                        if job_id in seen_bounce_ids:
                            continue
                        seen_bounce_ids.add(job_id)
                        if prev_status != "BOUNCED":
                            from followup_scheduler import cancel_pending_follow_ups

                            update_job(
                                settings.db_path,
                                job_id,
                                status="BOUNCED",
                                error=f"BOUNCE: {reason}",
                                email_confidence="BOUNCED",
                                email_send_allowed=False,
                                email_verify_error=reason,
                            )
                            cancel_pending_follow_ups(settings.db_path, job_id, reason=f"Bounce detected: {reason[:60]}")
                            bounces.append({"email": low, "reason": reason, "job_id": str(job_id)})
    except Exception as exc:
        logger.warning("IMAP bounce check skipped/failed: %s", exc)
    return bounces
