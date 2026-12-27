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
    "Software development company",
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

AGGREGATOR_OR_DIRECTORY_DOMAINS = (
    "topappdevelopmentcompanies.com",
    "appdevelopmentcompanies.co",
    "clutch.co",
    "goodfirms.co",
    "designrush.com",
    "upcity.com",
    "sortlist.com",
    "techbehemoths.com",
    "justdial.com",
    "sulekha.com",
    "indiamart.com",
    "ambitionbox.com",
    "glassdoor.com",
    "glassdoor.co.in",
    "indeed.com",
    "indeed.co.in",
    "simplyhired.co.in",
    "naukri.com",
    "linkedin.com",
    "foundit.in",
    "shine.com",
    "bit.ly",
    "tinyurl.com",
    "about.google",
    "google.com",
    "facebook.com",
    "instagram.com",
    "youtube.com",
)
NON_CAREER_PATH_MARKERS = (
    "/blog",
    "/blogs",
    "/article",
    "/articles",
    "/news",
    "/case-stud",
    "/portfolio",
    "/services",
    "/service/",
    "/industry-expertise",
    "/ai-development-company",
    "/mobile-app-development",
    "/hire-",
    "/pricing",
    "/wp-content",
)
VALID_CAREER_PATH_KEYWORDS = ("career", "careers", "job", "jobs", "opening", "openings", "join-us", "joinus", "hiring", "vacancy", "vacancies")


def is_rejected_company_url(url: str) -> bool:
    """Reject aggregators, directories, URL shorteners, and social/article URLs."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return True
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.netloc or "").lower().split(":")[0].removeprefix("www.")
    if not host or "." not in host:
        return True
    if any(host == d or host.endswith(f".{d}") for d in AGGREGATOR_OR_DIRECTORY_DOMAINS):
        return True
    path = (parsed.path or "").lower()
    if any(m in path for m in NON_CAREER_PATH_MARKERS):
        return True
    return False


def _is_valid_career_link(url: str, official_domain: str) -> bool:
    """Return True only if `url` points to a real career page (same domain or known ATS) and NOT a blog/service page."""
    raw = (url or "").strip()
    if is_rejected_company_url(raw):
        return False
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.netloc or "").lower().split(":")[0].removeprefix("www.")
    path = (parsed.path or "").lower().strip("/")
    from discovery_providers import detect_ats_from_url

    ats, _slug = detect_ats_from_url(raw)
    if ats:
        return True
    if official_domain and host != official_domain and not host.endswith(f".{official_domain}"):
        return False
    if not path:
        return False
    return any(k in path for k in VALID_CAREER_PATH_KEYWORDS)


def _clean_maps_company_name(raw_name: str, domain: str) -> str:
    s = (raw_name or "").strip()
    s = re.sub(r"^(?:Visit|Website)\s+", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"'s\s+website\s*$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\s*[-–|].*$", "", s).strip() if len(s) > 45 else s
    if not s or s.isdigit() or len(s) < 2 or s.lower() in ("website", "home", "directions"):
        return domain.split(".")[0].replace("-", " ").title() if domain else "Unknown Company"
    return s[:100]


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
    if is_rejected_company_url(website):
        return None
    headers = {"User-Agent": USER_AGENT}
    parsed_site = urllib.parse.urlparse(website)
    official_url = f"{parsed_site.scheme}://{parsed_site.netloc}"
    official_domain = (parsed_site.netloc or "").lower().removeprefix("www.")
    clean_company = _clean_maps_company_name(company, official_domain)
    base = official_url.rstrip("/")
    candidate_pages = [base, f"{base}/careers", f"{base}/career", f"{base}/jobs", f"{base}/openings", f"{base}/contact", f"{base}/contact-us"]

    found_emails: list[str] = []
    career_url = ""
    ats_provider = ""
    ats_slug = ""
    has_jsonld = False
    has_flutter_mention = False

    from discovery_providers import detect_ats_from_url

    try:
        with httpx.Client(headers=headers, timeout=8.0, follow_redirects=True) as client:
            for page_url in candidate_pages:
                try:
                    resp = client.get(page_url)
                    if resp.status_code >= 400 or "text/html" not in resp.headers.get("content-type", ""):
                        continue
                    final_url = str(resp.url)
                    html = resp.text
                    found_emails.extend(e for e, _ev in extract_emails_from_html(html, source_url=final_url))

                    soup = BeautifulSoup(html, "html.parser")
                    if 'application/ld+json' in html.lower() and '"jobposting"' in html.lower().replace(" ", ""):
                        has_jsonld = True
                    det_ats, det_slug = detect_ats_from_url(final_url)
                    if det_ats:
                        ats_provider, ats_slug = det_ats, det_slug
                        career_url = final_url

                    if any(k in page_url for k in ("/career", "/jobs", "/openings")):
                        if _is_valid_career_link(final_url, official_domain) and not career_url:
                            career_url = final_url
                        if FLUTTER_RE.search(soup.get_text(" ", strip=True)):
                            has_flutter_mention = True
                    else:
                        for a in soup.select("a[href]"):
                            href = (a.get("href") or "").strip()
                            if not href or href.startswith(("mailto:", "javascript:", "#")):
                                continue
                            full = urllib.parse.urljoin(final_url, href)
                            a_ats, a_slug = detect_ats_from_url(full)
                            if a_ats:
                                ats_provider, ats_slug = a_ats, a_slug
                                career_url = full
                                break
                            text = a.get_text(" ", strip=True).lower()
                            if any(k in href.lower() or k in text for k in ("career", "jobs", "opening", "join us")) and _is_valid_career_link(full, official_domain):
                                if not career_url:
                                    career_url = full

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

    if require_flutter and not (has_flutter_mention or ats_provider):
        logger.debug("Skipping %s (%s): no genuine career-page Flutter/Dart mention or ATS board", clean_company, official_url)
        return None

    hr_email = _pick_best_email(found_emails)
    if not hr_email and not career_url:
        return None

    confidence = 30
    vstatus = "UNVERIFIED"
    if ats_provider and ats_slug:
        confidence, vstatus = 90, "VERIFIED"
    elif has_jsonld and career_url:
        confidence, vstatus = 85, "VERIFIED"
    elif career_url:
        confidence, vstatus = 55, "NEEDS_REVIEW"
    elif hr_email:
        confidence, vstatus = 45, "NEEDS_REVIEW"

    tier = 1 if any(k in city.lower() for k in ("ahmedabad", "gandhinagar", "gift")) else 2
    return {
        "url": career_url or official_url,
        "official_url": official_url,
        "career_url": career_url,
        "company_domain": official_domain,
        "company": clean_company,
        "city": city,
        "ats_provider": ats_provider,
        "ats_slug": ats_slug,
        "confidence": str(confidence),
        "verification_status": vstatus,
        "source_evidence": f"gmaps:{city};url={career_url or official_url}",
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
