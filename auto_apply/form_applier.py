from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from config import Settings

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

CAPTCHA_SELECTORS = [
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "iframe[src*='challenges.cloudflare.com']",
    ".g-recaptcha",
    ".h-captcha",
    ".cf-turnstile",
    "[data-sitekey]",
]

CONFIRMATION_RE = re.compile(
    r"(thank you|application submitted|successfully submitted|we have received|thanks for applying)",
    re.IGNORECASE,
)


@dataclass
class FormResult:
    status: str  # APPLIED_FORM, NEEDS_CAPTCHA, SKIPPED, ERROR
    proof_path: str = ""
    error: str = ""


def _has_captcha(page: Page) -> bool:
    for sel in CAPTCHA_SELECTORS:
        try:
            if page.locator(sel).count() > 0:
                return True
        except Exception:
            continue
    return False


def _fill_first(page: Page, selectors: list[str], value: str) -> bool:
    if not value:
        return False
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                loc.fill(value)
                page.wait_for_timeout(200)
                return True
        except Exception:
            continue
    return False


def apply_via_form(
    settings: Settings,
    *,
    job_id: int,
    url: str,
    message: str,
    dry_run: bool = False,
) -> FormResult:
    settings.proofs_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    proof_file = settings.proofs_dir / f"job_{job_id}_{ts}.png"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
        )
        page = context.new_page()

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)

            if _has_captcha(page):
                page.screenshot(path=str(proof_file), full_page=True)
                logger.warning("CAPTCHA detected on %s (saved %s)", url, proof_file)
                return FormResult(status="NEEDS_CAPTCHA", proof_path=str(proof_file))

            _fill_first(page, ["input[name*='name' i]", "input[id*='name' i]", "input[placeholder*='name' i]"], settings.applicant_name)
            _fill_first(page, ["input[type='email']", "input[name*='email' i]", "input[id*='email' i]"], settings.applicant_email)
            _fill_first(page, ["input[type='tel']", "input[name*='phone' i]", "input[id*='phone' i]"], settings.applicant_phone)
            _fill_first(page, ["input[name*='experience' i]", "input[id*='experience' i]"], settings.experience_years)
            _fill_first(page, ["input[name*='notice' i]", "input[id*='notice' i]"], settings.notice_period)
            _fill_first(page, ["input[name*='location' i]", "input[name*='city' i]"], "Gandhinagar / Ahmedabad")
            _fill_first(page, ["input[name*='linkedin' i]", "input[placeholder*='linkedin' i]"], settings.linkedin_url)
            _fill_first(page, ["input[name*='github' i]", "input[placeholder*='github' i]"], settings.github_url)
            _fill_first(page, ["input[name*='portfolio' i]", "input[name*='website' i]"], settings.portfolio_url)
            _fill_first(page, ["textarea", "textarea[name*='message' i]", "textarea[name*='cover' i]"], message)

            if settings.resume_pdf_path.exists():
                file_inputs = page.locator("input[type='file']")
                if file_inputs.count() > 0:
                    file_inputs.first.set_input_files(str(settings.resume_pdf_path))
                    page.wait_for_timeout(500)

            if dry_run or not settings.auto_submit_forms:
                page.screenshot(path=str(proof_file), full_page=True)
                logger.info("[DRY-RUN] Form pre-filled for %s (saved %s)", url, proof_file)
                return FormResult(status="APPLIED_FORM", proof_path=str(proof_file))

            submit_btn = page.locator(
                "button[type='submit'], input[type='submit'], button:has-text('Apply'), button:has-text('Submit')"
            ).first
            if submit_btn.count() == 0:
                page.screenshot(path=str(proof_file), full_page=True)
                return FormResult(status="SKIPPED", proof_path=str(proof_file), error="No submit button found")

            submit_btn.click()
            page.wait_for_timeout(3000)
            page.screenshot(path=str(proof_file), full_page=True)

            body_text = page.inner_text("body")
            if CONFIRMATION_RE.search(body_text):
                logger.info("Form submitted & confirmed for %s", url)
                return FormResult(status="APPLIED_FORM", proof_path=str(proof_file))

            return FormResult(
                status="APPLIED_FORM",
                proof_path=str(proof_file),
                error="Submitted; confirmation text not explicitly matched",
            )
        except Exception as exc:
            logger.error("Form apply error on %s: %s", url, exc)
            return FormResult(status="ERROR", error=str(exc))
        finally:
            browser.close()
