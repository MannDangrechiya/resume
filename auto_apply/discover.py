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
from db import extract_company_from_url, insert_job_if_new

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
    r"\b(senior|sr\.?|lead|architect|principal|staff|manager|head|3\+|4\+|5\+|6\+|7\+|8\+|"
    r"2\s*(?:y|yrs?|years?)?\s*(?:-|to|\+)\s*[3-9]\s*(?:y|yrs?|years?))\b",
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
FRESHER_PRIORITY_ROLES: tuple[str, ...] = (
    "Flutter Developer",
    "Junior Flutter Developer",
    "Flutter Intern",
    "Fresher Flutter Developer",
    "Dart Developer",
    "Mobile App Developer",
    "Android Developer",
    "Trainee Software Developer",
    "Junior Software Developer",
)


def is_senior_role(role: str) -> bool:
    return bool(SENIOR_ROLE_RE.search(role or ""))


def classify_role_family(role: str) -> str:
    low = (role or "").lower()
    if "flutter" in low or "dart" in low:
        return "flutter"
    return "mobile_adjacent"


def classify_priority_tier(url: str, company: str = "", location_hint: str = "") -> int:
    from job_verifier import classify_location_and_tier

    _city, tier, _ir = classify_location_and_tier(
        job_location=location_hint,
        company=company,
        url=url,
    )
    return tier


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


def _find_excel_header_map(rows_iter) -> tuple[int, dict[str, int]]:
    """Scan initial rows for explicit header names (Company Name, Website Link, Email, Location, etc.)."""
    for idx, raw_row in enumerate(rows_iter):
        if idx > 30:
            break
        cells = [str(c).strip().lower() if c is not None else "" for c in raw_row]
        if not any(cells):
            continue
        col_map: dict[str, int] = {}
        for ci, h in enumerate(cells):
            if not h:
                continue
            if any(k in h for k in ("company", "organization", "organisation", "employer")) and "company" not in col_map:
                col_map["company"] = ci
            elif any(k in h for k in ("website", "web site", "site", "url", "link", "domain")) and "website" not in col_map:
                col_map["website"] = ci
            elif any(k in h for k in ("career", "opening", "jobs url")) and "career" not in col_map:
                col_map["career"] = ci
            elif any(k in h for k in ("email", "e-mail", "mail")) and "email" not in col_map:
                col_map["email"] = ci
            elif any(k in h for k in ("location", "city", "headquarter", "hq", "state")) and "location" not in col_map:
                col_map["location"] = ci
            elif any(k in h for k in ("role", "title", "position")) and "role" not in col_map:
                col_map["role"] = ci
        if "company" in col_map and any(k in col_map for k in ("website", "career", "email")):
            return idx, col_map
    return -1, {}


def _extract_excel_leads(settings: Settings, applied_companies: set[str]) -> list[dict[str, str]]:
    """Header-aware, deduplicated extraction from COMPANIES_XLSX_PATH (never treats S.No/IDs as companies)."""
    from company_discovery import is_rejected_company_url
    from job_verifier import extract_domain, normalize_company_name

    leads: list[dict[str, str]] = []
    if not settings.companies_xlsx_path.exists():
        logger.warning("Companies Excel not found: %s", settings.companies_xlsx_path)
        return leads

    wb = openpyxl.load_workbook(settings.companies_xlsx_path, read_only=True, data_only=True)
    seen_keys: set[str] = set()
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            all_rows = list(ws.iter_rows(values_only=True))
            if not all_rows:
                continue
            header_idx, col_map = _find_excel_header_map(all_rows)
            start_idx = header_idx + 1 if header_idx >= 0 else 0

            for raw_row in all_rows[start_idx:]:
                row_vals = [str(c).strip() if c is not None else "" for c in raw_row]
                if not any(row_vals):
                    continue
                row_text = " ".join(v for v in row_vals if v)
                low_text = row_text.lower()
                if "400 +" in low_text or "service based" in low_text or low_text.startswith("follow @"):
                    continue

                if header_idx >= 0:
                    company = row_vals[col_map["company"]].strip() if col_map["company"] < len(row_vals) else ""
                    web_url = row_vals[col_map["website"]].strip() if "website" in col_map and col_map["website"] < len(row_vals) else ""
                    career_url = row_vals[col_map["career"]].strip() if "career" in col_map and col_map["career"] < len(row_vals) else ""
                    email_cell = row_vals[col_map["email"]].strip() if "email" in col_map and col_map["email"] < len(row_vals) else ""
                    location = row_vals[col_map["location"]].strip() if "location" in col_map and col_map["location"] < len(row_vals) else ""
                else:
                    # Positional fallback skipping leading serial/ID integers
                    non_empty = [v for v in row_vals if v]
                    idx_first = 1 if (len(non_empty) >= 2 and non_empty[0].isdigit()) else 0
                    company = non_empty[idx_first] if idx_first < len(non_empty) else ""
                    urls = [v for v in non_empty if v.startswith(("http://", "https://"))]
                    web_url = urls[0] if urls else ""
                    career_url = ""
                    email_cell = ""
                    location = ""

                # Reject numeric S.No, header echoes, or empty company names
                if not company or company.isdigit() or len(company) < 2 or company.lower() in ("s. no.", "s.no", "company name", "company"):
                    continue
                if company.lower() in applied_companies:
                    continue

                if web_url and not web_url.startswith(("http://", "https://")) and "." in web_url and "@" not in web_url:
                    web_url = f"https://{web_url.lstrip('/')}"
                target_url = career_url if career_url.startswith(("http://", "https://")) else web_url
                if target_url and (is_non_application_url(target_url) or is_rejected_company_url(target_url)):
                    target_url = ""

                emails = EMAIL_RE.findall(f"{email_cell} {row_text}")
                valid_emails = [e for e in emails if not e.strip().lower().startswith(BLOCKED_EMAIL_PREFIXES)]
                hr_email = valid_emails[0] if valid_emails else ""
                url = target_url if target_url else (f"mailto:{hr_email}" if hr_email else "")
                if not url:
                    continue

                dom = extract_domain(url) or normalize_company_name(company)
                if not dom or dom in seen_keys:
                    continue
                seen_keys.add(dom)

                leads.append(
                    {
                        "url": url,
                        "official_url": web_url if web_url.startswith(("http://", "https://")) else "",
                        "career_url": career_url if career_url.startswith(("http://", "https://")) else "",
                        "company_domain": extract_domain(web_url or url),
                        "company": company,
                        "location": location,
                        "role": "Flutter / Mobile App Developer",
                        "source": "companies_xlsx",
                        "hr_email": hr_email,
                        "priority_tier": classify_priority_tier(url, company, f"{location} {row_text}"),
                        "role_family": "flutter",
                    }
                )
    finally:
        wb.close()
    return leads


def sync_excel_companies_to_registry(settings: Settings) -> dict[str, int]:
    """Seed clean, deduplicated companies from Excel into the `companies` table without adding fake jobs."""
    from company_registry import KNOWN_MNC_DOMAINS, clean_registry_company_name
    from db import init_db, upsert_company
    from job_verifier import extract_domain, normalize_company_name

    init_db(settings.db_path)
    applied = _load_applied_companies(settings.tracker_xlsx_path)
    leads = _extract_excel_leads(settings, applied)
    stats = {"extracted": len(leads), "upserted": 0, "skipped_no_domain": 0}
    for item in leads:
        site = item.get("official_url") or item.get("url") or ""
        dom = item.get("company_domain") or extract_domain(site)
        if not dom or not site.startswith("http"):
            stats["skipped_no_domain"] += 1
            continue
        clean_name, _suspect = clean_registry_company_name(item["company"], dom)
        is_mnc = any(dom == m or dom.endswith(f".{m}") for m in KNOWN_MNC_DOMAINS)
        upsert_company(
            settings.db_path,
            company_domain=dom,
            normalized_name=normalize_company_name(clean_name),
            name=clean_name,
            official_url=site,
            career_url=item.get("career_url") or "",
            location=item.get("location") or "",
            company_size="MNC_ENTERPRISE" if is_mnc else "UNKNOWN",
            is_mnc=is_mnc,
            source="companies_xlsx",
            source_evidence=f"excel_header_sync:{settings.companies_xlsx_path.name}",
            verified=False,
            verification_status="UNVERIFIED",
            verification_reason="Extracted cleanly via header-aware Excel parser; pending career/ATS probe",
            confidence=35,
        )
        stats["upserted"] += 1
    return stats


def build_search_queries(
    roles: Iterable[str],
    locations: Iterable[str],
    *,
    config: dict | None = None,
) -> list[tuple[str, str]]:
    """Build prioritized (role, location) search pairs without slicing off target locations.

    Always places Ahmedabad, Gandhinagar, and Remote (when India-remote is enabled) first,
    and preserves all remaining configured locations.
    """
    from config import DISCOVERY_CONFIG

    cfg = config or DISCOVERY_CONFIG
    include_remote = bool(cfg.get("include_india_remote", True))

    ordered_roles: list[str] = []
    seen_roles: set[str] = set()
    for r in (*FRESHER_PRIORITY_ROLES, *roles):
        clean_r = (r or "").strip()
        if not clean_r or is_senior_role(clean_r):
            continue
        low = clean_r.lower()
        if low not in seen_roles:
            seen_roles.add(low)
            ordered_roles.append(clean_r)

    priority_locs = ["Ahmedabad", "Gandhinagar", "GIFT City", "Surat", "Vadodara", "Rajkot"]
    if include_remote:
        priority_locs.extend(["Remote", "India"])

    ordered_locs: list[str] = []
    seen_locs: set[str] = set()
    for loc in (*priority_locs, *locations):
        clean_l = (loc or "").strip()
        if not clean_l:
            continue
        if not include_remote and "remote" in clean_l.lower():
            continue
        low = clean_l.lower()
        if low not in seen_locs:
            seen_locs.add(low)
            ordered_locs.append(clean_l)

    priority_loc_set = {"ahmedabad", "gandhinagar", "remote", "worldwide remote"}
    queries: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    core_roles = ordered_roles[:4] or ["Flutter Developer"]

    # Full role coverage for priority locations (Ahmedabad, Gandhinagar, Remote)
    for loc in ordered_locs:
        if loc.lower() in priority_loc_set:
            for role in ordered_roles:
                pair = (role, loc)
                if (role.lower(), loc.lower()) not in seen_pairs:
                    seen_pairs.add((role.lower(), loc.lower()))
                    queries.append(pair)

    # Fresher/Flutter role coverage across all remaining configured locations (no [:6] truncation)
    for loc in ordered_locs:
        if loc.lower() not in priority_loc_set:
            for role in core_roles:
                pair = (role, loc)
                if (role.lower(), loc.lower()) not in seen_pairs:
                    seen_pairs.add((role.lower(), loc.lower()))
                    queries.append(pair)

    return queries


def _scrape_public_boards(
    roles: Iterable[str],
    locations: Iterable[str],
    *,
    include_blocked_boards: bool = False,
) -> list[dict[str, str]]:
    """Query public job boards with full priority location coverage and SimplyHired detail extraction."""
    from discovery_providers import SimplyHiredProvider

    queries = build_search_queries(roles, locations)
    vacs, stats = SimplyHiredProvider(queries).discover()
    if stats.errors:
        logger.debug("SimplyHired discovery notes: %s", stats.errors[:5])

    discovered: list[dict[str, str]] = []
    for vac in vacs:
        if is_senior_role(vac.title):
            continue
        discovered.append(
            {
                "url": vac.listing_url,
                "company": vac.company,
                "role": vac.title[:120],
                "source": vac.source,
                "hr_email": vac.hr_email,
                "location": vac.location,
                "description": vac.description,
                "published_at": vac.published_at,
                "workplace_type": vac.workplace_type,
                "priority_tier": classify_priority_tier(vac.listing_url, vac.company, f"{vac.location} {vac.title}"),
                "role_family": classify_role_family(vac.title),
                "_vacancy": vac,
            }
        )

    if include_blocked_boards:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1366, "height": 768})
            page = context.new_page()
            for role, loc in queries[:4]:
                q_role = urllib.parse.quote_plus(role)
                q_loc = urllib.parse.quote_plus(loc)
                for source, url in (
                    ("indeed_in", f"https://in.indeed.com/jobs?q={q_role}&l={q_loc}&fromage=3"),
                    ("naukri", f"https://www.naukri.com/{role.lower().replace(' ', '-')}-jobs-in-{loc.lower().replace(' ', '-')}"),
                ):
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=15000)
                        soup = BeautifulSoup(page.content(), "html.parser")
                        for a in soup.select("a[href]"):
                            href = a.get("href", "").strip()
                            title = a.get_text(" ", strip=True)
                            if not href or not title or len(title) < 4 or is_senior_role(title):
                                continue
                            if not any(k in title.lower() for k in MOBILE_ROLE_KEYWORDS):
                                continue
                            full_url = urllib.parse.urljoin(url, href)
                            if source == "indeed_in" and not any(x in full_url for x in ("/viewjob", "/rc/clk", "jk=")):
                                continue
                            if source == "naukri" and "/job-listings-" not in full_url:
                                continue
                            company_name = extract_company_from_url(full_url)
                            discovered.append(
                                {
                                    "url": full_url,
                                    "company": company_name,
                                    "role": title[:120],
                                    "source": source,
                                    "hr_email": "",
                                    "priority_tier": classify_priority_tier(full_url, company_name, f"{loc} {title}"),
                                    "role_family": classify_role_family(title),
                                }
                            )
                    except Exception as exc:
                        logger.warning("Discovery failed for %s (%s): %s", source, url, exc)
            browser.close()

    return discovered


def record_provider_telemetry(
    db_path: Path,
    *,
    run_id: str,
    stats,
    summary: dict,
    duration_sec: float,
) -> None:
    """Persist provider-level and query-level discovery telemetry safely."""
    import json
    from db import record_discovery_query_run, record_discovery_run

    filtered_reasons = summary.get("filtered_reasons") or {}
    record_discovery_run(
        db_path,
        provider=stats.provider,
        companies_scanned=stats.companies_scanned,
        listings_discovered=stats.listings_retrieved,
        details_fetched=stats.listings_retrieved,
        active_verified=int(summary.get("verified_active", 0)) + int(summary.get("existing_active", 0)),
        flutter_verified=int(summary.get("flutter_verified", 0)),
        fresher_count=int(summary.get("fresher_count", 0)),
        india_remote_count=int(summary.get("india_remote_count", 0)),
        duplicates=int(summary.get("duplicates", 0)),
        filtered_irrelevant=int(summary.get("filtered_irrelevant", 0)),
        errors_count=len(stats.errors),
        error_sample="; ".join(stats.errors[:3]),
        duration_sec=duration_sec,
        run_id=run_id,
        source=stats.provider,
        outcome=getattr(stats, "outcome", "") or (
            "ERROR" if (stats.errors and stats.listings_retrieved == 0) else (
                "PARTIAL" if (stats.errors and stats.listings_retrieved > 0) else (
                    "EMPTY" if stats.listings_retrieved == 0 else "SUCCESS"
                )
            )
        ),
        error_category=getattr(stats, "error_category", "") or "",
        retryable=bool(getattr(stats, "retryable", False)),
        raw_fetched=int(getattr(stats, "raw_fetched", 0) or stats.listings_retrieved),
        parsed_count=int(getattr(stats, "parsed_count", 0) or stats.listings_retrieved),
        prefiltered_count=int(getattr(stats, "prefiltered_count", 0)),
        blocklist_matches=int(getattr(stats, "blocklist_matches", 0)),
        filtered_reasons_json=json.dumps(filtered_reasons, sort_keys=True),
        inserted_count=int(summary.get("inserted", 0)),
        new_companies_count=int(summary.get("new_companies", 0)),
    )
    for qr in getattr(stats, "query_records", []) or []:
        record_discovery_query_run(
            db_path,
            run_id=run_id,
            query_id=str(qr.get("query_id") or ""),
            provider=stats.provider,
            source=stats.provider,
            role_term=str(qr.get("role_term") or ""),
            location_term=str(qr.get("location_term") or ""),
            endpoint_url=str(qr.get("endpoint_url") or ""),
            pages_requested=int(qr.get("pages_requested") or 0),
            pages_fetched=int(qr.get("pages_fetched") or 0),
            duration_sec=float(qr.get("duration_sec") or 0.0),
            outcome=str(qr.get("outcome") or "EMPTY"),
            error_category=str(qr.get("error_category") or ""),
            retryable=bool(qr.get("retryable", False)),
            raw_listings=int(qr.get("raw_listings") or 0),
            parsed_listings=int(qr.get("parsed_listings") or 0),
            prefiltered_listings=int(qr.get("prefiltered_listings") or 0),
            duplicate_listings=int(qr.get("duplicate_listings") or 0),
            blocklist_matches=int(qr.get("blocklist_matches") or 0),
            filtered_reasons_json=json.dumps(qr.get("filtered_reasons") or {}, sort_keys=True),
            inserted_jobs=int(qr.get("inserted_jobs") or 0),
            new_companies=int(qr.get("new_companies") or 0),
            stop_reason=str(qr.get("stop_reason") or ""),
        )


def discover_simplyhired_vacancies(
    settings: Settings,
    *,
    queries: list[tuple[str, str]] | None = None,
    max_details: int = 80,
    max_pages: int = 1,
    max_queries: int | None = None,
    delay_seconds: float = 0.3,
    exclude_irrelevant: bool = True,
    client=None,
    run_id: str = "",
) -> dict:
    """Fetch SimplyHired search + full detail pages and run central verification & matching."""
    import time
    from config import DISCOVERY_CONFIG
    from db import get_conn, record_discovery_run
    from discovery_providers import SimplyHiredProvider

    t0 = time.monotonic()
    search_queries = queries if queries is not None else build_search_queries(
        settings.target_roles, settings.target_locations, config=DISCOVERY_CONFIG
    )
    skip_urls: set[str] = set()
    if client is None and settings.db_path.exists():
        with get_conn(settings.db_path) as conn:
            for r in conn.execute("SELECT url FROM jobs WHERE url IS NOT NULL").fetchall():
                skip_urls.add(str(r[0]).strip())
            tbl = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='skipped_blocklist'").fetchone()
            if tbl:
                for r in conn.execute("SELECT url FROM skipped_blocklist WHERE url IS NOT NULL").fetchall():
                    skip_urls.add(str(r[0]).strip())
    provider = SimplyHiredProvider(
        search_queries,
        max_details=max_details,
        max_pages=max_pages,
        max_queries=max_queries,
        delay_seconds=delay_seconds,
        skip_urls=skip_urls,
    )
    vacs, stats = provider.discover(client=client)
    summary = ingest_vacancies(
        settings.db_path,
        vacs,
        config=DISCOVERY_CONFIG,
        exclude_irrelevant=exclude_irrelevant,
    )
    record_provider_telemetry(
        settings.db_path,
        run_id=run_id,
        stats=stats,
        summary=summary,
        duration_sec=time.monotonic() - t0,
    )
    return {
        "summary": summary,
        "provider": {
            "provider": stats.provider,
            "companies_scanned": stats.companies_scanned,
            "listings_retrieved": stats.listings_retrieved,
            "errors": stats.errors,
            "last_success_at": stats.last_success_at,
        },
    }


def run_local_company_discovery(
    db_path: Path,
    *,
    cities: list[str] | None = None,
    max_raw: int = 40,
    max_new_companies: int = 15,
    enrich_limit: int = 20,
    enrich_workers: int = 2,
    enrich_delay_seconds: float = 0.3,
    run_id: str = "",
) -> dict[str, int]:
    """Bounded local-company discovery (Ahmedabad/Gandhinagar/GIFT City).

    Inserts genuinely new companies into `companies` as COMPANY LEADS only (never fake jobs).
    """
    import time
    from company_registry import enrich_registry_batch
    from db import get_conn, record_discovery_run, upsert_company
    from job_verifier import extract_domain, normalize_company_name

    t0 = time.monotonic()
    target_cities = cities or ["Ahmedabad", "Gandhinagar", "GIFT City"]
    raw_items = discover_google_maps_companies(cities=target_cities, max_companies=max_raw, require_flutter=False)

    existing_domains: set[str] = set()
    existing_names: set[str] = set()
    if db_path.exists():
        with get_conn(db_path) as conn:
            for r in conn.execute("SELECT company_domain, normalized_name, name FROM companies").fetchall():
                if r["company_domain"]:
                    existing_domains.add(str(r["company_domain"]).strip().lower().removeprefix("www."))
                nm = str(r["normalized_name"] or normalize_company_name(str(r["name"] or ""))).strip().lower()
                if nm:
                    existing_names.add(nm)

    new_companies = 0
    dedup_skipped = 0
    for item in raw_items:
        if new_companies >= max_new_companies:
            break
        comp_name = str(item.get("company") or "").strip()
        dom = (str(item.get("company_domain") or "") or extract_domain(str(item.get("official_url") or item.get("url") or ""))).strip().lower().removeprefix("www.")
        norm_name = normalize_company_name(comp_name)
        if not dom or not comp_name:
            continue
        if dom in existing_domains or (norm_name and norm_name in existing_names):
            dedup_skipped += 1
            continue
        existing_domains.add(dom)
        if norm_name:
            existing_names.add(norm_name)
        upsert_company(
            db_path,
            company_domain=dom,
            normalized_name=norm_name,
            name=comp_name,
            official_url=str(item.get("official_url") or ""),
            career_url=str(item.get("career_url") or ""),
            ats_provider="",
            ats_slug="",
            city=str(item.get("city") or ""),
            source="google_maps",
            source_evidence=str(item.get("source_evidence") or "gmaps_local_lead"),
            verified=False,
            verification_status="NEEDS_REVIEW" if item.get("career_url") else "UNVERIFIED",
            confidence=min(55, int(item.get("confidence") or 40)),
        )
        new_companies += 1

    enrich_res = enrich_registry_batch(
        db_path,
        limit=enrich_limit,
        workers=enrich_workers,
        delay_seconds=enrich_delay_seconds,
        stop_on_block_threshold=3,
    )
    record_discovery_run(
        db_path,
        provider="google_maps_companies",
        companies_scanned=len(raw_items),
        listings_discovered=0,
        details_fetched=0,
        duplicates=dedup_skipped,
        duration_sec=time.monotonic() - t0,
        run_id=run_id,
        source="google_maps",
        outcome="SUCCESS" if raw_items else "EMPTY",
        raw_fetched=len(raw_items),
        inserted_count=0,
        new_companies_count=new_companies,
    )
    return {
        "raw_inspected": len(raw_items),
        "new_companies": new_companies,
        "duplicates_skipped": dedup_skipped,
        "enriched_attempted": int(enrich_res.get("attempted", 0)),
        "validated_ats_boards": int(enrich_res.get("validated_ats_boards", 0)),
    }


def run_discovery(
    settings: Settings,
    max_new: int = 150,
    *,
    include_public_boards: bool = True,
    include_maps_and_excel: bool = True,
    run_id: str = "",
) -> int:
    inserted = 0
    if include_public_boards:
        sh_res = discover_simplyhired_vacancies(
            settings,
            max_details=min(max_new, 80),
            exclude_irrelevant=True,
            run_id=run_id,
        )
        inserted += int(sh_res.get("summary", {}).get("inserted", 0))

    if not include_maps_and_excel or inserted >= max_new:
        logger.info("Discovery complete: %d new jobs inserted.", inserted)
        return inserted

    from db import upsert_company
    from job_verifier import extract_domain, normalize_company_name

    sync_excel_companies_to_registry(settings)
    maps_companies = discover_google_maps_companies(max_companies=25)
    for item in maps_companies:
        dom = item.get("company_domain") or extract_domain(item.get("official_url") or item.get("url") or "")
        if dom and item.get("company"):
            upsert_company(
                settings.db_path,
                company_domain=dom,
                normalized_name=normalize_company_name(item["company"]),
                name=item["company"],
                official_url=item.get("official_url") or "",
                career_url=item.get("career_url") or "",
                ats_provider=item.get("ats_provider") or "",
                ats_slug=item.get("ats_slug") or "",
                city=item.get("city") or "",
                source="google_maps",
                source_evidence=item.get("source_evidence") or "",
                verified=(item.get("verification_status") == "VERIFIED"),
                verification_status=item.get("verification_status") or "NEEDS_REVIEW",
                confidence=int(item.get("confidence") or 45),
            )

    logger.info("Discovery complete: %d new jobs inserted.", inserted)
    return inserted


def ingest_vacancies(
    db_path: Path,
    vacancies: list,
    *,
    config: dict | None = None,
    exclude_irrelevant: bool = False,
) -> dict[str, int]:
    """Centralized Phase 4/5 ingestion pipeline: verify -> deduplicate -> score -> upsert.

    NEVER overwrites existing application statuses (APPLIED_EMAIL, APPLIED_FORM, BOUNCED, etc.).
    When exclude_irrelevant=True, new non-Flutter, senior-only, or closed vacancies are filtered out
    before inserting into jobs.
    """
    from config import DISCOVERY_CONFIG
    from db import upsert_company, upsert_verified_vacancy
    from job_verifier import (
        Deduplicator,
        classify_location_and_tier,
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
        "existing_active": 0,
        "duplicates": 0,
        "verified_active": 0,
        "verified_closed": 0,
        "needs_review": 0,
        "high_match": 0,
        "flutter_verified": 0,
        "fresher_count": 0,
        "india_remote_count": 0,
        "filtered_irrelevant": 0,
        "new_companies": 0,
        "filtered_reasons": {},
    }

    for vac in vacancies:
        summary["processed"] += 1
        if not (vac.company or "").strip():
            extracted_co = extract_company_from_url(
                vac.official_company_url or vac.career_page_url or vac.listing_url
            )
            if extracted_co:
                vac.company = extracted_co
        dup_id = dedup.find_duplicate(vac)
        is_dup = dup_id is not None

        verification = verify_vacancy(vac, is_duplicate=is_dup)
        match = score_vacancy(vac, verification=verification, config=cfg)

        is_stale_board_listing = False
        if vac.published_at and ("simplyhired." in (vac.listing_url or "").lower()):
            try:
                from datetime import datetime, timezone

                pub_dt = datetime.strptime(vac.published_at[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - pub_dt).days > 365:
                    is_stale_board_listing = True
            except ValueError:
                pass

        if (
            exclude_irrelevant
            and not is_dup
            and (
                match.category == "NOT_RELEVANT"
                or verification.verification_status in ("VERIFIED_CLOSED", "INVALID_LISTING")
                or is_senior_role(vac.title)
                or is_stale_board_listing
            )
        ):
            summary["filtered_irrelevant"] += 1
            reasons = summary["filtered_reasons"]
            if match.category == "NOT_RELEVANT":
                reasons["not_relevant"] = reasons.get("not_relevant", 0) + 1
            elif verification.verification_status == "VERIFIED_CLOSED":
                reasons["verified_closed"] = reasons.get("verified_closed", 0) + 1
            elif verification.verification_status == "INVALID_LISTING":
                reasons["invalid_listing"] = reasons.get("invalid_listing", 0) + 1
            elif is_senior_role(vac.title):
                reasons["senior_role"] = reasons.get("senior_role", 0) + 1
            elif is_stale_board_listing:
                reasons["stale_listing"] = reasons.get("stale_listing", 0) + 1
            continue

        if is_dup:
            summary["duplicates"] += 1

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

        loc_ok, loc_class, india_remote, _dist = evaluate_location_eligibility(
            vac.location, vac.workplace_type, vac.description, config=cfg
        )
        exp_label, exp_elig = extract_experience_requirement(vac.title, vac.description)

        raw_ver = verify_vacancy(vac, is_duplicate=False) if is_dup else verification
        if is_dup and raw_ver.verification_status == "VERIFIED_ACTIVE":
            summary["existing_active"] += 1
        elif verification.verification_status == "VERIFIED_ACTIVE":
            summary["verified_active"] += 1
        elif verification.verification_status == "VERIFIED_CLOSED":
            summary["verified_closed"] += 1
        elif verification.verification_status in ("NEEDS_REVIEW", "UNVERIFIED"):
            summary["needs_review"] += 1
        if match.category == "HIGH_MATCH":
            summary["high_match"] += 1
        if match.category in ("HIGH_MATCH", "GOOD_MATCH", "POSSIBLE_MATCH", "NEEDS_MANUAL_REVIEW"):
            summary["flutter_verified"] += 1
        if exp_elig == "FRESHER_OK":
            summary["fresher_count"] += 1
        if india_remote == "YES":
            summary["india_remote_count"] += 1

        _city, tier, _ir = classify_location_and_tier(
            job_location=vac.location,
            workplace_type=vac.workplace_type,
            india_remote_eligible=india_remote,
            description=vac.description,
            company=vac.company,
            role=vac.title,
            url=vac.listing_url,
            source=vac.source,
            hr_email=vac.hr_email,
            config=cfg,
        )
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
            discovery_score=(match.rank_score if match.rank_score is not None else match.score),
            match_category=match.category,
            match_breakdown_json=match.breakdown_json(),
            match_explanation=match.explanation_text(),
            published_at=vac.published_at,
            salary_text=getattr(vac, "salary_text", ""),
            employment_type=getattr(vac, "employment_type", ""),
            email_source_url=vac.listing_url if vac.hr_email else "",
            email_evidence=vac.source_evidence if vac.hr_email else "",
            duplicate_of_id=dup_id,
        )
        dedup.register(job_id, vac)
        if is_new:
            summary["inserted"] += 1
        else:
            summary["updated"] += 1

    return summary


def _persist_career_site_backoff(
    db_path: Path,
    site_outcomes: list[dict],
    career_site_meta: dict[str, dict],
) -> None:
    """Persist per-company health & bounded exponential backoff with jitter after career-page scans."""
    import random
    from datetime import datetime, timedelta
    from db import IST, upsert_company

    now_ist = datetime.now(IST)
    now_str = now_ist.strftime("%Y-%m-%dT%H:%M:%S%z")
    for item in site_outcomes:
        dom = str(item.get("company_domain") or "").strip().lower().removeprefix("www.")
        if not dom:
            continue
        meta = career_site_meta.get(dom, {})
        prev_retries = int(meta.get("retry_count") or 0)
        if item.get("ok"):
            next_retry = (now_ist + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S%z")
            upsert_company(
                db_path,
                company_domain=dom,
                last_success_at=now_str,
                last_error="",
                last_error_category="",
                retry_count=0,
                next_retry_at=next_retry,
            )
            continue

        cat = str(item.get("error_category") or "UNKNOWN_ERROR")
        err_msg = str(item.get("error") or cat)[:300]
        new_retries = prev_retries + 1
        jitter_min = random.randint(5, 45)
        if cat in ("HTTP_403_BLOCKED", "HTTP_406_BLOCKED", "HTTP_429_RATE_LIMITED", "CAPTCHA_OR_BOT_BLOCKED"):
            hours = min(336, 48 * (2 ** min(prev_retries, 3)))
        elif cat in ("HTTP_404_NOT_FOUND", "HTTP_410_GONE", "NON_HTML_RESPONSE", "INVALID_URL"):
            hours = min(720, 168 * (2 ** min(prev_retries, 2)))
        else:
            hours = min(168, 6 * (2 ** min(prev_retries, 4)))
        next_retry = (now_ist + timedelta(hours=hours, minutes=jitter_min)).strftime("%Y-%m-%dT%H:%M:%S%z")
        upsert_company(
            db_path,
            company_domain=dom,
            last_error=err_msg,
            last_error_category=cat,
            retry_count=new_retries,
            next_retry_at=next_retry,
        )


def run_verified_discovery(
    settings: Settings,
    *,
    greenhouse_boards: list[dict[str, str]] | None = None,
    lever_boards: list[dict[str, str]] | None = None,
    ashby_boards: list[dict[str, str]] | None = None,
    smartrecruiters_boards: list[dict[str, str]] | None = None,
    keka_boards: list[dict[str, str]] | None = None,
    career_sites: list[dict[str, str]] | None = None,
    include_career_pages: bool = True,
    max_career_sites: int = 20,
    exclude_irrelevant: bool = True,
    run_id: str = "",
) -> dict:
    """Safe, read-only discovery scan using documented public ATS feeds & prioritized official career pages."""
    import time
    from db import get_conn, init_db, record_discovery_run
    from discovery_providers import (
        AshbyProvider,
        GreenhouseProvider,
        KekaProvider,
        LeverProvider,
        OfficialCareerPageProvider,
        ProviderRegistry,
        SmartRecruitersProvider,
    )

    init_db(settings.db_path)

    # Pull previously registered ATS boards & bounded career sites from companies table if none passed
    career_site_meta: dict[str, dict] = {}
    if all(x is None for x in (greenhouse_boards, lever_boards, ashby_boards, smartrecruiters_boards, keka_boards, career_sites)):
        greenhouse_boards, lever_boards, ashby_boards, smartrecruiters_boards, keka_boards, career_sites = [], [], [], [], [], []
        from datetime import datetime
        from config import EXCLUDED_COMPANIES
        from db import IST

        now_ist_str = datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S%z")
        with get_conn(settings.db_path) as conn:
            rows = conn.execute(
                """
                SELECT * FROM companies
                ORDER BY
                    COALESCE(last_checked_at, '') ASC,
                    COALESCE(retry_count, 0) ASC,
                    CASE
                        WHEN LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, ''))
                             LIKE '%ahmedabad%'
                          OR LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, ''))
                             LIKE '%gandhinagar%'
                          OR LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, ''))
                             LIKE '%gift%'
                          OR LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, ''))
                             LIKE '%gujarat%'
                        THEN 0 ELSE 1
                    END ASC,
                    id ASC
                """
            ).fetchall()
        for r in rows:
            comp_name_low = str(r["name"] or "").lower()
            if any(ex in comp_name_low for ex in EXCLUDED_COMPANIES):
                continue
            entry = {
                "slug": str(r["ats_slug"] or ""),
                "company": str(r["name"] or ""),
                "company_domain": str(r["company_domain"] or ""),
                "official_url": str(r["official_url"] or ""),
                "career_url": str(r["career_url"] or ""),
                "company_size": str(r["company_size"] or "UNKNOWN"),
                "is_mnc": bool(r["is_mnc"]),
                "retry_count": int(r["retry_count"] or 0),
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
            elif p == "keka" and entry["slug"]:
                keka_boards.append(entry)
            elif include_career_pages and p not in ("workday", "oracle") and entry["career_url"]:
                next_retry = str(r["next_retry_at"] or "").strip()
                if next_retry and next_retry > now_ist_str:
                    continue
                if len(career_sites) < max_career_sites:
                    career_sites.append(entry)
                    dom_key = str(r["company_domain"] or "").strip().lower().removeprefix("www.")
                    if dom_key:
                        career_site_meta[dom_key] = entry

    providers = []
    if greenhouse_boards:
        providers.append(GreenhouseProvider(greenhouse_boards))
    if lever_boards:
        providers.append(LeverProvider(lever_boards))
    if ashby_boards:
        providers.append(AshbyProvider(ashby_boards))
    if smartrecruiters_boards:
        providers.append(SmartRecruitersProvider(smartrecruiters_boards))
    if keka_boards:
        providers.append(KekaProvider(keka_boards))
    if include_career_pages and career_sites:
        providers.append(OfficialCareerPageProvider(career_sites))

    from discovery_providers import ProviderStats

    total_summary = {
        "processed": 0,
        "inserted": 0,
        "updated": 0,
        "existing_active": 0,
        "duplicates": 0,
        "verified_active": 0,
        "verified_closed": 0,
        "needs_review": 0,
        "high_match": 0,
        "flutter_verified": 0,
        "fresher_count": 0,
        "india_remote_count": 0,
        "filtered_irrelevant": 0,
        "new_companies": 0,
        "filtered_reasons": {},
    }
    stats: list[ProviderStats] = []
    for provider in providers:
        pt0 = time.monotonic()
        try:
            p_vacs, s = provider.discover()
        except Exception as exc:
            logger.warning("Provider %s failed (isolated): %s", provider.name, exc)
            s = ProviderStats(
                provider=provider.name,
                errors=[str(exc)],
                outcome="FAILED",
                error_category=type(exc).__name__,
                retryable=True,
            )
            p_vacs = []
        p_summary = ingest_vacancies(settings.db_path, p_vacs, exclude_irrelevant=exclude_irrelevant)
        p_elapsed = time.monotonic() - pt0
        stats.append(s)
        for k, v in p_summary.items():
            if isinstance(v, int):
                total_summary[k] = total_summary.get(k, 0) + int(v)
            elif k == "filtered_reasons" and isinstance(v, dict):
                merged = total_summary.setdefault("filtered_reasons", {})
                for rk, rv in v.items():
                    merged[rk] = merged.get(rk, 0) + int(rv)
        record_provider_telemetry(
            settings.db_path,
            run_id=run_id,
            stats=s,
            summary=p_summary,
            duration_sec=p_elapsed,
        )
        if s.provider == "official_career_page" and getattr(s, "site_outcomes", None):
            _persist_career_site_backoff(settings.db_path, s.site_outcomes, career_site_meta)
    summary = total_summary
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
