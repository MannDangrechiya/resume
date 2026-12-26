from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class DiscoveredVacancy:
    company: str
    title: str
    source: str
    listing_url: str
    application_url: str = ""
    official_company_url: str = ""
    career_page_url: str = ""
    company_domain: str = ""
    ats_provider: str = ""
    ats_job_id: str = ""
    location: str = ""
    workplace_type: str = ""  # remote | hybrid | onsite | ""
    description: str = ""
    published_at: str = ""
    company_size: str = "UNKNOWN"
    is_mnc: bool = False
    hr_email: str = ""
    is_open: bool | None = None
    source_evidence: str = ""
    raw_meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderStats:
    provider: str
    companies_scanned: int = 0
    listings_retrieved: int = 0
    errors: list[str] = field(default_factory=list)
    last_success_at: str = ""


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    if "<" not in raw:
        return re.sub(r"\s+", " ", raw).strip()
    soup = BeautifulSoup(raw, "html.parser")
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()


def detect_ats_from_url(url: str) -> tuple[str, str]:
    """Detect (ats_provider, slug) from a public ATS URL if recognizable."""
    raw = (url or "").strip()
    if not raw:
        return "", ""
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.netloc or "").lower().removeprefix("www.")
    parts = [p for p in (parsed.path or "").split("/") if p]

    if "boards.greenhouse.io" in host or "job-boards.greenhouse.io" in host:
        return "greenhouse", (parts[0] if parts else "")
    if "jobs.lever.co" in host:
        return "lever", (parts[0] if parts else "")
    if "jobs.ashbyhq.com" in host:
        return "ashby", (parts[0] if parts else "")
    if "myworkdayjobs.com" in host:
        return "workday", host.split(".")[0]
    if "smartrecruiters.com" in host:
        return "smartrecruiters", (parts[0] if parts else "")
    if "oraclecloud.com" in host or "taleo.net" in host:
        return "oracle", ""
    return "", ""


def fetch_with_retry(
    client: httpx.Client,
    url: str,
    *,
    max_retries: int = 2,
    base_delay: float = 0.8,
    min_interval_sec: float = 0.0,
) -> httpx.Response:
    """HTTP GET with bounded retry, exponential backoff, and strict TLS verification."""
    last_exc: Exception | None = None
    delay = base_delay
    for attempt in range(max_retries + 1):
        try:
            if min_interval_sec > 0 and attempt == 0:
                time.sleep(min_interval_sec)
            resp = client.get(url)
            if resp.status_code in (429, 502, 503, 504) and attempt < max_retries:
                logger.debug("Transient HTTP %d on %s; retrying in %.1fs", resp.status_code, url, delay)
                time.sleep(delay)
                delay *= 2
                continue
            return resp
        except (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError) as exc:
            last_exc = exc
            if attempt < max_retries:
                logger.debug("Network error on %s (%s); retrying in %.1fs", url, exc, delay)
                time.sleep(delay)
                delay *= 2
                continue
            raise
    if last_exc:
        raise last_exc
    raise RuntimeError(f"Failed to fetch {url}")


class DiscoveryProvider(ABC):
    name: str

    @abstractmethod
    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        """Return discovered vacancies and provider stats without raising fatal errors."""


class GreenhouseProvider(DiscoveryProvider):
    """Public Greenhouse Job Board API (read-only listings; no submission API used)."""

    name = "greenhouse"

    def __init__(self, boards: list[dict[str, str]], timeout: float = 10.0) -> None:
        self.boards = boards  # [{"slug": "...", "company": "...", "official_url": "...", "company_size": "..."}]
        self.timeout = timeout

    @staticmethod
    def parse_response(
        data: dict[str, Any],
        *,
        slug: str,
        company: str = "",
        official_url: str = "",
        company_size: str = "UNKNOWN",
        is_mnc: bool = False,
    ) -> list[DiscoveredVacancy]:
        jobs = data.get("jobs") or []
        out: list[DiscoveredVacancy] = []
        comp_name = company or slug.replace("-", " ").title()
        career_url = f"https://boards.greenhouse.io/{slug}"
        dom = urllib.parse.urlparse(official_url).netloc.lower().removeprefix("www.") if official_url else ""

        for j in jobs:
            job_id = str(j.get("id") or "").strip()
            title = str(j.get("title") or "").strip()
            abs_url = str(j.get("absolute_url") or "").strip()
            loc_obj = j.get("location") or {}
            loc = str(loc_obj.get("name") or "").strip() if isinstance(loc_obj, dict) else str(loc_obj).strip()
            content = _strip_html(str(j.get("content") or ""))
            updated = str(j.get("updated_at") or j.get("first_published") or "").strip()
            workplace = "remote" if "remote" in loc.lower() else ("hybrid" if "hybrid" in loc.lower() else "")

            if not title or not abs_url:
                continue
            out.append(
                DiscoveredVacancy(
                    company=comp_name,
                    title=title,
                    source="greenhouse_api",
                    listing_url=abs_url,
                    application_url=abs_url,
                    official_company_url=official_url,
                    career_page_url=career_url,
                    company_domain=dom,
                    ats_provider="greenhouse",
                    ats_job_id=job_id,
                    location=loc,
                    workplace_type=workplace,
                    description=content,
                    published_at=updated,
                    company_size=company_size,
                    is_mnc=is_mnc,
                    is_open=True,
                    source_evidence=f"greenhouse_public_api:{slug}",
                )
            )
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        vacancies: list[DiscoveredVacancy] = []
        owns_client = client is None
        http = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=self.timeout, follow_redirects=True)
        try:
            for board in self.boards:
                slug = (board.get("slug") or "").strip()
                if not slug:
                    continue
                stats.companies_scanned += 1
                api_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
                try:
                    resp = fetch_with_retry(http, api_url)
                    if resp.status_code != 200:
                        stats.errors.append(f"{slug}: HTTP {resp.status_code}")
                        continue
                    parsed = self.parse_response(
                        resp.json(),
                        slug=slug,
                        company=board.get("company", ""),
                        official_url=board.get("official_url", ""),
                        company_size=board.get("company_size", "UNKNOWN"),
                        is_mnc=bool(board.get("is_mnc", False)),
                    )
                    vacancies.extend(parsed)
                    stats.listings_retrieved += len(parsed)
                    stats.last_success_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                except Exception as exc:
                    stats.errors.append(f"{slug}: {exc}")
        finally:
            if owns_client:
                http.close()
        return vacancies, stats


class LeverProvider(DiscoveryProvider):
    """Public Lever Postings API (read-only listings; no submission API used)."""

    name = "lever"

    def __init__(self, boards: list[dict[str, str]], timeout: float = 10.0) -> None:
        self.boards = boards
        self.timeout = timeout

    @staticmethod
    def parse_response(
        data: list[dict[str, Any]],
        *,
        slug: str,
        company: str = "",
        official_url: str = "",
        company_size: str = "UNKNOWN",
        is_mnc: bool = False,
    ) -> list[DiscoveredVacancy]:
        out: list[DiscoveredVacancy] = []
        comp_name = company or slug.replace("-", " ").title()
        career_url = f"https://jobs.lever.co/{slug}"
        dom = urllib.parse.urlparse(official_url).netloc.lower().removeprefix("www.") if official_url else ""

        for j in data or []:
            job_id = str(j.get("id") or "").strip()
            title = str(j.get("text") or "").strip()
            hosted_url = str(j.get("hostedUrl") or "").strip()
            apply_url = str(j.get("applyUrl") or hosted_url).strip()
            cats = j.get("categories") or {}
            loc = str(cats.get("location") or "").strip() if isinstance(cats, dict) else ""
            workplace = str(j.get("workplaceType") or "").strip().lower()
            desc = _strip_html(str(j.get("descriptionPlain") or j.get("description") or ""))
            lists_text = " ".join(
                f"{lst.get('text', '')} {_strip_html(str(lst.get('content') or ''))}"
                for lst in (j.get("lists") or [])
                if isinstance(lst, dict)
            )
            full_desc = f"{desc} {lists_text}".strip()
            created = str(j.get("createdAt") or "").strip()

            if not title or not hosted_url:
                continue
            out.append(
                DiscoveredVacancy(
                    company=comp_name,
                    title=title,
                    source="lever_api",
                    listing_url=hosted_url,
                    application_url=apply_url,
                    official_company_url=official_url,
                    career_page_url=career_url,
                    company_domain=dom,
                    ats_provider="lever",
                    ats_job_id=job_id,
                    location=loc,
                    workplace_type=workplace,
                    description=full_desc,
                    published_at=created,
                    company_size=company_size,
                    is_mnc=is_mnc,
                    is_open=True,
                    source_evidence=f"lever_public_api:{slug}",
                )
            )
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        vacancies: list[DiscoveredVacancy] = []
        owns_client = client is None
        http = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=self.timeout, follow_redirects=True)
        try:
            for board in self.boards:
                slug = (board.get("slug") or "").strip()
                if not slug:
                    continue
                stats.companies_scanned += 1
                api_url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
                try:
                    resp = fetch_with_retry(http, api_url)
                    if resp.status_code != 200:
                        stats.errors.append(f"{slug}: HTTP {resp.status_code}")
                        continue
                    parsed = self.parse_response(
                        resp.json(),
                        slug=slug,
                        company=board.get("company", ""),
                        official_url=board.get("official_url", ""),
                        company_size=board.get("company_size", "UNKNOWN"),
                        is_mnc=bool(board.get("is_mnc", False)),
                    )
                    vacancies.extend(parsed)
                    stats.listings_retrieved += len(parsed)
                    stats.last_success_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                except Exception as exc:
                    stats.errors.append(f"{slug}: {exc}")
        finally:
            if owns_client:
                http.close()
        return vacancies, stats


class AshbyProvider(DiscoveryProvider):
    """Public Ashby Job Board Posting API (read-only listings; no submission API used)."""

    name = "ashby"

    def __init__(self, boards: list[dict[str, str]], timeout: float = 10.0) -> None:
        self.boards = boards
        self.timeout = timeout

    @staticmethod
    def parse_response(
        data: dict[str, Any],
        *,
        slug: str,
        company: str = "",
        official_url: str = "",
        company_size: str = "UNKNOWN",
        is_mnc: bool = False,
    ) -> list[DiscoveredVacancy]:
        jobs = data.get("jobs") or []
        out: list[DiscoveredVacancy] = []
        comp_name = company or slug.replace("-", " ").title()
        career_url = f"https://jobs.ashbyhq.com/{slug}"
        dom = urllib.parse.urlparse(official_url).netloc.lower().removeprefix("www.") if official_url else ""

        for j in jobs:
            job_id = str(j.get("id") or "").strip()
            title = str(j.get("title") or "").strip()
            job_url = str(j.get("jobUrl") or "").strip()
            apply_url = str(j.get("applyUrl") or job_url).strip()
            loc = str(j.get("location") or "").strip()
            is_remote = bool(j.get("isRemote", False))
            workplace = "remote" if is_remote else str(j.get("workplaceType") or "").strip().lower()
            desc = _strip_html(str(j.get("descriptionPlain") or j.get("descriptionHtml") or ""))
            published = str(j.get("publishedAt") or "").strip()
            is_listed = j.get("isListed", True)

            if not title or not job_url:
                continue
            out.append(
                DiscoveredVacancy(
                    company=comp_name,
                    title=title,
                    source="ashby_api",
                    listing_url=job_url,
                    application_url=apply_url,
                    official_company_url=official_url,
                    career_page_url=career_url,
                    company_domain=dom,
                    ats_provider="ashby",
                    ats_job_id=job_id,
                    location=loc,
                    workplace_type=workplace,
                    description=desc,
                    published_at=published,
                    company_size=company_size,
                    is_mnc=is_mnc,
                    is_open=bool(is_listed),
                    source_evidence=f"ashby_public_api:{slug}",
                )
            )
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        vacancies: list[DiscoveredVacancy] = []
        owns_client = client is None
        http = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=self.timeout, follow_redirects=True)
        try:
            for board in self.boards:
                slug = (board.get("slug") or "").strip()
                if not slug:
                    continue
                stats.companies_scanned += 1
                api_url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
                try:
                    resp = fetch_with_retry(http, api_url)
                    if resp.status_code != 200:
                        stats.errors.append(f"{slug}: HTTP {resp.status_code}")
                        continue
                    parsed = self.parse_response(
                        resp.json(),
                        slug=slug,
                        company=board.get("company", ""),
                        official_url=board.get("official_url", ""),
                        company_size=board.get("company_size", "UNKNOWN"),
                        is_mnc=bool(board.get("is_mnc", False)),
                    )
                    vacancies.extend(parsed)
                    stats.listings_retrieved += len(parsed)
                    stats.last_success_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                except Exception as exc:
                    stats.errors.append(f"{slug}: {exc}")
        finally:
            if owns_client:
                http.close()
        return vacancies, stats


class SmartRecruitersProvider(DiscoveryProvider):
    """Public SmartRecruiters Posting API (read-only listings; no submission API used).

    Note: Workday and Oracle Recruiting do not expose a uniform, documented, unauthenticated
    public JSON listing API; those remain URL-detected / JSON-LD fallback only.
    """

    name = "smartrecruiters"

    def __init__(self, boards: list[dict[str, str]], timeout: float = 10.0) -> None:
        self.boards = boards
        self.timeout = timeout

    @staticmethod
    def parse_response(
        data: dict[str, Any],
        *,
        slug: str,
        company: str = "",
        official_url: str = "",
        company_size: str = "UNKNOWN",
        is_mnc: bool = False,
    ) -> list[DiscoveredVacancy]:
        content = data.get("content") or []
        out: list[DiscoveredVacancy] = []
        comp_name = company or slug.replace("-", " ").title()
        career_url = f"https://careers.smartrecruiters.com/{slug}"
        dom = urllib.parse.urlparse(official_url).netloc.lower().removeprefix("www.") if official_url else ""

        for j in content:
            job_id = str(j.get("id") or "").strip()
            title = str(j.get("name") or "").strip()
            ref = str(j.get("ref") or "").strip()
            loc_obj = j.get("location") or {}
            loc_parts = []
            if isinstance(loc_obj, dict):
                for k in ("city", "region", "country"):
                    if loc_obj.get(k):
                        loc_parts.append(str(loc_obj[k]).strip())
                is_remote = bool(loc_obj.get("remote", False))
            else:
                is_remote = False
            loc = ", ".join(loc_parts)
            workplace = "remote" if is_remote else ""
            released = str(j.get("releasedDate") or "").strip()
            listing_url = f"https://jobs.smartrecruiters.com/{slug}/{job_id}" if job_id else ref

            if not title or not listing_url:
                continue
            out.append(
                DiscoveredVacancy(
                    company=comp_name,
                    title=title,
                    source="smartrecruiters_api",
                    listing_url=listing_url,
                    application_url=listing_url,
                    official_company_url=official_url,
                    career_page_url=career_url,
                    company_domain=dom,
                    ats_provider="smartrecruiters",
                    ats_job_id=job_id,
                    location=loc,
                    workplace_type=workplace,
                    description="",
                    published_at=released,
                    company_size=company_size,
                    is_mnc=is_mnc,
                    is_open=True,
                    source_evidence=f"smartrecruiters_public_api:{slug}",
                )
            )
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        vacancies: list[DiscoveredVacancy] = []
        owns_client = client is None
        http = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=self.timeout, follow_redirects=True)
        try:
            for board in self.boards:
                slug = (board.get("slug") or "").strip()
                if not slug:
                    continue
                stats.companies_scanned += 1
                api_url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
                try:
                    resp = fetch_with_retry(http, api_url)
                    if resp.status_code != 200:
                        stats.errors.append(f"{slug}: HTTP {resp.status_code}")
                        continue
                    parsed = self.parse_response(
                        resp.json(),
                        slug=slug,
                        company=board.get("company", ""),
                        official_url=board.get("official_url", ""),
                        company_size=board.get("company_size", "UNKNOWN"),
                        is_mnc=bool(board.get("is_mnc", False)),
                    )
                    vacancies.extend(parsed)
                    stats.listings_retrieved += len(parsed)
                    stats.last_success_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                except Exception as exc:
                    stats.errors.append(f"{slug}: {exc}")
        finally:
            if owns_client:
                http.close()
        return vacancies, stats


class OfficialCareerPageProvider(DiscoveryProvider):
    """Extract structured JobPosting JSON-LD and ATS links from official company career pages."""

    name = "official_career_page"

    def __init__(self, sites: list[dict[str, str]], timeout: float = 10.0) -> None:
        self.sites = sites
        self.timeout = timeout

    @staticmethod
    def parse_html(
        html: str,
        *,
        career_url: str,
        company: str = "",
        official_url: str = "",
        company_size: str = "UNKNOWN",
        is_mnc: bool = False,
    ) -> list[DiscoveredVacancy]:
        soup = BeautifulSoup(html or "", "html.parser")
        dom = urllib.parse.urlparse(official_url or career_url).netloc.lower().removeprefix("www.")
        comp_name = company or (dom.split(".")[0].replace("-", " ").title() if dom else "")
        out: list[DiscoveredVacancy] = []

        # 1. Schema.org JobPosting JSON-LD (authoritative structured data on official career pages)
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                payload = json.loads(script.string or "{}")
            except Exception:
                continue
            items = payload if isinstance(payload, list) else payload.get("@graph", [payload]) if isinstance(payload, dict) else []
            for item in items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("@type") or "").lower() != "jobposting":
                    continue
                title = str(item.get("title") or "").strip()
                desc = _strip_html(str(item.get("description") or ""))
                url = str(item.get("url") or career_url).strip()
                date_posted = str(item.get("datePosted") or "").strip()
                hiring = item.get("hiringOrganization") or {}
                org_name = str(hiring.get("name") or comp_name).strip() if isinstance(hiring, dict) else comp_name
                loc_raw = item.get("jobLocation") or {}
                loc = ""
                if isinstance(loc_raw, dict):
                    addr = loc_raw.get("address") or {}
                    if isinstance(addr, dict):
                        loc = ", ".join(
                            str(addr.get(k) or "").strip()
                            for k in ("addressLocality", "addressRegion", "addressCountry")
                            if addr.get(k)
                        )
                workplace = "remote" if str(item.get("jobLocationType") or "").upper() == "TELECOMMUTE" else ""
                ats, _ = detect_ats_from_url(url)
                if title:
                    out.append(
                        DiscoveredVacancy(
                            company=org_name,
                            title=title,
                            source="official_career_jsonld",
                            listing_url=url,
                            application_url=url,
                            official_company_url=official_url or career_url,
                            career_page_url=career_url,
                            company_domain=dom,
                            ats_provider=ats,
                            location=loc,
                            workplace_type=workplace,
                            description=desc,
                            published_at=date_posted,
                            company_size=company_size,
                            is_mnc=is_mnc,
                            is_open=True,
                            source_evidence=f"jsonld_jobposting:{career_url}",
                        )
                    )
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        vacancies: list[DiscoveredVacancy] = []
        owns_client = client is None
        http = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=self.timeout, follow_redirects=True)
        try:
            for site in self.sites:
                career_url = (site.get("career_url") or site.get("official_url") or "").strip()
                if not career_url.startswith(("http://", "https://")):
                    continue
                stats.companies_scanned += 1
                try:
                    resp = fetch_with_retry(http, career_url)
                    if resp.status_code != 200 or "text/html" not in resp.headers.get("content-type", ""):
                        stats.errors.append(f"{career_url}: HTTP {resp.status_code}")
                        continue
                    parsed = self.parse_html(
                        resp.text,
                        career_url=str(resp.url),
                        company=site.get("company", ""),
                        official_url=site.get("official_url", ""),
                        company_size=site.get("company_size", "UNKNOWN"),
                        is_mnc=bool(site.get("is_mnc", False)),
                    )
                    vacancies.extend(parsed)
                    stats.listings_retrieved += len(parsed)
                    stats.last_success_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                except Exception as exc:
                    stats.errors.append(f"{career_url}: {exc}")
        finally:
            if owns_client:
                http.close()
        return vacancies, stats


class ProviderRegistry:
    """Runs multiple discovery providers with strict per-provider error isolation."""

    def __init__(self, providers: list[DiscoveryProvider]) -> None:
        self.providers = providers

    def run_all(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], list[ProviderStats]]:
        all_vacancies: list[DiscoveredVacancy] = []
        all_stats: list[ProviderStats] = []
        for provider in self.providers:
            try:
                vacs, stats = provider.discover(client=client)
                all_vacancies.extend(vacs)
                all_stats.append(stats)
            except Exception as exc:
                logger.warning("Provider %s failed (isolated): %s", provider.name, exc)
                all_stats.append(ProviderStats(provider=provider.name, errors=[str(exc)]))
        return all_vacancies, all_stats
