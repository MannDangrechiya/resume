from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright
import httpx

from ats_adapters import detect_adapter, detect_text_barriers, is_confirmed_submission
from config import Settings
from discover import is_non_application_url
from email_verifier import pick_verified_recruitment_email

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
NON_SUBMIT_CONTROL_RE = re.compile(
    r"(filter|search|cookie|accept|subscribe)",
    re.IGNORECASE,
)


@dataclass
class FormResult:
    status: str  # APPLIED_FORM, NEEDS_CAPTCHA, SKIPPED, ERROR, FALLBACK_EMAIL
    proof_path: str = ""
    error: str = ""
    error_code: str = ""
    fallback_email: str = ""


def _extract_verified_hr_email(html: str, source_url: str = "", db_path: Path | None = None) -> str:
    if not html:
        return ""
    verified = pick_verified_recruitment_email(html, source_url=source_url, db_path=db_path, check_mx=True)
    return verified.email if verified else ""


def _is_auth_wall(page: Page) -> bool:
    low_url = (page.url or "").lower()
    if any(k in low_url for k in ("/login", "/signin", "/sign-in", "/auth")):
        return True
    try:
        has_pw = page.locator("input[type='password']:visible").count() > 0
        has_apply_fields = (
            page.locator("input[type='file']").count() > 0
            or page.locator("textarea").count() > 0
        )
        return has_pw and not has_apply_fields
    except Exception as exc:
        logger.debug("ERR_AUTH_CHECK: %s", exc)
        return False


def _find_valid_submit_button(page: Page) -> Locator | None:
    """Return the first visible, enabled submit button not matching filter/search/cookie controls."""
    candidates = page.locator(
        "button[type='submit'], input[type='submit'], button:has-text('Apply'), button:has-text('Submit')"
    )
    count = candidates.count()
    for i in range(count):
        loc = candidates.nth(i)
        try:
            if not (loc.is_visible() and loc.is_enabled()):
                continue
            meta = " ".join(
                [
                    loc.inner_text() or "",
                    loc.get_attribute("value") or "",
                    loc.get_attribute("id") or "",
                    loc.get_attribute("name") or "",
                    loc.get_attribute("aria-label") or "",
                ]
            )
            if NON_SUBMIT_CONTROL_RE.search(meta):
                continue
            return loc
        except Exception as exc:
            logger.debug("ERR_SUBMIT_INSPECT: %s", exc)
            continue
    return None


def _has_captcha(page: Page) -> bool:
    for sel in CAPTCHA_SELECTORS:
        try:
            if page.locator(sel).count() > 0:
                return True
        except Exception as exc:
            logger.debug("ERR_CAPTCHA_CHECK: %s", exc)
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
        except Exception as exc:
            logger.debug("ERR_FIELD_FILL (%s): %s", sel, exc)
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
    blocked_reason = is_non_application_url(url)
    if blocked_reason:
        return FormResult(status="SKIPPED", error_code="ERR_NO_FORM", error=f"ERR_NO_FORM: {blocked_reason}")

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
            page_html = page.content()

            if _has_captcha(page):
                page.screenshot(path=str(proof_file), full_page=True)
                logger.warning("CAPTCHA detected on %s (saved %s)", url, proof_file)
                return FormResult(
                    status="NEEDS_CAPTCHA",
                    proof_path=str(proof_file),
                    error_code="ERR_CAPTCHA",
                    error="ERR_CAPTCHA: CAPTCHA detected",
                )

            if _is_auth_wall(page):
                page.screenshot(path=str(proof_file), full_page=True)
                fb_email = _extract_verified_hr_email(page_html, source_url=page.url or url, db_path=settings.db_path)
                if fb_email:
                    return FormResult(
                        status="FALLBACK_EMAIL",
                        proof_path=str(proof_file),
                        error_code="ERR_AUTH_WALL",
                        fallback_email=fb_email,
                        error=f"ERR_AUTH_WALL: login required -> fallback to {fb_email}",
                    )
                return FormResult(
                    status="SKIPPED",
                    proof_path=str(proof_file),
                    error_code="ERR_AUTH_WALL",
                    error="ERR_AUTH_WALL: login/auth wall detected without HR email",
                )

            barriers = detect_text_barriers(page.inner_text("body")[:12000])
            if barriers.blocked:
                page.screenshot(path=str(proof_file), full_page=True)
                return FormResult(
                    status="MANUAL_REVIEW",
                    proof_path=str(proof_file),
                    error_code=f"ERR_{barriers.barrier_type}",
                    error=f"ERR_{barriers.barrier_type}: {'; '.join(barriers.reasons)}",
                )

            _adapter = detect_adapter(page.url or url)
            filled_count = 0
            for ok in (
                _fill_first(page, ["input[name*='name' i]", "input[id*='name' i]", "input[placeholder*='name' i]"], settings.applicant_name),
                _fill_first(page, ["input[type='email']", "input[name*='email' i]", "input[id*='email' i]"], settings.applicant_email),
                _fill_first(page, ["input[type='tel']", "input[name*='phone' i]", "input[id*='phone' i]"], settings.applicant_phone),
                _fill_first(page, ["input[name*='experience' i]", "input[id*='experience' i]"], settings.experience_years),
                _fill_first(page, ["input[name*='notice' i]", "input[id*='notice' i]"], settings.notice_period),
                _fill_first(page, ["input[name*='location' i]", "input[name*='city' i]"], "Gandhinagar / Ahmedabad"),
                _fill_first(page, ["input[name*='linkedin' i]", "input[placeholder*='linkedin' i]"], settings.linkedin_url),
                _fill_first(page, ["input[name*='github' i]", "input[placeholder*='github' i]"], settings.github_url),
                _fill_first(page, ["input[name*='portfolio' i]", "input[name*='website' i]"], settings.portfolio_url),
                _fill_first(page, ["textarea", "textarea[name*='message' i]", "textarea[name*='cover' i]"], message),
            ):
                if ok:
                    filled_count += 1

            if settings.resume_pdf_path.exists():
                file_inputs = page.locator("input[type='file']")
                if file_inputs.count() > 0:
                    file_inputs.first.set_input_files(str(settings.resume_pdf_path))
                    page.wait_for_timeout(500)
                    filled_count += 1

            has_real_input = any(
                page.locator(sel).count() > 0
                for sel in ("input[type='file']", "textarea", "input[type='email']")
            )
            submit_btn = _find_valid_submit_button(page) if (has_real_input and filled_count >= 2) else None
            if not has_real_input or filled_count < 2 or submit_btn is None:
                page.screenshot(path=str(proof_file), full_page=True)
                reason = (
                    "No real application form inputs (file/textarea/email) found on page"
                    if (not has_real_input or filled_count < 2)
                    else "No visible, enabled application submit button found"
                )
                fb_email = _extract_verified_hr_email(page_html, source_url=page.url or url, db_path=settings.db_path)
                if fb_email:
                    return FormResult(
                        status="FALLBACK_EMAIL",
                        proof_path=str(proof_file),
                        error_code="ERR_NO_FORM",
                        fallback_email=fb_email,
                        error=f"ERR_NO_FORM: {reason} -> fallback to {fb_email}",
                    )
                return FormResult(
                    status="SKIPPED",
                    proof_path=str(proof_file),
                    error_code="ERR_NO_FORM",
                    error=f"ERR_NO_FORM: {reason}",
                )

            if dry_run or not settings.auto_submit_forms:
                page.screenshot(path=str(proof_file), full_page=True)
                logger.info("[DRY-RUN] Form pre-filled for %s (saved %s)", url, proof_file)
                return FormResult(status="APPLIED_FORM", proof_path=str(proof_file))

            url_before = page.url
            submit_btn.click(timeout=10000)
            page.wait_for_timeout(3000)
            page.screenshot(path=str(proof_file), full_page=True)

            body_text = page.inner_text("body")
            if is_confirmed_submission(url_before, page.url, body_text, CONFIRMATION_RE):
                logger.info("Form submitted & confirmed for %s", url)
                return FormResult(status="APPLIED_FORM", proof_path=str(proof_file))

            return FormResult(
                status="SKIPPED",
                proof_path=str(proof_file),
                error_code="ERR_NO_FORM",
                error="ERR_NO_FORM: Submit clicked but no confirmation text or URL change detected",
            )
        except PlaywrightTimeoutError as exc:
            logger.warning("ERR_TIMEOUT on %s: %s", url, exc)
            return FormResult(status="SKIPPED", error_code="ERR_TIMEOUT", error=f"ERR_TIMEOUT: {exc}")
        except Exception as exc:
            msg = str(exc)
            if "ERR_HTTP2" in msg:
                try:
                    resp = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=6.0, follow_redirects=True)
                    fb_email = (
                        _extract_verified_hr_email(resp.text, source_url=str(resp.url), db_path=settings.db_path)
                        if resp.status_code < 400
                        else ""
                    )
                    if fb_email:
                        return FormResult(
                            status="FALLBACK_EMAIL",
                            error_code="ERR_HTTP2",
                            fallback_email=fb_email,
                            error=f"ERR_HTTP2: fallback to {fb_email}",
                        )
                except Exception as http_exc:
                    logger.debug("ERR_HTTP2 fallback probe failed on %s: %s", url, http_exc)
                return FormResult(status="SKIPPED", error_code="ERR_HTTP2", error=f"ERR_HTTP2: {msg}")
            logger.error("Form apply error on %s: %s", url, exc)
            return FormResult(status="ERROR", error=msg)
        finally:
            browser.close()
