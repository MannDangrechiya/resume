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
from discovery_providers import detect_ats_from_url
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
                page.wait_for_timeout(150)
                return True
        except Exception as exc:
            logger.debug("ERR_FIELD_FILL (%s): %s", sel, exc)
            continue
    return False


def _fill_selects(page: Page, settings: Settings) -> int:
    """Fill visible <select> dropdowns for experience, notice period, or location when unambiguous."""
    filled = 0
    selects = page.locator("select")
    count = selects.count()
    for i in range(count):
        sel = selects.nth(i)
        try:
            if not (sel.is_visible() and sel.is_enabled()):
                continue
            meta = " ".join(
                filter(
                    None,
                    [sel.get_attribute("name"), sel.get_attribute("id"), sel.get_attribute("aria-label")],
                )
            ).lower()
            options = sel.locator("option")
            opt_count = options.count()
            chosen = ""
            for j in range(opt_count):
                o_val = options.nth(j).get_attribute("value") or ""
                o_txt = (options.nth(j).inner_text() or "").strip().lower()
                if not o_val and o_txt in ("", "select", "-- select --", "choose"):
                    continue
                if any(k in meta for k in ("experience", "exp", "years")) and any(
                    k in o_txt for k in ("0-1", "0 - 1", "fresher", "1 year", settings.experience_years.lower())
                ):
                    chosen = o_val or options.nth(j).inner_text().strip()
                    break
                if any(k in meta for k in ("notice", "join")) and any(
                    k in o_txt for k in ("immediate", "0 days", settings.notice_period.lower())
                ):
                    chosen = o_val or options.nth(j).inner_text().strip()
                    break
                if any(k in meta for k in ("location", "city", "country")) and any(
                    k in o_txt for k in ("ahmedabad", "gandhinagar", "gujarat", "india", "remote")
                ):
                    chosen = o_val or options.nth(j).inner_text().strip()
                    break
            if chosen:
                sel.select_option(chosen)
                filled += 1
        except Exception as exc:
            logger.debug("ERR_SELECT_FILL: %s", exc)
    return filled


def _handle_radios_and_checkboxes(page: Page, settings: Settings) -> int:
    """Safely handle non-legal checkboxes (e.g., privacy consent) and unambiguous radios."""
    checked = 0
    boxes = page.locator("input[type='checkbox']")
    for i in range(boxes.count()):
        cb = boxes.nth(i)
        try:
            if not (cb.is_visible() and cb.is_enabled()) or cb.is_checked():
                continue
            meta = " ".join(
                filter(None, [cb.get_attribute("name"), cb.get_attribute("id"), cb.get_attribute("aria-label")])
            ).lower()
            if any(k in meta for k in ("privacy", "policy", "terms", "consent", "acknowledge")):
                cb.check()
                checked += 1
        except Exception as exc:
            logger.debug("ERR_CHECKBOX: %s", exc)
    radios = page.locator("input[type='radio']")
    for i in range(radios.count()):
        rd = radios.nth(i)
        try:
            if not (rd.is_visible() and rd.is_enabled()):
                continue
            val = (rd.get_attribute("value") or "").strip().lower()
            meta = " ".join(filter(None, [rd.get_attribute("name"), rd.get_attribute("id")])).lower()
            if any(k in meta for k in ("location", "relocate")) and val in ("yes", "ahmedabad", "india", "remote"):
                rd.check()
                checked += 1
        except Exception as exc:
            logger.debug("ERR_RADIO: %s", exc)
    return checked


def _has_missing_required_fields(page: Page) -> list[str]:
    """Return identifiers of visible required fields that remain empty."""
    missing: list[str] = []
    req = page.locator("input[required], textarea[required], select[required], [aria-required='true']")
    for i in range(req.count()):
        loc = req.nth(i)
        try:
            if not loc.is_visible():
                continue
            tag = loc.evaluate("el => el.tagName.toLowerCase()")
            itype = (loc.get_attribute("type") or "").lower()
            if itype == "file":
                val = loc.evaluate("el => el.files ? el.files.length : 0")
                empty = val == 0
            elif itype in ("checkbox", "radio"):
                empty = not loc.is_checked()
            elif tag == "select":
                val = (loc.input_value() or "").strip()
                empty = not val
            else:
                val = (loc.input_value() or "").strip()
                empty = not val
            if empty:
                ident = loc.get_attribute("name") or loc.get_attribute("id") or f"field_{i}"
                missing.append(ident)
        except Exception:
            continue
    return missing


def _fill_current_step(
    page: Page,
    settings: Settings,
    message: str,
    adapter,
    *,
    cover_letter_path: Path | None = None,
) -> int:
    sels = adapter.field_selectors()
    parts = settings.applicant_name.split()
    first_name = parts[0] if parts else settings.applicant_name
    last_name = " ".join(parts[1:]) if len(parts) > 1 else ""

    filled_count = 0
    checks = [
        ("first_name" in sels, sels.get("first_name", []), first_name),
        ("last_name" in sels and bool(last_name), sels.get("last_name", []), last_name),
        (True, sels.get("name", []), settings.applicant_name),
        (True, sels.get("email", []), settings.applicant_email),
        (True, sels.get("phone", []), settings.applicant_phone),
        (True, ["input[name*='experience' i]", "input[id*='experience' i]"], settings.experience_years),
        (True, ["input[name*='notice' i]", "input[id*='notice' i]"], settings.notice_period),
        (True, ["input[name*='location' i]", "input[name*='city' i]"], "Gandhinagar / Ahmedabad"),
        (True, sels.get("linkedin", []), settings.linkedin_url),
        (True, sels.get("github", []), settings.github_url),
        (True, sels.get("portfolio", []), settings.portfolio_url),
        (True, sels.get("message", []), message),
    ]
    for enabled, sel_list, val in checks:
        if enabled and sel_list and _fill_first(page, sel_list, val):
            filled_count += 1

    filled_count += _fill_selects(page, settings)
    filled_count += _handle_radios_and_checkboxes(page, settings)

    if settings.resume_pdf_path.exists():
        file_inputs = page.locator("input[type='file']")
        cnt = file_inputs.count()
        if cnt > 0:
            try:
                file_inputs.first.set_input_files(str(settings.resume_pdf_path))
                page.wait_for_timeout(300)
                filled_count += 1
            except Exception as exc:
                logger.debug("ERR_RESUME_UPLOAD: %s", exc)
            if cnt > 1 and cover_letter_path and cover_letter_path.exists():
                try:
                    file_inputs.nth(1).set_input_files(str(cover_letter_path))
                    page.wait_for_timeout(200)
                    filled_count += 1
                except Exception as exc:
                    logger.debug("ERR_COVER_UPLOAD: %s", exc)
    return filled_count


def apply_via_form(
    settings: Settings,
    *,
    job_id: int,
    url: str,
    message: str,
    dry_run: bool = False,
    cover_letter_path: Path | None = None,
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
            ats_name, _slug = detect_ats_from_url(url)
            if ats_name in ("workday", "oracle"):
                return FormResult(
                    status="MANUAL_REVIEW",
                    error_code=f"ERR_UNSUPPORTED_ATS_{ats_name.upper()}",
                    error=f"Unsupported portal ({ats_name}) routed to MANUAL_REVIEW: {url}",
                )

            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1000)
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

            adapter = detect_adapter(page.url or url)
            filled_count = _fill_current_step(page, settings, message, adapter, cover_letter_path=cover_letter_path)

            # Multi-step navigation (up to 3 Next/Continue clicks) with barrier re-check on each step
            for _step in range(3):
                if _find_valid_submit_button(page) is not None:
                    break
                next_clicked = False
                for next_sel in adapter.field_selectors().get("next_step", []):
                    nxt = page.locator(next_sel).first
                    try:
                        if nxt.count() > 0 and nxt.is_visible() and nxt.is_enabled():
                            nxt.click(timeout=5000)
                            page.wait_for_timeout(600)
                            next_clicked = True
                            break
                    except Exception:
                        continue
                if not next_clicked:
                    break
                step_barriers = detect_text_barriers(page.inner_text("body")[:12000])
                if step_barriers.blocked:
                    page.screenshot(path=str(proof_file), full_page=True)
                    return FormResult(
                        status="MANUAL_REVIEW",
                        proof_path=str(proof_file),
                        error_code=f"ERR_{step_barriers.barrier_type}",
                        error=f"ERR_{step_barriers.barrier_type}: {'; '.join(step_barriers.reasons)}",
                    )
                filled_count += _fill_current_step(page, settings, message, adapter, cover_letter_path=cover_letter_path)

            missing_req = _has_missing_required_fields(page)
            if missing_req:
                page.screenshot(path=str(proof_file), full_page=True)
                return FormResult(
                    status="MANUAL_REVIEW",
                    proof_path=str(proof_file),
                    error_code="ERR_MISSING_REQUIRED",
                    error=f"ERR_MISSING_REQUIRED: Unfilled required fields: {', '.join(missing_req)}",
                )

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
