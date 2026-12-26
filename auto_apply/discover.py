from __future__ import annotations

import logging
import re
import urllib.parse
from pathlib import Path
from typing import Iterable

import openpyxl
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from company_discovery import discover_google_maps_companies
from config import Settings
from db import insert_job_if_new

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

BLOCKED_ENTERPRISE_DOMAINS = {
    "hcltech.com",
    "wipro.com",
    "tcs.com",
    "infosys.com",
    "accenture.com",
    "cognizant.com",
}
JOB_BOARD_DOMAINS = (
    "simplyhired.co.in",
    "simplyhired.com",
    "indeed.com",
    "naukri.com",
    "linkedin.com",
    "glassdoor.com",
    "glassdoor.co.in",
    "foundit.in",
    "shine.com",
)


BLOCKED_EMAIL_PREFIXES = ("info@", "admin@", "sales@", "noreply@", "no-reply@", "support@")
SENIOR_ROLE_RE = re.compile(
    r"\b(senior|sr\.?|lead|architect|principal|staff|manager|head|4\+|5\+|6\+|7\+|8\+)\b",
    re.IGNORECASE,
)
MOBILE_ROLE_KEYWORDS = (
    "flutter",
    "android",
    "mobile",
    "dart",
    "cross-platform",
    "cross platform",
    "firebase",
    "react native",
)


def is_senior_role(role: str) -> bool:
    return bool(SENIOR_ROLE_RE.search(role or ""))


def classify_role_family(role: str) -> str:
    low = (role or "").lower()
    if "flutter" in low or "dart" in low:
        return "flutter"
    return "mobile_adjacent"


def classify_priority_tier(url: str, company: str = "", location_hint: str = "") -> int:
    text = f"{url} {company} {location_hint}".lower()
    if any(k in text for k in ("ahmedabad", "gandhinagar", "gift city", "giftcity")):
        return 1
    host = urllib.parse.urlparse((url or "").strip()).netloc.lower().removeprefix("www.")
    if any(host == d or host.endswith(f".{d}") for d in BLOCKED_ENTERPRISE_DOMAINS) or any(
        g in text for g in ("tcs", "infosys", "wipro", "hcltech", "accenture", "cognizant", "capgemini", "tech mahindra")
    ):
        return 3
    return 2


def is_non_application_url(url: str) -> str | None:
    """Return a block reason if url is a search/listing page or bare enterprise homepage."""
    raw = (url or "").strip()
    if not raw or not raw.startswith(("http://", "https://")):
        return None
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.netloc or "").lower().split(":")[0].removeprefix("www.")
    path = (parsed.path or "").lower().rstrip("/")
    query = (parsed.query or "").lower()

    if any(host == d or host.endswith(f".{d}") for d in BLOCKED_ENTERPRISE_DOMAINS):
        if path in ("", "/index.html", "/en", "/in-en", "/en-us", "/us-en", "/global/en") or not any(
            k in path for k in ("career", "job", "apply", "opening", "position")
        ):
            return f"Blocked bare enterprise homepage: {raw}"

    if "simplyhired." in host and "/job/" not in path:
        return f"Blocked SimplyHired search/listing URL: {raw}"

    if "indeed." in host and not any(x in raw.lower() for x in ("/viewjob", "/rc/clk", "jk=")):
        return f"Blocked Indeed search/listing URL: {raw}"

    if "naukri.com" in host and "/job-listings-" not in path:
        return f"Blocked Naukri search/listing URL: {raw}"

    if any(host == d or host.endswith(f".{d}") for d in JOB_BOARD_DOMAINS):
        if path in ("", "/jobs", "/search", "/job-search") or "q=" in query:
            return f"Blocked job-board search/listing URL: {raw}"

    return None


def _load_applied_companies(tracker_path: Path) -> set[str]:
    applied: set[str] = set()
    if not tracker_path.exists():
        return applied
    wb = openpyxl.load_workbook(tracker_path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i == 0:
            continue
        company = str(row[1]).strip().lower() if len(row) > 1 and row[1] else ""
        if company:
            applied.add(company)
    wb.close()
    return applied


def _extract_excel_leads(settings: Settings, applied_companies: set[str]) -> list[dict[str, str]]:
    leads: list[dict[str, str]] = []
    if not settings.companies_xlsx_path.exists():
        logger.warning("Companies Excel not found: %s", settings.companies_xlsx_path)
        return leads

    wb = openpyxl.load_workbook(settings.companies_xlsx_path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    for row in ws.iter_rows(values_only=True):
        cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
        if not cells:
            continue
        row_text = " ".join(cells)
        if "400 +" in row_text or "SERVICE BASED" in row_text.upper():
            continue

        company = cells[0]
        if company.lower() in applied_companies:
            continue

        urls = [c for c in cells if c.startswith("http://") or c.startswith("https://")]
        emails = EMAIL_RE.findall(row_text)
        valid_emails = [e for e in emails if not e.strip().lower().startswith(BLOCKED_EMAIL_PREFIXES)]
        hr_email = valid_emails[0] if valid_emails else ""
        web_url = urls[0] if urls else ""
        if web_url and is_non_application_url(web_url):
            web_url = ""
        url = web_url if web_url else (f"mailto:{hr_email}" if hr_email else "")

        if url:
            leads.append(
                {
                    "url": url,
                    "company": company,
                    "role": "Flutter / Mobile App Developer",
                    "source": "companies_xlsx",
                    "hr_email": hr_email,
                    "priority_tier": classify_priority_tier(url, company, row_text),
                    "role_family": "flutter",
                }
            )
    wb.close()
    return leads


def _scrape_public_boards(roles: Iterable[str], locations: Iterable[str]) -> list[dict[str, str]]:
    discovered: list[dict[str, str]] = []
    queries = [(r, loc) for r in list(roles)[:7] for loc in list(locations)[:6]]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
        )
        page = context.new_page()

        for role, loc in queries:
            q_role = urllib.parse.quote_plus(role)
            q_loc = urllib.parse.quote_plus(loc)
            board_urls = [
                ("indeed_in", f"https://in.indeed.com/jobs?q={q_role}&l={q_loc}&fromage=3"),
                ("simplyhired_in", f"https://www.simplyhired.co.in/search?q={q_role}&l={q_loc}"),
                (
                    "naukri",
                    f"https://www.naukri.com/{role.lower().replace(' ', '-')}-jobs-in-{loc.lower().replace(' ', '-')}",
                ),
            ]

            for source, url in board_urls:
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1000)
                    html = page.content()
                    soup = BeautifulSoup(html, "html.parser")

                    for a in soup.select("a[href]"):
                        href = a.get("href", "").strip()
                        title = a.get_text(" ", strip=True)
                        if not href or not title or len(title) < 4:
                            continue
                        lower_t = title.lower()
                        if not any(k in lower_t for k in MOBILE_ROLE_KEYWORDS):
                            continue
                        if is_senior_role(title):
                            continue
                        full_url = urllib.parse.urljoin(url, href)
                        if not full_url.startswith("http"):
                            continue
                        # Keep only actual job posting URLs, skip search/category/pagination links
                        if source == "simplyhired_in" and "/job/" not in full_url:
                            continue
                        if source == "indeed_in" and not any(x in full_url for x in ("/viewjob", "/rc/clk", "jk=")):
                            continue
                        if source == "naukri" and "/job-listings-" not in full_url:
                            continue
                        discovered.append(
                            {
                                "url": full_url,
                                "company": "",
                                "role": title[:120],
                                "source": source,
                                "hr_email": "",
                                "priority_tier": classify_priority_tier(full_url, "", f"{loc} {title}"),
                                "role_family": classify_role_family(title),
                            }
                        )
                except Exception as exc:
                    logger.warning("Discovery failed for %s (%s): %s", source, url, exc)

        browser.close()
    return discovered


def run_discovery(settings: Settings, max_new: int = 150) -> int:
    applied_companies = _load_applied_companies(settings.tracker_xlsx_path)
    board_jobs = _scrape_public_boards(settings.target_roles, settings.target_locations)
    maps_companies = discover_google_maps_companies(max_companies=40)
    excel_leads = _extract_excel_leads(settings, applied_companies)

    # Interleave Google Maps companies, board jobs, and Excel HR email leads
    candidates: list[dict[str, str]] = []
    candidates.extend(maps_companies[: max_new // 3])
    candidates.extend(board_jobs[: max_new // 3])
    candidates.extend(excel_leads[: max_new - len(candidates)])
    if len(candidates) < max_new:
        remaining = max_new - len(candidates)
        candidates.extend(board_jobs[max_new // 3 : max_new // 3 + remaining])

    inserted = 0
    for item in candidates:
        if inserted >= max_new:
            break
        if is_non_application_url(item["url"]):
            continue
        if insert_job_if_new(
            settings.db_path,
            url=item["url"],
            company=item.get("company", ""),
            role=item.get("role", ""),
            source=item.get("source", ""),
            hr_email=item.get("hr_email", ""),
            priority_tier=int(item.get("priority_tier") or classify_priority_tier(item["url"], item.get("company", ""), item.get("role", ""))),
            role_family=str(item.get("role_family") or classify_role_family(item.get("role", ""))),
        ):
            inserted += 1

    logger.info("Discovery complete: %d new jobs inserted.", inserted)
    return inserted


def ingest_vacancies(
    db_path: Path,
    vacancies: list,
    *,
    config: dict | None = None,
) -> dict[str, int]:
    """Centralized Phase 4/5 ingestion pipeline: verify -> deduplicate -> score -> upsert.

    NEVER overwrites existing application statuses (APPLIED_EMAIL, APPLIED_FORM, BOUNCED, etc.).
    """
    from config import DISCOVERY_CONFIG
    from db import upsert_company, upsert_verified_vacancy
    from job_verifier import (
        Deduplicator,
        evaluate_location_eligibility,
        extract_domain,
        extract_experience_requirement,
        normalize_company_name,
        score_vacancy,
        verify_vacancy,
    )

    cfg = config or DISCOVERY_CONFIG
    dedup = Deduplicator(db_path)
    summary = {
        "processed": 0,
        "inserted": 0,
        "updated": 0,
        "duplicates": 0,
        "verified_active": 0,
        "verified_closed": 0,
        "needs_review": 0,
        "high_match": 0,
    }

    for vac in vacancies:
        summary["processed"] += 1
        dom = vac.company_domain or extract_domain(vac.official_company_url or vac.career_page_url or vac.listing_url)
        if dom and vac.company:
            upsert_company(
                db_path,
                company_domain=dom,
                normalized_name=normalize_company_name(vac.company),
                name=vac.company,
                official_url=vac.official_company_url,
                career_url=vac.career_page_url,
                ats_provider=vac.ats_provider,
                location=vac.location,
                company_size=vac.company_size,
                is_mnc=vac.is_mnc,
                source=vac.source,
                source_evidence=vac.source_evidence,
                verified=bool(vac.ats_provider in ("greenhouse", "lever", "ashby") or vac.source == "official_career_jsonld"),
            )

        dup_id = dedup.find_duplicate(vac)
        is_dup = dup_id is not None
        if is_dup:
            summary["duplicates"] += 1

        verification = verify_vacancy(vac, is_duplicate=is_dup)
        match = score_vacancy(vac, verification=verification, config=cfg)
        loc_ok, loc_class, india_remote, _dist = evaluate_location_eligibility(
            vac.location, vac.workplace_type, vac.description, config=cfg
        )
        exp_label, _exp_elig = extract_experience_requirement(vac.title, vac.description)

        if verification.verification_status == "VERIFIED_ACTIVE":
            summary["verified_active"] += 1
        elif verification.verification_status == "VERIFIED_CLOSED":
            summary["verified_closed"] += 1
        elif verification.verification_status in ("NEEDS_REVIEW", "UNVERIFIED"):
            summary["needs_review"] += 1
        if match.category == "HIGH_MATCH":
            summary["high_match"] += 1

        tier = 1 if loc_class == "NEARBY_AHMEDABAD" else (2 if loc_class == "INDIA_REMOTE" else 3)
        job_id, is_new = upsert_verified_vacancy(
            db_path,
            url=vac.listing_url,
            company=vac.company,
            role=vac.title,
            source=vac.source,
            hr_email=vac.hr_email,
            priority_tier=tier,
            role_family=classify_role_family(vac.title),
            company_domain=dom,
            ats_provider=vac.ats_provider,
            ats_job_id=vac.ats_job_id,
            official_company_url=vac.official_company_url,
            career_page_url=vac.career_page_url,
            official_listing_url=vac.listing_url if verification.is_official else "",
            application_url=vac.application_url or vac.listing_url,
            job_location=vac.location,
            workplace_type=vac.workplace_type,
            india_remote_eligible=india_remote,
            experience_req=exp_label,
            jd_text=vac.description[:15000],
            company_size=vac.company_size,
            verification_status=verification.verification_status if not is_dup else "DUPLICATE",
            verification_reason=verification.reason,
            verification_evidence=verification.evidence,
            verification_confidence=verification.confidence,
            match_score=match.score,
            match_category=match.category,
            match_breakdown_json=match.breakdown_json(),
            match_explanation=match.explanation_text(),
            published_at=vac.published_at,
            duplicate_of_id=dup_id,
        )
        dedup.register(job_id, vac)
        if is_new:
            summary["inserted"] += 1
        else:
            summary["updated"] += 1

    return summary


def run_verified_discovery(
    settings: Settings,
    *,
    greenhouse_boards: list[dict[str, str]] | None = None,
    lever_boards: list[dict[str, str]] | None = None,
    ashby_boards: list[dict[str, str]] | None = None,
    career_sites: list[dict[str, str]] | None = None,
) -> dict:
    """Safe, read-only discovery scan using documented public ATS feeds & official career pages."""
    from db import get_conn, init_db
    from discovery_providers import (
        AshbyProvider,
        GreenhouseProvider,
        LeverProvider,
        OfficialCareerPageProvider,
        ProviderRegistry,
        SmartRecruitersProvider,
    )

    init_db(settings.db_path)

    # Pull previously registered ATS boards & career sites from companies table if none passed
    smartrecruiters_boards: list[dict[str, str]] = []
    if all(x is None for x in (greenhouse_boards, lever_boards, ashby_boards, career_sites)):
        greenhouse_boards, lever_boards, ashby_boards, career_sites = [], [], [], []
        with get_conn(settings.db_path) as conn:
            rows = conn.execute("SELECT * FROM companies").fetchall()
        for r in rows:
            entry = {
                "slug": str(r["ats_slug"] or ""),
                "company": str(r["name"] or ""),
                "official_url": str(r["official_url"] or ""),
                "career_url": str(r["career_url"] or ""),
                "company_size": str(r["company_size"] or "UNKNOWN"),
                "is_mnc": bool(r["is_mnc"]),
            }
            p = str(r["ats_provider"] or "").lower()
            if p == "greenhouse" and entry["slug"]:
                greenhouse_boards.append(entry)
            elif p == "lever" and entry["slug"]:
                lever_boards.append(entry)
            elif p == "ashby" and entry["slug"]:
                ashby_boards.append(entry)
            elif p == "smartrecruiters" and entry["slug"]:
                smartrecruiters_boards.append(entry)
            elif entry["career_url"]:
                career_sites.append(entry)

    providers = []
    if greenhouse_boards:
        providers.append(GreenhouseProvider(greenhouse_boards))
    if lever_boards:
        providers.append(LeverProvider(lever_boards))
    if ashby_boards:
        providers.append(AshbyProvider(ashby_boards))
    if smartrecruiters_boards:
        providers.append(SmartRecruitersProvider(smartrecruiters_boards))
    if career_sites:
        providers.append(OfficialCareerPageProvider(career_sites))

    registry = ProviderRegistry(providers)
    vacancies, stats = registry.run_all()
    summary = ingest_vacancies(settings.db_path, vacancies)
    return {
        "summary": summary,
        "providers": [
            {
                "provider": s.provider,
                "companies_scanned": s.companies_scanned,
                "listings_retrieved": s.listings_retrieved,
                "errors": s.errors,
                "last_success_at": s.last_success_at,
            }
            for s in stats
        ],
    }
