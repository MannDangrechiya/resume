from __future__ import annotations

import email
import html
import imaplib
import logging
import random
import re
import smtplib
import time
from email import encoders
from email.message import EmailMessage
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from config import Settings
from db import get_conn, is_blocked_email_domain, is_domain_in_cooldown, is_email_invalid, mark_email_invalid, update_job

logger = logging.getLogger(__name__)

BOUNCE_MARKER_RE = re.compile(
    r"(mail delivery subsystem|mailer-daemon|550\s+5\.1\.1|550-5\.1\.1|user unknown|address not found|does not exist)",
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
    dry_run: bool = False,
) -> bool:
    target_email = (to_email or "").strip()
    if not target_email or "@" not in target_email:
        raise ValueError(f"Invalid recipient email: {to_email}")
    if is_blocked_email_domain(target_email):
        raise RuntimeError(f"BLOCKED_PLACEHOLDER_DOMAIN: Refusing to email placeholder domain {target_email}")
    if is_email_invalid(settings.db_path, target_email):
        raise RuntimeError(f"ERR_INVALID_EMAIL: Recipient {target_email} is marked invalid/bounced")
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


def check_bounces(settings: Settings, max_messages: int = 25) -> list[dict[str, str]]:
    """Read-only IMAP check for bounce notifications matching prior APPLIED_EMAIL recipients."""
    if not settings.gmail_address or not settings.gmail_app_password or not settings.db_path.exists():
        return []

    with get_conn(settings.db_path) as conn:
        sent_rows = conn.execute(
            "SELECT id, hr_email FROM jobs WHERE status = 'APPLIED_EMAIL' AND hr_email != ''"
        ).fetchall()
    sent_map = {r["hr_email"].strip().lower(): int(r["id"]) for r in sent_rows}
    if not sent_map:
        return []

    bounces: list[dict[str, str]] = []
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=20) as imap:
            imap.login(settings.gmail_address, settings.gmail_app_password)
            imap.select("INBOX", readonly=True)
            status, data = imap.search(None, "ALL")
            if status != "OK" or not data or not data[0]:
                return []
            msg_ids = data[0].split()[-max_messages:]
            for mid in reversed(msg_ids):
                st, msg_data = imap.fetch(mid, "(RFC822)")
                if st != "OK" or not msg_data or not msg_data[0]:
                    continue
                raw = msg_data[0][1]
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                parsed = email.message_from_bytes(raw)
                subj = str(parsed.get("Subject", ""))
                frm = str(parsed.get("From", ""))
                parts: list[str] = [subj, frm]
                for part in parsed.walk():
                    ctype = part.get_content_type()
                    if ctype in ("text/plain", "message/delivery-status"):
                        payload = part.get_payload(decode=True)
                        if payload:
                            parts.append(payload.decode("utf-8", errors="ignore"))
                blob = "\n".join(parts)
                if not BOUNCE_MARKER_RE.search(blob):
                    continue
                for addr in EMAIL_IN_TEXT_RE.findall(blob):
                    low = addr.strip().lower()
                    if low in sent_map:
                        reason = f"Bounce detected in inbox ({subj[:60]})"
                        domain = low.split("@")[-1]
                        mark_email_invalid(settings.db_path, low, domain=domain, reason=reason)
                        update_job(settings.db_path, sent_map[low], error=f"BOUNCE: {reason}")
                        bounces.append({"email": low, "reason": reason, "job_id": str(sent_map[low])})
    except Exception as exc:
        logger.warning("IMAP bounce check skipped/failed: %s", exc)
    return bounces
