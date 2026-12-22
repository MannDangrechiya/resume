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
        hr_email = emails[0] if emails else ""
        url = urls[0] if urls else (f"mailto:{hr_email}" if hr_email else "")

        if url:
            leads.append(
                {
                    "url": url,
                    "company": company,
                    "role": "Flutter / Mobile App Developer",
                    "source": "companies_xlsx",
                    "hr_email": hr_email,
                }
            )
    wb.close()
    return leads


def _scrape_public_boards(roles: Iterable[str], locations: Iterable[str]) -> list[dict[str, str]]:
    discovered: list[dict[str, str]] = []
    queries = [(r, loc) for r in list(roles)[:4] for loc in list(locations)[:6]]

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
                        if not any(k in lower_t for k in ("flutter", "android", "mobile", "dart")):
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
                            }
                        )
                except Exception as exc:
                    logger.warning("Discovery failed for %s (%s): %s", source, url, exc)

        browser.close()
    return discovered


def run_discovery(settings: Settings, max_new: int = 100) -> int:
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
        if insert_job_if_new(
            settings.db_path,
            url=item["url"],
            company=item.get("company", ""),
            role=item.get("role", ""),
            source=item.get("source", ""),
            hr_email=item.get("hr_email", ""),
        ):
            inserted += 1

    logger.info("Discovery complete: %d new jobs inserted.", inserted)
    return inserted
