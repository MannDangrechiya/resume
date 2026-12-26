from __future__ import annotations

import logging
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from db import IGNORED_EMAIL_DOMAINS, is_blocked_email_domain
from email_verifier import extract_emails_from_html

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
FLUTTER_RE = re.compile(r"\b(flutter|dart)\b", re.IGNORECASE)
BLOCKED_EMAIL_PREFIXES = (
    "info@",
    "admin@",
    "sales@",
    "noreply@",
    "no-reply@",
    "donotreply@",
    "support@",
    "name@",
    "example@",
    "john@",
    "johndoe@",
    "jane@",
    "customercare@",
    "customer@",
    "report2",
    "whistle",
    "ethics@",
    "compliance@",
    "biz@",
    "business@",
    "services@",
    "inquiries",
    "inquiry",
    "enquiries",
    "enquiry",
    "marketing@",
    "billing@",
    "accounts@",
    "finance@",
    "helpdesk@",
    "grievance@",
    "pr@",
    "press@",
    "media@",
    "investor",
    "legal@",
    "privacy@",
    "dpo@",
    "security@",
    "abuse@",
    "webmaster@",
    "info.de@",
)
BLOCKED_EMAIL_SUBSTRINGS = (
    "-sales@",
    "report2",
    "customercare",
    "noreply",
    "no-reply",
    "sentry",
    "wixpress",
    "schema.org",
    "whistleblower",
)
PREFERRED_EMAIL_PREFIXES = ("hr@", "careers@", "career@", "jobs@", "talent@", "recruit", "hiring@")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

MAPS_QUERIES = [
    "Flutter app development company",
    "Mobile app development company",
]

MAPS_CITIES = [
    "Ahmedabad",
    "Gandhinagar",
    "Bengaluru",
    "Pune",
    "Hyderabad",
    "Mumbai",
    "Chennai",
    "Gurgaon",
    "Noida",
    "Surat",
    "Indore",
]


def _pick_best_email(emails: list[str]) -> str:
    cleaned: list[str] = []
    for e in emails:
        low = e.strip().lower()
        if is_blocked_email_domain(low):
            continue
        if low.startswith(BLOCKED_EMAIL_PREFIXES):
            continue
        if any(sub in low for sub in BLOCKED_EMAIL_SUBSTRINGS):
            continue
        if low.endswith((".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif")):
            continue
        if low not in cleaned:
            cleaned.append(low)

    for prefix in PREFERRED_EMAIL_PREFIXES:
        for e in cleaned:
            if e.startswith(prefix):
                return e
    return cleaned[0] if cleaned else ""


def _crawl_company_site(
    company: str,
    website: str,
    city: str = "",
    require_flutter: bool = True,
) -> dict[str, str] | None:
    if not website.startswith("http"):
        return None
    headers = {"User-Agent": USER_AGENT}
    base = website.rstrip("/")
    candidate_pages = [base, f"{base}/careers", f"{base}/jobs", f"{base}/contact", f"{base}/contact-us"]

    found_emails: list[str] = []
    career_url = base
    has_flutter_mention = False

    try:
        with httpx.Client(headers=headers, timeout=8.0, follow_redirects=True) as client:
            for page_url in candidate_pages:
                try:
                    resp = client.get(page_url)
                    if resp.status_code >= 400 or "text/html" not in resp.headers.get("content-type", ""):
                        continue
                    html = resp.text
                    found_emails.extend(e for e, _ev in extract_emails_from_html(html, source_url=str(resp.url)))

                    soup = BeautifulSoup(html, "html.parser")
                    if any(k in page_url for k in ("/careers", "/jobs")):
                        career_url = str(resp.url)
                        if FLUTTER_RE.search(soup.get_text(" ", strip=True)):
                            has_flutter_mention = True
                    else:
                        for a in soup.select("a[href]"):
                            href = a.get("href", "")
                            text = a.get_text(" ", strip=True).lower()
                            if any(k in href.lower() or k in text for k in ("career", "jobs", "hiring", "join us")):
                                full = urllib.parse.urljoin(str(resp.url), href)
                                if full.startswith("http"):
                                    career_url = full
                                    break

                    for a in soup.select("a[href^='mailto:']"):
                        mailto = urllib.parse.unquote(a.get("href", "").replace("mailto:", "").split("?")[0]).strip()
                        if mailto:
                            found_emails.append(mailto)
                except Exception as exc:
                    logger.debug("Company crawl ERR_HTTP on %s: %s", page_url, exc)
                    continue
    except Exception as exc:
        logger.debug("Company crawl client error on %s: %s", website, exc)
        return None

    if require_flutter and not has_flutter_mention:
        logger.debug("Skipping %s (%s): no Flutter/Dart mention on careers/jobs page", company, career_url)
        return None

    hr_email = _pick_best_email(found_emails)
    if not hr_email and career_url == base:
        return None

    tier = 1 if any(k in city.lower() for k in ("ahmedabad", "gandhinagar", "gift")) else 2
    return {
        "url": career_url,
        "company": company,
        "role": "Flutter / Mobile App Developer",
        "source": "google_maps",
        "hr_email": hr_email,
        "priority_tier": tier,
        "role_family": "flutter",
    }


def discover_google_maps_companies(
    cities: list[str] | None = None,
    max_companies: int = 40,
    require_flutter: bool = True,
) -> list[dict[str, str]]:
    target_cities = cities or MAPS_CITIES
    raw_companies: dict[str, tuple[str, str]] = {}  # website -> (company_name, city)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1366, "height": 768})
        page = context.new_page()

        for city in target_cities:
            if len(raw_companies) >= max_companies:
                break
            for q in MAPS_QUERIES:
                if len(raw_companies) >= max_companies:
                    break
                search_url = f"https://www.google.com/maps/search/{urllib.parse.quote_plus(f'{q} in {city}')}"
                try:
                    page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(2000)
                    soup = BeautifulSoup(page.content(), "html.parser")
                    for a in soup.select("a[href^='http']"):
                        href = a.get("href", "").strip()
                        if not href or "google.com" in href or "gstatic.com" in href or "w3.org" in href:
                            continue
                        name = a.get("aria-label") or a.get_text(" ", strip=True)
                        name = (name or "").replace("Visit ", "").replace("Website", "").strip()
                        if not name or len(name) < 2:
                            name = urllib.parse.urlparse(href).netloc.replace("www.", "").split(".")[0].title()
                        raw_companies.setdefault(href, (name[:100], city))
                except Exception as exc:
                    logger.warning("Google Maps search failed for %s in %s: %s", q, city, exc)

        browser.close()

    results: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [
            pool.submit(_crawl_company_site, name, url, city, require_flutter)
            for url, (name, city) in list(raw_companies.items())[:max_companies]
        ]
        for fut in as_completed(futures):
            item = fut.result()
            if item:
                results.append(item)

    logger.info("Google Maps discovery found %d companies with HR emails or career pages.", len(results))
    return results
