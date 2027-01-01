from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
from typing import Any

import httpx
from bs4 import BeautifulSoup

from discovery_providers import (
    BaseDiscoveryProvider,
    DiscoveredVacancy,
    ProviderStats,
    _strip_html,
    build_http_client,
    detect_ats_from_url,
    fetch_with_retry,
)

logger = logging.getLogger(__name__)

DEFAULT_NAUKRI_QUERIES: list[tuple[str, str]] = [
    ("flutter developer", "ahmedabad"),
    ("flutter developer", "india"),
]


class NaukriProvider(BaseDiscoveryProvider):
    """Rate-limited Naukri job search provider with graceful anti-bot handling."""

    name = "naukri"
    _BASE_URL = "https://www.naukri.com"
    _ANTIBOT_MARKERS = ("captcha", "access denied", "cloudflare", "verify you are human", "robot check", "cf-turnstile", "g-recaptcha")
    _SPA_SHELL_MARKERS = ('id="root"', "id='root'", 'id="app"', "id='app'", "__initial_state__", "static.naukimg.com", "naukri-srp")
    _GENUINE_EMPTY_MARKERS = ("no jobs found", "0 jobs found", "no matching jobs", "didn't match any jobs", "did not match any jobs")

    def __init__(
        self,
        queries: list[tuple[str, str]] | None = None,
        *,
        rate_limit_sec: float = 5.0,
        timeout: float = 15.0,
        max_pages: int = 1,
    ) -> None:
        self.queries = list(queries) if queries is not None else list(DEFAULT_NAUKRI_QUERIES)
        self.rate_limit_sec = max(0.0, float(rate_limit_sec))
        self.timeout = timeout
        self.max_pages = max(1, int(max_pages))
        self._last_request_ts: float = 0.0

    def _wait_rate_limit(self) -> None:
        if self.rate_limit_sec <= 0:
            return
        if self._last_request_ts > 0:
            elapsed = time.monotonic() - self._last_request_ts
            remaining = self.rate_limit_sec - elapsed
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_ts = time.monotonic()

    @classmethod
    def _is_antibot_response(cls, status_code: int, body: str) -> bool:
        if status_code in (403, 406, 429):
            return True
        low = (body or "").lower()
        return any(marker in low for marker in cls._ANTIBOT_MARKERS) and "jobdetails" not in low and "jobposting" not in low

    @classmethod
    def _is_spa_shell(cls, html: str) -> bool:
        low = (html or "").lower()
        if not low:
            return True
        if any(m in low for m in cls._GENUINE_EMPTY_MARKERS):
            return False
        has_cards = any(tok in low for tok in ("jobtuple", "srp-jobtuple-wrapper", '"jobposting"', '"jobdetails"'))
        if has_cards:
            return False
        return any(m in low for m in cls._SPA_SHELL_MARKERS) or "<script" in low

    @classmethod
    def _is_genuine_empty(cls, html: str) -> bool:
        low = (html or "").lower()
        return any(m in low for m in cls._GENUINE_EMPTY_MARKERS)

    @staticmethod
    def parse_response(data: dict[str, Any], *, search_location: str = "") -> list[DiscoveredVacancy]:
        """Parse Naukri JSON search payload (`jobDetails`) into DiscoveredVacancy items."""
        out: list[DiscoveredVacancy] = []
        for j in data.get("jobDetails") or []:
            if not isinstance(j, dict):
                continue
            title = str(j.get("title") or "").strip()
            company = str(j.get("companyName") or "").strip()
            raw_url = str(j.get("jdURL") or j.get("staticUrl") or "").strip()
            if not title or not raw_url:
                continue
            listing_url = urllib.parse.urljoin("https://www.naukri.com/", raw_url)
            job_id = str(j.get("jobId") or "").strip()
            description = _strip_html(str(j.get("jobDescription") or ""))
            published_at = str(j.get("createdDate") or j.get("footerPlaceholderLabel") or "").strip()

            location = search_location
            salary_text = ""
            placeholders = j.get("placeholders") or []
            if isinstance(placeholders, list):
                for p in placeholders:
                    if not isinstance(p, dict):
                        continue
                    ptype = str(p.get("type") or "").lower()
                    label = str(p.get("label") or "").strip()
                    if ptype == "location" and label:
                        location = label
                    elif ptype == "salary" and label:
                        salary_text = label

            workplace_type = "remote" if "remote" in location.lower() else ("hybrid" if "hybrid" in location.lower() else "")
            ats_provider, _ = detect_ats_from_url(listing_url)
            out.append(
                DiscoveredVacancy(
                    company=company or "Unknown",
                    title=title,
                    source="naukri",
                    listing_url=listing_url,
                    application_url=listing_url,
                    ats_provider=ats_provider,
                    ats_job_id=job_id,
                    location=location,
                    workplace_type=workplace_type,
                    description=description,
                    published_at=published_at,
                    salary_text=salary_text,
                    is_open=True,
                    source_evidence="naukri_json",
                )
            )
        return out

    @classmethod
    def parse_html(cls, html: str, *, search_location: str = "") -> list[DiscoveredVacancy]:
        """Parse Naukri HTML (JSON-LD JobPosting or job cards) into DiscoveredVacancy items."""
        soup = BeautifulSoup(html or "", "html.parser")
        out: list[DiscoveredVacancy] = []
        seen_urls: set[str] = set()

        for script in soup.select('script[type="application/ld+json"]'):
            raw = (script.string or script.get_text() or "").strip()
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except Exception:
                continue
            items = payload if isinstance(payload, list) else [payload]
            for item in items:
                if not isinstance(item, dict) or item.get("@type") != "JobPosting":
                    continue
                title = str(item.get("title") or "").strip()
                org = item.get("hiringOrganization") or {}
                company = str(org.get("name") or "").strip() if isinstance(org, dict) else ""
                listing_url = str(item.get("url") or "").strip()
                if not title or not listing_url or listing_url in seen_urls:
                    continue
                seen_urls.add(listing_url)
                loc_obj = item.get("jobLocation") or {}
                loc = search_location
                if isinstance(loc_obj, dict):
                    addr = loc_obj.get("address") or {}
                    if isinstance(addr, dict):
                        parts = [str(addr.get(k) or "").strip() for k in ("addressLocality", "addressRegion", "addressCountry") if addr.get(k)]
                        if parts:
                            loc = ", ".join(parts)
                desc = _strip_html(str(item.get("description") or ""))
                wp = "remote" if ("remote" in loc.lower() or "TELECOMMUTE" in str(item.get("jobLocationType") or "")) else ""
                out.append(
                    DiscoveredVacancy(
                        company=company or "Unknown",
                        title=title,
                        source="naukri",
                        listing_url=listing_url,
                        application_url=listing_url,
                        location=loc,
                        workplace_type=wp,
                        description=desc,
                        published_at=str(item.get("datePosted") or "").strip()[:10],
                        is_open=True,
                        source_evidence="naukri_html_jsonld",
                    )
                )

        if out:
            return out

        for card in soup.select("article.jobTuple, div.srp-jobtuple-wrapper"):
            title_el = card.select_one("a.title")
            if not title_el:
                continue
            title = title_el.get_text(" ", strip=True)
            href = str(title_el.get("href") or "").strip()
            listing_url = urllib.parse.urljoin(cls._BASE_URL + "/", href) if href else ""
            if not title or not listing_url or listing_url in seen_urls:
                continue
            seen_urls.add(listing_url)
            comp_el = card.select_one("a.comp-name, a.subTitle")
            loc_el = card.select_one("span.locWdth, li.location span")
            desc_el = card.select_one("span.job-desc, div.job-description")
            company = comp_el.get_text(" ", strip=True) if comp_el else "Unknown"
            loc = loc_el.get_text(" ", strip=True) if loc_el else search_location
            desc = desc_el.get_text(" ", strip=True) if desc_el else ""
            out.append(
                DiscoveredVacancy(
                    company=company,
                    title=title,
                    source="naukri",
                    listing_url=listing_url,
                    application_url=listing_url,
                    location=loc,
                    workplace_type="remote" if "remote" in loc.lower() else "",
                    description=desc,
                    is_open=True,
                    source_evidence="naukri_html",
                )
            )
        return out

    @staticmethod
    def _build_search_url(role: str, location: str, page: int = 1) -> str:
        role_slug = re.sub(r"[^a-z0-9]+", "-", role.lower()).strip("-") or "jobs"
        loc_slug = re.sub(r"[^a-z0-9]+", "-", location.lower()).strip("-")
        path = f"{role_slug}-jobs-in-{loc_slug}" if loc_slug else f"{role_slug}-jobs"
        if page > 1:
            path = f"{path}-{page}"
        return f"https://www.naukri.com/{path}"

    def _fetch_html_playwright(self, url: str) -> str:
        """Render JS-heavy Naukri search page via headless Chromium when static HTML has no cards."""
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            logger.debug("Playwright unavailable for NaukriProvider: %s", exc)
            return ""
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    page = browser.new_page(
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                        )
                    )
                    page.goto(url, wait_until="domcontentloaded", timeout=int(self.timeout * 1000))
                    try:
                        page.wait_for_selector("article.jobTuple, div.srp-jobtuple-wrapper, a.title", timeout=6000)
                    except Exception:
                        pass
                    return page.content() or ""
                finally:
                    browser.close()
        except Exception as exc:
            logger.debug("NaukriProvider Playwright fallback failed on %s: %s", url, exc)
            return ""

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        owns_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        vacancies: list[DiscoveredVacancy] = []
        seen_urls: set[str] = set()
        try:
            for role, loc in self.queries:
                for page in range(1, self.max_pages + 1):
                    stats.companies_scanned += 1
                    url = self._build_search_url(role, loc, page=page)
                    self._wait_rate_limit()
                    try:
                        resp = fetch_with_retry(http, url, max_retries=0, use_cache=False)
                        if self._is_antibot_response(resp.status_code, resp.text):
                            logger.warning(
                                "NaukriProvider received anti-bot/rate-limit response (HTTP %d) on %s; returning cleanly.",
                                resp.status_code,
                                url,
                            )
                            stats.errors.append(f"HTTP {resp.status_code} anti-bot/rate-limit")
                            stats.outcome = "RATE_LIMITED" if resp.status_code == 429 else "BLOCKED"
                            stats.error_category = f"HTTP_{resp.status_code}_ANTIBOT"
                            stats.retryable = True
                            stats.query_records.append(
                                {
                                    "query_id": f"naukri_{stats.companies_scanned}",
                                    "role_term": role,
                                    "location_term": loc,
                                    "endpoint_url": url,
                                    "pages_requested": 1,
                                    "pages_fetched": 0,
                                    "outcome": stats.outcome,
                                    "error_category": stats.error_category,
                                    "retryable": True,
                                }
                            )
                            return [], stats
                        if resp.status_code != 200:
                            stats.errors.append(f"{url}: HTTP {resp.status_code}")
                            stats.error_category = stats.error_category or f"HTTP_{resp.status_code}"
                            stats.retryable = resp.status_code in (429, 500, 502, 503, 504)
                            stats.query_records.append(
                                {
                                    "query_id": f"naukri_{stats.companies_scanned}",
                                    "role_term": role,
                                    "location_term": loc,
                                    "endpoint_url": url,
                                    "pages_requested": 1,
                                    "pages_fetched": 0,
                                    "outcome": "FAILED",
                                    "error_category": f"HTTP_{resp.status_code}",
                                    "retryable": stats.retryable,
                                }
                            )
                            continue
                        ctype = resp.headers.get("content-type", "").lower()
                        is_json = "application/json" in ctype or resp.text.lstrip().startswith("{")
                        if is_json:
                            parsed = self.parse_response(resp.json(), search_location=loc)
                            q_outcome = "SUCCESS" if parsed else "EMPTY"
                            q_err_cat = ""
                        else:
                            html_body = resp.text or ""
                            parsed = self.parse_html(html_body, search_location=loc)
                            if not parsed and client is None and not self._is_genuine_empty(html_body):
                                logger.info("NaukriProvider: static HTML had 0 cards on %s; trying Playwright JS render", url)
                                rendered_html = self._fetch_html_playwright(url)
                                if rendered_html:
                                    if self._is_antibot_response(200, rendered_html):
                                        stats.errors.append("Playwright anti-bot/CAPTCHA response")
                                        stats.outcome = "BLOCKED"
                                        stats.error_category = "CAPTCHA_OR_BOT_BLOCKED"
                                        stats.retryable = False
                                        stats.query_records.append(
                                            {
                                                "query_id": f"naukri_{stats.companies_scanned}",
                                                "role_term": role,
                                                "location_term": loc,
                                                "endpoint_url": url,
                                                "pages_requested": 1,
                                                "pages_fetched": 1,
                                                "outcome": "BLOCKED",
                                                "error_category": "CAPTCHA_OR_BOT_BLOCKED",
                                                "retryable": False,
                                            }
                                        )
                                        return [], stats
                                    html_body = rendered_html
                                    parsed = self.parse_html(rendered_html, search_location=loc)
                            if parsed:
                                q_outcome = "SUCCESS"
                                q_err_cat = ""
                            elif self._is_genuine_empty(html_body):
                                q_outcome = "EMPTY"
                                q_err_cat = ""
                            elif self._is_spa_shell(html_body):
                                q_outcome = "ERROR"
                                q_err_cat = "SPA_SHELL_UNSUPPORTED"
                                stats.errors.append(f"{url}: HTTP 200 SPA shell with no extractable job data")
                                stats.error_category = "SPA_SHELL_UNSUPPORTED"
                                stats.retryable = False
                            else:
                                q_outcome = "ERROR"
                                q_err_cat = "PARSER_OR_SELECTOR_MISMATCH"
                                stats.errors.append(f"{url}: No matching cards or empty-state marker")
                                stats.error_category = "PARSER_OR_SELECTOR_MISMATCH"
                                stats.retryable = False
                        stats.raw_fetched += len(parsed)
                        stats.parsed_count += len(parsed)
                        for vac in parsed:
                            if vac.listing_url not in seen_urls:
                                seen_urls.add(vac.listing_url)
                                vacancies.append(vac)
                                stats.listings_retrieved += 1
                        stats.query_records.append(
                            {
                                "query_id": f"naukri_{stats.companies_scanned}",
                                "role_term": role,
                                "location_term": loc,
                                "endpoint_url": url,
                                "pages_requested": 1,
                                "pages_fetched": 1,
                                "outcome": q_outcome,
                                "error_category": q_err_cat,
                                "retryable": False if q_err_cat else False,
                                "raw_listings": len(parsed),
                                "parsed_listings": len(parsed),
                            }
                        )
                        if q_outcome == "SUCCESS":
                            stats.last_success_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                        if q_err_cat == "SPA_SHELL_UNSUPPORTED":
                            stats.outcome = "ERROR"
                            return vacancies, stats
                    except Exception as exc:
                        stats.errors.append(f"{url}: {exc}")
                        stats.error_category = stats.error_category or type(exc).__name__
                        stats.retryable = True
        finally:
            if owns_client:
                http.close()
        if not stats.outcome:
            if stats.errors and not vacancies:
                stats.outcome = "ERROR"
            elif stats.errors and vacancies:
                stats.outcome = "PARTIAL"
            elif vacancies:
                stats.outcome = "SUCCESS"
            else:
                stats.outcome = "EMPTY"
        return vacancies, stats
