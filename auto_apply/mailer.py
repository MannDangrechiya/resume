from __future__ import annotations

import logging
import random
import smtplib
import time
from email.message import EmailMessage

from config import Settings

logger = logging.getLogger(__name__)


def send_cold_email(
    settings: Settings,
    *,
    to_email: str,
    subject: str,
    body: str,
    dry_run: bool = False,
) -> bool:
    if dry_run:
        logger.info("[DRY-RUN] Would send email to %s | Subject: %s", to_email, subject)
        return True

    if not settings.gmail_address or not settings.gmail_app_password:
        raise ValueError("GMAIL_ADDRESS and GMAIL_APP_PASSWORD must be set in .env")
    if not settings.resume_pdf_path.exists():
        raise FileNotFoundError(f"Resume PDF not found: {settings.resume_pdf_path}")

    msg = EmailMessage()
    msg["From"] = f"{settings.applicant_name} <{settings.gmail_address}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    pdf_bytes = settings.resume_pdf_path.read_bytes()
    msg.add_attachment(
        pdf_bytes,
        maintype="application",
        subtype="pdf",
        filename=settings.resume_pdf_path.name,
    )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(settings.gmail_address, settings.gmail_app_password)
        smtp.send_message(msg)

    delay = random.randint(20, 45)
    logger.info("Sent email to %s. Sleeping %ds before next action.", to_email, delay)
    time.sleep(delay)
    return True


def send_summary_email(
    settings: Settings,
    *,
    subject: str,
    body: str,
) -> bool:
    """Send the daily run summary report to the user's own Gmail."""
    if not settings.gmail_address or not settings.gmail_app_password:
        logger.warning("Skipping summary email: Gmail credentials not set.")
        return False

    msg = EmailMessage()
    msg["From"] = f"Auto-Apply Bot <{settings.gmail_address}>"
    msg["To"] = settings.gmail_address
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(settings.gmail_address, settings.gmail_app_password)
        smtp.send_message(msg)

    logger.info("Sent daily summary email to %s.", settings.gmail_address)
    return True
