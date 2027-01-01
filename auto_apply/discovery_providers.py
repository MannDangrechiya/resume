from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.parse
from abc import ABC, abstractmethod
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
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

DEFAULT_HTTP_LIMITS = httpx.Limits(max_connections=40, max_keepalive_connections=20)
_URL_CACHE_MAX_SIZE = 512
_URL_CACHE_LOCK = threading.Lock()
_URL_RESPONSE_CACHE: OrderedDict[str, httpx.Response] = OrderedDict()


def clear_url_cache() -> None:
    """Clear the in-memory URL response cache."""
    with _URL_CACHE_LOCK:
        _URL_RESPONSE_CACHE.clear()


def build_http_client(
    *,
    timeout: float = 15.0,
    headers: dict[str, str] | None = None,
    limits: httpx.Limits | None = None,
) -> httpx.Client:
    """Create a pooled httpx.Client with shared connection limits."""
    merged_headers = {"User-Agent": USER_AGENT}
    if headers:
        merged_headers.update(headers)
    return httpx.Client(
        headers=merged_headers,
        timeout=timeout,
        follow_redirects=True,
        limits=limits or DEFAULT_HTTP_LIMITS,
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
    salary_text: str = ""
    employment_type: str = ""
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
    outcome: str = ""
    error_category: str = ""
    retryable: bool = False
    raw_fetched: int = 0
    parsed_count: int = 0
    prefiltered_count: int = 0
    blocklist_matches: int = 0
    query_records: list[dict[str, Any]] = field(default_factory=list)
    site_outcomes: list[dict[str, Any]] = field(default_factory=list)
    stopped_early: bool = False


_BLOCKING_BODY_MARKERS = ("captcha", "verify you are human", "cloudflare", "access denied", "cf-turnstile", "g-recaptcha")


def classify_fetch_error(
    *,
    status_code: int = 0,
    exc: Exception | None = None,
    body: str = "",
) -> tuple[str, bool]:
    """Classify an HTTP status or exception into (error_category, retryable)."""
    if status_code in (403, 406):
        return f"HTTP_{status_code}_BLOCKED", False
    if status_code == 429:
        return "HTTP_429_RATE_LIMITED", False
    if status_code in (404, 410):
        return f"HTTP_{status_code}_NOT_FOUND", False
    if 500 <= status_code < 600:
        return f"HTTP_{status_code}_SERVER_ERROR", True
    if status_code and status_code != 200:
        return f"HTTP_{status_code}", False
    low_body = (body or "").lower()
    if any(m in low_body for m in _BLOCKING_BODY_MARKERS):
        return "CAPTCHA_OR_BOT_BLOCKED", False
    if exc is not None:
        msg = str(exc).lower()
        if isinstance(exc, httpx.TimeoutException) or "timeout" in msg or "timed out" in msg:
            return "TIMEOUT", True
        if isinstance(exc, httpx.TooManyRedirects) or "redirect" in msg:
            return "REDIRECT_ERROR", False
        if "ssl" in msg or "tls" in msg or "certificate" in msg:
            return "TLS_ERROR", True
        if "getaddrinfo" in msg or "name or service" in msg or "nodename" in msg or "dns" in msg:
            return "DNS_ERROR", True
        if isinstance(exc, (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError)):
            return "NETWORK_ERROR", True
        return f"EXCEPTION_{type(exc).__name__}", True
    return "UNKNOWN_ERROR", True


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
    if host.endswith(".keka.com") and host != "keka.com":
        return "keka", host.split(".")[0]
    if host.endswith(".freshteam.com") and host != "freshteam.com":
        return "freshteam", host.split(".")[0]
    if "zohorecruit." in host or "jobs.zoho." in host:
        return "zoho_recruit", host.split(".")[0]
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
    use_cache: bool = True,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """HTTP GET with bounded retry, exponential backoff, thread-safe response cache, and strict TLS verification."""
    cache_key = url if (use_cache and headers is None) else ""
    if cache_key and isinstance(client, httpx.Client):
        with _URL_CACHE_LOCK:
            cached = _URL_RESPONSE_CACHE.get(cache_key)
            if cached is not None:
                _URL_RESPONSE_CACHE.move_to_end(cache_key)
                return cached

    last_exc: Exception | None = None
    delay = base_delay
    for attempt in range(max_retries + 1):
        try:
            if min_interval_sec > 0 and attempt == 0:
                time.sleep(min_interval_sec)
            resp = client.get(url, headers=headers) if headers else client.get(url)
            if resp.status_code in (429, 502, 503, 504) and attempt < max_retries:
                logger.debug("Transient HTTP %d on %s; retrying in %.1fs", resp.status_code, url, delay)
                time.sleep(delay)
                delay *= 2
                continue
            if cache_key and isinstance(client, httpx.Client) and resp.status_code == 200:
                with _URL_CACHE_LOCK:
                    _URL_RESPONSE_CACHE[cache_key] = resp
                    _URL_RESPONSE_CACHE.move_to_end(cache_key)
                    while len(_URL_RESPONSE_CACHE) > _URL_CACHE_MAX_SIZE:
                        _URL_RESPONSE_CACHE.popitem(last=False)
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


BaseDiscoveryProvider = DiscoveryProvider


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
        http = client or build_http_client(timeout=self.timeout)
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
        http = client or build_http_client(timeout=self.timeout)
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
        http = client or build_http_client(timeout=self.timeout)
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
        http = client or build_http_client(timeout=self.timeout)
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
    """Extract structured JobPosting JSON-LD, HTML job links, and mailto HR emails from official career pages."""

    name = "official_career_page"
    _MAILTO_RE = re.compile(r"mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", re.IGNORECASE)
    _JOB_PATH_RE = re.compile(
        r"/(?:careers?|jobs?|open-positions?|openings?|positions?|vacancies|role|apply)/[^/?#]+",
        re.IGNORECASE,
    )
    _ASSET_EXT_RE = re.compile(r"\.(?:css|js|png|jpe?g|gif|svg|webp|ico|woff2?|pdf|zip)$", re.IGNORECASE)
    _GENERIC_NAV_TITLES = frozenset(
        {
            "careers",
            "career",
            "jobs",
            "open positions",
            "home",
            "about",
            "about us",
            "contact",
            "contact us",
            "privacy policy",
            "terms",
            "terms of service",
            "apply",
            "apply now",
            "view all",
            "learn more",
            "read more",
        }
    )

    def __init__(
        self,
        sites: list[dict[str, str]],
        timeout: float = 10.0,
        max_workers: int = 20,
        stop_on_block_threshold: int = 3,
    ) -> None:
        self.sites = sites
        self.timeout = timeout
        self.max_workers = max(1, min(20, int(max_workers)))
        self.stop_on_block_threshold = max(0, int(stop_on_block_threshold))

    @classmethod
    def _extract_hr_email(cls, soup: BeautifulSoup, raw_html: str) -> str:
        """Extract the best HR/careers mailto email from the page using regex."""
        candidates: list[str] = []
        for a in soup.select('a[href^="mailto:"]'):
            m = cls._MAILTO_RE.search(str(a.get("href") or ""))
            if m:
                candidates.append(m.group(1).strip().lower())
        for m in cls._MAILTO_RE.finditer(raw_html or ""):
            email = m.group(1).strip().lower()
            if email not in candidates:
                candidates.append(email)
        if not candidates:
            return ""
        for email in candidates:
            if any(k in email for k in ("hr", "career", "job", "recruit", "talent", "hiring", "people")):
                return email
        return candidates[0]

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
        hr_email = OfficialCareerPageProvider._extract_hr_email(soup, html or "")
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
                            hr_email=hr_email,
                            is_open=True,
                            source_evidence=f"jsonld_jobposting:{career_url}",
                        )
                    )

        if out:
            return out

        # 2. Fallback to HTML/DOM parsing when JSON-LD JobPosting is absent
        logger.info("No JSON-LD JobPosting found on %s; falling back to HTML/DOM parsing", career_url)
        seen_urls: set[str] = set()
        normalized_career = career_url.rstrip("/")

        for a in soup.select("a[href]"):
            href = str(a.get("href") or "").strip()
            if not href or href.startswith(("mailto:", "javascript:", "tel:", "#")):
                continue
            full_url = urllib.parse.urljoin(career_url, href)
            parsed = urllib.parse.urlparse(full_url)
            if parsed.scheme not in ("http", "https"):
                continue
            if full_url.rstrip("/") == normalized_career:
                continue
            if OfficialCareerPageProvider._ASSET_EXT_RE.search(parsed.path or ""):
                continue

            ats, _ = detect_ats_from_url(full_url)
            is_job_path = bool(OfficialCareerPageProvider._JOB_PATH_RE.search(parsed.path or ""))
            if not is_job_path and not ats:
                continue

            title = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            if len(title) < 3 or title.lower() in OfficialCareerPageProvider._GENERIC_NAV_TITLES:
                continue

            dedup_key = full_url.split("#")[0].rstrip("/")
            if dedup_key in seen_urls:
                continue
            seen_urls.add(dedup_key)

            out.append(
                DiscoveredVacancy(
                    company=comp_name,
                    title=title[:160],
                    source="official_career_html",
                    listing_url=full_url,
                    application_url=full_url,
                    official_company_url=official_url or career_url,
                    career_page_url=career_url,
                    company_domain=dom,
                    ats_provider=ats,
                    company_size=company_size,
                    is_mnc=is_mnc,
                    hr_email=hr_email,
                    is_open=True,
                    source_evidence=f"html_dom_fallback:{career_url}",
                )
            )

        if not out:
            logger.info("No specific jobs found on official career page %s (hr_email=%s)", career_url, hr_email or "none")
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        vacancies: list[DiscoveredVacancy] = []
        owns_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        valid_sites = [
            s for s in self.sites
            if (s.get("career_url") or s.get("official_url") or "").strip().startswith(("http://", "https://"))
        ]
        if not valid_sites:
            stats.outcome = "SKIPPED"
            if owns_client:
                http.close()
            return [], stats

        def _scan_site(site: dict[str, str]) -> dict[str, Any]:
            career_url = (site.get("career_url") or site.get("official_url") or "").strip()
            domain = (site.get("company_domain") or urllib.parse.urlparse(career_url).netloc).lower().removeprefix("www.")
            try:
                resp = fetch_with_retry(http, career_url, max_retries=0)
                if resp.status_code != 200:
                    cat, retryable = classify_fetch_error(status_code=resp.status_code, body=resp.text)
                    return {
                        "company_domain": domain,
                        "career_url": career_url,
                        "ok": False,
                        "vacancies": [],
                        "error": f"{career_url}: HTTP {resp.status_code}",
                        "error_category": cat,
                        "retryable": retryable,
                        "status_code": resp.status_code,
                        "blocked": resp.status_code in (403, 406, 429) or cat == "CAPTCHA_OR_BOT_BLOCKED",
                    }
                ctype = resp.headers.get("content-type", "").lower()
                if "text/html" not in ctype and "application/xhtml" not in ctype:
                    return {
                        "company_domain": domain,
                        "career_url": career_url,
                        "ok": False,
                        "vacancies": [],
                        "error": f"{career_url}: Non-HTML content-type ({ctype or 'unknown'})",
                        "error_category": "NON_HTML_RESPONSE",
                        "retryable": False,
                        "status_code": resp.status_code,
                        "blocked": False,
                    }
                cat_body, _ = classify_fetch_error(status_code=0, body=resp.text)
                if cat_body == "CAPTCHA_OR_BOT_BLOCKED":
                    return {
                        "company_domain": domain,
                        "career_url": career_url,
                        "ok": False,
                        "vacancies": [],
                        "error": f"{career_url}: CAPTCHA/bot block page",
                        "error_category": "CAPTCHA_OR_BOT_BLOCKED",
                        "retryable": False,
                        "status_code": resp.status_code,
                        "blocked": True,
                    }
                try:
                    parsed = self.parse_html(
                        resp.text,
                        career_url=str(resp.url),
                        company=site.get("company", ""),
                        official_url=site.get("official_url", ""),
                        company_size=site.get("company_size", "UNKNOWN"),
                        is_mnc=bool(site.get("is_mnc", False)),
                    )
                except Exception as parse_exc:
                    return {
                        "company_domain": domain,
                        "career_url": career_url,
                        "ok": False,
                        "vacancies": [],
                        "error": f"{career_url}: parse error: {parse_exc}",
                        "error_category": "PARSE_ERROR",
                        "retryable": False,
                        "status_code": resp.status_code,
                        "blocked": False,
                    }
                return {
                    "company_domain": domain,
                    "career_url": career_url,
                    "ok": True,
                    "vacancies": parsed,
                    "error": "",
                    "error_category": "",
                    "retryable": False,
                    "status_code": resp.status_code,
                    "blocked": False,
                }
            except Exception as exc:
                cat, retryable = classify_fetch_error(exc=exc)
                return {
                    "company_domain": domain,
                    "career_url": career_url,
                    "ok": False,
                    "vacancies": [],
                    "error": f"{career_url}: {exc}",
                    "error_category": cat,
                    "retryable": retryable,
                    "status_code": 0,
                    "blocked": False,
                }

        results: list[dict[str, Any]] = []
        blocked_count = 0
        try:
            if client is None and self.max_workers > 1 and len(valid_sites) > 1:
                workers = min(self.max_workers, len(valid_sites))
                idx = 0
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    while idx < len(valid_sites):
                        if self.stop_on_block_threshold > 0 and blocked_count >= self.stop_on_block_threshold:
                            stats.stopped_early = True
                            break
                        wave = valid_sites[idx : idx + workers]
                        idx += len(wave)
                        futs = [pool.submit(_scan_site, s) for s in wave]
                        for fut in futs:
                            res = fut.result()
                            results.append(res)
                            if res.get("blocked"):
                                blocked_count += 1
            else:
                for s in valid_sites:
                    if self.stop_on_block_threshold > 0 and blocked_count >= self.stop_on_block_threshold:
                        stats.stopped_early = True
                        break
                    res = _scan_site(s)
                    results.append(res)
                    if res.get("blocked"):
                        blocked_count += 1

            err_cats: dict[str, int] = {}
            for res in results:
                stats.companies_scanned += 1
                stats.site_outcomes.append(
                    {
                        "company_domain": res["company_domain"],
                        "career_url": res["career_url"],
                        "ok": res["ok"],
                        "listings": len(res["vacancies"]),
                        "error": res["error"],
                        "error_category": res["error_category"],
                        "retryable": res["retryable"],
                        "status_code": res["status_code"],
                    }
                )
                if res["error"]:
                    stats.errors.append(res["error"])
                    cat = res["error_category"] or "UNKNOWN_ERROR"
                    err_cats[cat] = err_cats.get(cat, 0) + 1
                    continue
                v_list = res["vacancies"]
                vacancies.extend(v_list)
                stats.listings_retrieved += len(v_list)
                stats.raw_fetched += len(v_list)
                stats.parsed_count += len(v_list)
                stats.last_success_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

            if err_cats:
                stats.error_category = max(err_cats.items(), key=lambda kv: kv[1])[0]
            if vacancies and not stats.errors:
                stats.outcome = "SUCCESS"
            elif vacancies and stats.errors:
                stats.outcome = "PARTIAL"
            elif not vacancies and not stats.errors:
                stats.outcome = "EMPTY"
            elif blocked_count > 0 and (stats.stopped_early or blocked_count >= len(stats.errors)):
                stats.outcome = "BLOCKED"
            else:
                stats.outcome = "ERROR"
        finally:
            if owns_client:
                http.close()
        return vacancies, stats


class SimplyHiredProvider(DiscoveryProvider):
    """Public SimplyHired India search + detail-page parser (`__NEXT_DATA__` + JSON-LD)."""

    name = "simplyhired_in"
    _SENIOR_PREFILTER_RE = re.compile(
        r"\b(senior|sr\.?|lead|architect|principal|staff|manager|head|3\+|4\+|5\+|6\+|7\+|8\+|"
        r"2\s*(?:y|yrs?|years?)?\s*(?:-|to|\+)\s*[3-9]\s*(?:y|yrs?|years?)|"
        r"[3-9]\s*(?:-|to|\+)\s*\d*\s*(?:y|yrs?|years?))\b",
        re.IGNORECASE,
    )
    _FLUTTER_PREFILTER_RE = re.compile(
        r"\b(flutter|dart|mobile\s*(?:app(?:lication)?\s*)?(?:dev|engineer)|android\s*(?:dev|engineer)|"
        r"cross[\s-]?platform|trainee\s+software|junior\s+software|react\s*native)\b",
        re.IGNORECASE,
    )

    def __init__(
        self,
        queries: list[tuple[str, str]],
        *,
        max_details: int = 150,
        max_pages: int = 1,
        max_queries: int | None = None,
        timeout: float = 15.0,
        delay_seconds: float = 0.3,
        skip_urls: set[str] | None = None,
        max_workers: int = 20,
    ) -> None:
        self.queries = list(queries[:max_queries]) if max_queries is not None else list(queries)
        self.max_details = max(1, int(max_details))
        self.max_pages = max(1, int(max_pages))
        self.max_queries = max_queries
        self.timeout = timeout
        self.delay_seconds = max(0.0, float(delay_seconds))
        self.skip_urls = {u.strip() for u in (skip_urls or set()) if u}
        self.max_workers = max(1, min(20, int(max_workers)))

    @staticmethod
    def extract_next_page_url(html: str, *, current_url: str) -> str:
        """Extract SimplyHired's actual next-page/cursor URL from HTML or __NEXT_DATA__."""
        soup = BeautifulSoup(html or "", "html.parser")
        for sel in (
            "a[aria-label*='Next' i]",
            "a[data-testid*='next' i]",
            "a.next-pagination",
            "a[href*='cursor=']",
        ):
            for el in soup.select(sel):
                href = (el.get("href") or "").strip()
                if not href or href.startswith(("#", "javascript:")):
                    continue
                full = urllib.parse.urljoin(current_url, href)
                if full != current_url:
                    return full

        nd = soup.select_one("script#__NEXT_DATA__")
        if nd and nd.string:
            try:
                pp = json.loads(nd.string).get("props", {}).get("pageProps", {}) or {}
                next_cur = str(pp.get("nextCursor") or "").strip()
                if not next_cur and isinstance(pp.get("pagination"), dict):
                    next_cur = str(pp["pagination"].get("nextCursor") or "").strip()
                    next_url = str(pp["pagination"].get("nextUrl") or "").strip()
                    if next_url:
                        return urllib.parse.urljoin(current_url, next_url)
                if next_cur:
                    parsed = urllib.parse.urlparse(current_url)
                    qs = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
                    qs["cursor"] = next_cur
                    return urllib.parse.urlunparse(
                        (parsed.scheme, parsed.netloc, parsed.path, "", urllib.parse.urlencode(qs), "")
                    )
            except Exception:
                pass
        return ""

    @staticmethod
    def parse_search_html(
        html: str,
        *,
        search_url: str,
        search_location: str = "",
    ) -> list[dict[str, Any]]:
        soup = BeautifulSoup(html or "", "html.parser")
        items: list[dict[str, Any]] = []
        seen_urls: set[str] = set()

        nd = soup.select_one("script#__NEXT_DATA__")
        if nd and nd.string:
            try:
                data = json.loads(nd.string)
                pp = data.get("props", {}).get("pageProps", {})
                for j in pp.get("jobs") or []:
                    if not isinstance(j, dict):
                        continue
                    job_key = str(j.get("jobKey") or "").strip()
                    title = str(j.get("title") or "").strip()
                    if not job_key or not title:
                        continue
                    listing_url = f"https://www.simplyhired.co.in/job/{job_key}"
                    if listing_url in seen_urls:
                        continue
                    seen_urls.add(listing_url)
                    rem_attrs = [str(x).lower() for x in (j.get("remoteAttributes") or [])]
                    loc = str(j.get("location") or search_location or "").strip()
                    workplace = "remote" if ("remote" in rem_attrs or "remote" in loc.lower()) else ""
                    items.append(
                        {
                            "job_key": job_key,
                            "listing_url": listing_url,
                            "title": title[:160],
                            "company": str(j.get("company") or "").strip(),
                            "location": loc,
                            "workplace_type": workplace,
                            "snippet": _strip_html(str(j.get("snippet") or "")),
                            "published_ts": int(j.get("dateOnIndeed") or 0) if str(j.get("dateOnIndeed") or "").isdigit() else 0,
                            "search_location": search_location,
                        }
                    )
            except Exception:
                pass

        if items:
            return items

        # Fallback: extract job links cleanly from HTML anchors
        for a in soup.select('a[href*="/job/"]'):
            href = (a.get("href") or "").strip()
            title = a.get_text(" ", strip=True)
            if not href or not title or len(title) < 4:
                continue
            full_url = urllib.parse.urljoin(search_url, href).split("?")[0]
            if "/job/" not in full_url or full_url in seen_urls:
                continue
            seen_urls.add(full_url)
            job_key = full_url.rstrip("/").split("/")[-1]
            items.append(
                {
                    "job_key": job_key,
                    "listing_url": full_url,
                    "title": title[:160],
                    "company": "",
                    "location": search_location,
                    "workplace_type": "remote" if "remote" in (search_location or "").lower() else "",
                    "snippet": "",
                    "published_ts": 0,
                    "search_location": search_location,
                }
            )
        return items

    @staticmethod
    def parse_detail_html(
        html: str,
        *,
        listing_url: str,
        fallback: dict[str, Any] | None = None,
    ) -> DiscoveredVacancy | None:
        fb = fallback or {}
        soup = BeautifulSoup(html or "", "html.parser")
        pp: dict[str, Any] = {}
        nd = soup.select_one("script#__NEXT_DATA__")
        if nd and nd.string:
            try:
                pp = json.loads(nd.string).get("props", {}).get("pageProps", {}) or {}
            except Exception:
                pp = {}

        jsonld: dict[str, Any] = {}
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                payload = json.loads(script.string or "{}")
                candidates = payload if isinstance(payload, list) else payload.get("@graph", [payload]) if isinstance(payload, dict) else []
                for item in candidates:
                    if isinstance(item, dict) and str(item.get("@type") or "").lower() == "jobposting":
                        jsonld = item
                        break
                if jsonld:
                    break
            except Exception:
                continue

        title = str(pp.get("jobTitle") or jsonld.get("title") or fb.get("title") or "").strip()
        if not title:
            return None

        hiring = jsonld.get("hiringOrganization") or {}
        ld_company = str(hiring.get("name") or "").strip() if isinstance(hiring, dict) else ""
        company = str(pp.get("employerName") or ld_company or fb.get("company") or "").strip()

        ld_loc = ""
        loc_raw = jsonld.get("jobLocation") or {}
        if isinstance(loc_raw, dict):
            addr = loc_raw.get("address") or {}
            if isinstance(addr, dict):
                ld_loc = ", ".join(
                    str(addr.get(k) or "").strip()
                    for k in ("addressLocality", "addressRegion", "addressCountry")
                    if addr.get(k)
                )
        location = str(pp.get("formattedLocation") or ld_loc or fb.get("location") or "").strip()

        ws_list = [str(x).lower() for x in (pp.get("workSettings") or [])]
        workplace_type = str(fb.get("workplace_type") or "")
        if "remote" in ws_list or str(jsonld.get("jobLocationType") or "").upper() == "TELECOMMUTE" or "remote" in location.lower():
            workplace_type = "remote"

        raw_desc = str(pp.get("jobDescriptionHtml") or jsonld.get("description") or "")
        description = _strip_html(raw_desc) if raw_desc else str(fb.get("snippet") or "")

        pub_ms = pp.get("datePublished") or pp.get("dateOnIndeed")
        published_at = str(jsonld.get("datePosted") or "").strip()
        if isinstance(pub_ms, (int, float)) and pub_ms > 0:
            published_at = time.strftime("%Y-%m-%d", time.gmtime(float(pub_ms) / 1000.0))

        is_open: bool | None = True
        if pp and (pp.get("jobFound") is False or pp.get("expired") is True):
            is_open = False

        job_key = str(pp.get("jobKey") or fb.get("job_key") or listing_url.rstrip("/").split("/")[-1]).strip()
        canonical_url = f"https://www.simplyhired.co.in/job/{job_key}" if job_key else listing_url

        ld_url = str(jsonld.get("url") or "").strip()
        application_url = canonical_url
        if ld_url.startswith(("http://", "https://")) and "/out?" not in ld_url and "/api/auth" not in ld_url:
            application_url = ld_url

        salary_text = str(pp.get("compensation") or "").strip()
        if not salary_text and isinstance(jsonld.get("baseSalary"), dict):
            val_obj = jsonld["baseSalary"].get("value") or {}
            if isinstance(val_obj, dict) and (val_obj.get("value") or val_obj.get("minValue")):
                curr = str(jsonld["baseSalary"].get("currency") or "")
                salary_text = f"{curr} {val_obj.get('value') or val_obj.get('minValue')}".strip()

        job_types_raw = pp.get("jobTypes") or jsonld.get("employmentType") or []
        if isinstance(job_types_raw, list):
            employment_type = ", ".join(str(x).strip() for x in job_types_raw if str(x).strip())
        else:
            employment_type = str(job_types_raw).strip()

        ats_provider, _ = detect_ats_from_url(application_url)
        evidence = f"simplyhired_detail:{job_key}" + (f";pub={published_at}" if published_at else "")
        return DiscoveredVacancy(
            company=company,
            title=title[:160],
            source="simplyhired_in",
            listing_url=canonical_url,
            application_url=application_url,
            ats_provider=ats_provider,
            location=location,
            workplace_type=workplace_type,
            description=description,
            published_at=published_at,
            salary_text=salary_text,
            employment_type=employment_type,
            is_open=is_open,
            source_evidence=evidence,
            raw_meta={"search_location": str(fb.get("search_location") or ""), "job_types": pp.get("jobTypes") or []},
        )

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        from concurrent.futures import ThreadPoolExecutor

        stats = ProviderStats(provider=self.name)
        owns_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        cards_by_url: dict[str, dict[str, Any]] = {}

        def _is_blocked(status_code: int, html_text: str) -> bool:
            if status_code in (403, 429):
                return True
            low = (html_text or "").lower()
            return any(m in low for m in ("verify you are human", "cf-turnstile", "g-recaptcha", "hcaptcha", "access denied")) and "__next_data__" not in low

        def _fetch_url(target_url: str, *, apply_delay: bool) -> tuple[int, str, str]:
            try:
                resp = fetch_with_retry(
                    http,
                    target_url,
                    min_interval_sec=self.delay_seconds if apply_delay else 0.0,
                    use_cache=(client is None),
                )
                return resp.status_code, resp.text, ""
            except Exception as exc:
                return 0, "", str(exc)

        def _fetch_detail(card: dict[str, Any]) -> tuple[dict[str, Any], int, str, str]:
            detail_url = card["listing_url"]
            try:
                dresp = fetch_with_retry(
                    http,
                    detail_url,
                    min_interval_sec=self.delay_seconds if self.delay_seconds > 0 else 0.0,
                    use_cache=(client is None),
                )
                return card, dresp.status_code, dresp.text, ""
            except Exception as exc:
                return card, 0, "", str(exc)

        try:
            eligible_detail_count = 0
            aborted_blocked = False
            for q_idx, (role, loc) in enumerate(self.queries, 1):
                if aborted_blocked or eligible_detail_count >= self.max_details:
                    break
                q_role = urllib.parse.quote_plus(role)
                q_loc = urllib.parse.quote_plus(loc)
                page_url = f"https://www.simplyhired.co.in/search?q={q_role}&l={q_loc}"
                consecutive_no_new = 0
                seen_page_urls: set[str] = set()

                for page_num in range(1, self.max_pages + 1):
                    if not page_url or page_url in seen_page_urls:
                        break
                    seen_page_urls.add(page_url)
                    stats.companies_scanned += 1
                    status_code, html_text, err = _fetch_url(page_url, apply_delay=(stats.companies_scanned > 1))
                    qid = f"sh_{q_idx}_p{page_num}"

                    if err:
                        stats.errors.append(f"{page_url}: {err}")
                        stats.error_category = stats.error_category or "NETWORK_ERROR"
                        stats.retryable = True
                        stats.query_records.append(
                            {
                                "query_id": qid,
                                "role_term": role,
                                "location_term": loc,
                                "endpoint_url": page_url,
                                "pages_requested": 1,
                                "pages_fetched": 0,
                                "outcome": "FAILED",
                                "error_category": "NETWORK_ERROR",
                                "retryable": True,
                                "stop_reason": "request_error",
                            }
                        )
                        break

                    if _is_blocked(status_code, html_text):
                        q_out = "RATE_LIMITED" if status_code == 429 else "BLOCKED"
                        stats.errors.append(f"{page_url}: {q_out} (HTTP {status_code})")
                        stats.error_category = stats.error_category or f"HTTP_{status_code or 'CAPTCHA'}"
                        stats.retryable = True
                        stats.query_records.append(
                            {
                                "query_id": qid,
                                "role_term": role,
                                "location_term": loc,
                                "endpoint_url": page_url,
                                "pages_requested": 1,
                                "pages_fetched": 0,
                                "outcome": q_out,
                                "error_category": stats.error_category,
                                "retryable": True,
                                "stop_reason": "blocked_or_captcha",
                            }
                        )
                        aborted_blocked = True
                        break

                    if status_code != 200:
                        stats.errors.append(f"{page_url}: HTTP {status_code}")
                        stats.error_category = stats.error_category or f"HTTP_{status_code}"
                        stats.retryable = status_code in (500, 502, 503, 504)
                        stats.query_records.append(
                            {
                                "query_id": qid,
                                "role_term": role,
                                "location_term": loc,
                                "endpoint_url": page_url,
                                "pages_requested": 1,
                                "pages_fetched": 0,
                                "outcome": "FAILED",
                                "error_category": f"HTTP_{status_code}",
                                "retryable": stats.retryable,
                                "stop_reason": f"http_{status_code}",
                            }
                        )
                        break

                    parsed_cards = self.parse_search_html(html_text, search_url=page_url, search_location=loc)
                    stats.raw_fetched += len(parsed_cards)
                    q_block = 0
                    q_prefilt = 0
                    q_unseen = 0
                    for card in parsed_cards:
                        url = card["listing_url"]
                        if url in self.skip_urls:
                            q_block += 1
                            continue
                        if url not in cards_by_url:
                            q_unseen += 1
                            cards_by_url[url] = card
                            if not self._FLUTTER_PREFILTER_RE.search(card.get("title") or "") or self._SENIOR_PREFILTER_RE.search(card.get("title") or ""):
                                q_prefilt += 1
                            else:
                                eligible_detail_count += 1
                        elif not self._FLUTTER_PREFILTER_RE.search(card.get("title") or "") or self._SENIOR_PREFILTER_RE.search(card.get("title") or ""):
                            q_prefilt += 1

                    stats.blocklist_matches += q_block
                    stats.prefiltered_count += q_prefilt

                    if q_unseen == 0:
                        consecutive_no_new += 1
                    else:
                        consecutive_no_new = 0

                    next_url = self.extract_next_page_url(html_text, current_url=page_url)
                    stop_reason = ""
                    if not parsed_cards:
                        stop_reason = "empty_page"
                    elif eligible_detail_count >= self.max_details:
                        stop_reason = "detail_budget_reached"
                    elif consecutive_no_new >= 2:
                        stop_reason = "consecutive_no_new_urls"
                    elif page_num >= self.max_pages:
                        stop_reason = "page_budget_reached"
                    elif not next_url:
                        stop_reason = "no_next_page"

                    stats.query_records.append(
                        {
                            "query_id": qid,
                            "role_term": role,
                            "location_term": loc,
                            "endpoint_url": page_url,
                            "pages_requested": 1,
                            "pages_fetched": 1,
                            "outcome": "SUCCESS" if parsed_cards else "EMPTY",
                            "raw_listings": len(parsed_cards),
                            "parsed_listings": len(parsed_cards),
                            "prefiltered_listings": q_prefilt,
                            "blocklist_matches": q_block,
                            "stop_reason": stop_reason,
                        }
                    )
                    if stop_reason:
                        break
                    page_url = next_url

            # Pre-filter obvious non-mobile, senior, and already-seen URLs before detail fetches
            filtered_cards = [
                c
                for c in cards_by_url.values()
                if c.get("listing_url") not in self.skip_urls
                and self._FLUTTER_PREFILTER_RE.search(c.get("title") or "")
                and not self._SENIOR_PREFILTER_RE.search(c.get("title") or "")
            ]
            filtered_cards.sort(
                key=lambda c: (
                    0 if any(k in (c.get("search_location") or "").lower() for k in ("ahmedabad", "gandhinagar", "gift")) else (
                        1 if any(k in (c.get("search_location") or "").lower() for k in ("surat", "vadodara", "rajkot", "gujarat")) else (
                            2 if "remote" in (c.get("search_location") or "").lower() else 3
                        )
                    ),
                    -int(c.get("published_ts") or 0),
                )
            )

            target_cards = filtered_cards[: self.max_details]
            if client is None and self.max_workers > 1 and len(target_cards) > 1:
                with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                    detail_results = list(pool.map(_fetch_detail, target_cards))
            else:
                detail_results = [_fetch_detail(c) for c in target_cards]

            vacancies: list[DiscoveredVacancy] = []
            for card, status_code, html_text, err in detail_results:
                detail_url = card["listing_url"]
                if err:
                    stats.errors.append(f"{detail_url}: {err}")
                    continue
                if status_code in (404, 410):
                    vac = DiscoveredVacancy(
                        company=card.get("company", ""),
                        title=card.get("title", ""),
                        source="simplyhired_in",
                        listing_url=detail_url,
                        application_url=detail_url,
                        location=card.get("location", ""),
                        workplace_type=card.get("workplace_type", ""),
                        description=card.get("snippet", ""),
                        is_open=False,
                        source_evidence=f"simplyhired_detail_http_{status_code}",
                    )
                    vacancies.append(vac)
                    continue
                if status_code != 200:
                    stats.errors.append(f"{detail_url}: HTTP {status_code}")
                    continue
                vac = self.parse_detail_html(html_text, listing_url=detail_url, fallback=card)
                if vac is not None:
                    vacancies.append(vac)
                    stats.listings_retrieved += 1
                    stats.parsed_count += 1
                    stats.last_success_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        finally:
            if owns_client:
                http.close()
        if not stats.outcome:
            if stats.errors and not vacancies:
                stats.outcome = "BLOCKED" if "403" in stats.error_category else ("RATE_LIMITED" if "429" in stats.error_category else "FAILED")
            elif stats.errors and vacancies:
                stats.outcome = "PARTIAL"
            elif vacancies:
                stats.outcome = "SUCCESS"
            else:
                stats.outcome = "EMPTY"
        return vacancies, stats


class KekaProvider(DiscoveryProvider):
    """Public Keka Hire embedjobs active listings provider (read-only JSON API)."""

    name = "keka"

    def __init__(self, boards: list[dict[str, str]], timeout: float = 12.0) -> None:
        self.boards = boards  # [{"slug": "webito", "company": "Webito Infotech", "official_url": "..."}]
        self.timeout = timeout

    @staticmethod
    def extract_portal_config(portal_html: str) -> tuple[str, str]:
        """Extract (identifier, portal_name) from Keka career portal HTML or `/ats/documents/...` script."""
        ident_m = re.search(r"identifier\s*:\s*['\"]([0-9a-f-]{16,})['\"]", portal_html or "", re.IGNORECASE)
        if not ident_m:
            ident_m = re.search(r"/ats/documents/([0-9a-f-]{16,})/careerportal/", portal_html or "", re.IGNORECASE)
        portal_m = re.search(r"portalName\s*:\s*['\"]([A-Za-z0-9_-]+)['\"]", portal_html or "", re.IGNORECASE)
        return (ident_m.group(1) if ident_m else ""), (portal_m.group(1) if portal_m else "default")

    @staticmethod
    def parse_response(
        items: list[dict[str, Any]],
        *,
        slug: str,
        company: str = "",
        official_url: str = "",
        company_size: str = "UNKNOWN",
        is_mnc: bool = False,
    ) -> list[DiscoveredVacancy]:
        out: list[DiscoveredVacancy] = []
        comp_name = company or slug.replace("-", " ").title()
        career_url = f"https://{slug}.keka.com/careers"
        dom = urllib.parse.urlparse(official_url).netloc.lower().removeprefix("www.") if official_url else f"{slug}.keka.com"

        for j in items or []:
            if not isinstance(j, dict):
                continue
            job_id = str(j.get("id") or "").strip()
            title = str(j.get("title") or "").strip()
            if not job_id or not title:
                continue
            listing_url = f"https://{slug}.keka.com/careers/jobdetails/{job_id}"
            locs = j.get("jobLocations") or []
            loc_parts: list[str] = []
            if isinstance(locs, list):
                for l in locs:
                    if isinstance(l, dict):
                        txt = ", ".join(str(l.get(k) or "").strip() for k in ("city", "state", "countryName") if l.get(k))
                        if txt:
                            loc_parts.append(txt)
            loc = " | ".join(loc_parts) or str(j.get("locationName") or "").strip()
            desc = _strip_html(str(j.get("description") or ""))
            pub = str(j.get("publishedDate") or j.get("createdOn") or "").strip()[:10]
            wp = "remote" if (j.get("isRemote") or "remote" in loc.lower()) else ""
            emp_type = str(j.get("jobTypeName") or "").strip()
            out.append(
                DiscoveredVacancy(
                    company=comp_name,
                    title=title,
                    source="keka_api",
                    listing_url=listing_url,
                    application_url=listing_url,
                    official_company_url=official_url or career_url,
                    career_page_url=career_url,
                    company_domain=dom,
                    ats_provider="keka",
                    ats_job_id=job_id,
                    location=loc,
                    workplace_type=wp,
                    description=desc,
                    published_at=pub,
                    employment_type=emp_type,
                    company_size=company_size,
                    is_mnc=is_mnc,
                    is_open=True,
                    source_evidence=f"keka_public_api:{slug}",
                )
            )
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        vacancies: list[DiscoveredVacancy] = []
        owns_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        try:
            for board in self.boards:
                slug = (board.get("slug") or "").strip()
                if not slug:
                    continue
                stats.companies_scanned += 1
                base_careers = f"https://{slug}.keka.com/careers"
                try:
                    resp = fetch_with_retry(http, base_careers)
                    if resp.status_code != 200:
                        stats.errors.append(f"{slug}: HTTP {resp.status_code}")
                        continue
                    ident, portal = self.extract_portal_config(resp.text)
                    doc_m = re.search(r"fetch\(\s*['\"](/ats/documents/[^'\"]+)['\"]", resp.text)
                    if doc_m and (not ident or portal == "default"):
                        doc_url = f"https://{slug}.keka.com{doc_m.group(1)}"
                        dresp = fetch_with_retry(http, doc_url)
                        if dresp.status_code == 200:
                            ident2, portal2 = self.extract_portal_config(dresp.text)
                            ident = ident2 or ident
                            portal = portal2 or portal
                    if not ident:
                        stats.errors.append(f"{slug}: Keka portal identifier not found")
                        continue
                    api_url = f"https://{slug}.keka.com/careers/api/embedjobs/{portal}/active/{ident}"
                    aresp = fetch_with_retry(http, api_url)
                    if aresp.status_code != 200:
                        stats.errors.append(f"{slug}: HTTP {aresp.status_code} on embedjobs")
                        continue
                    data = aresp.json()
                    parsed = self.parse_response(
                        data if isinstance(data, list) else (data.get("data") or []),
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
                all_stats.append(
                    ProviderStats(
                        provider=provider.name,
                        errors=[str(exc)],
                        outcome="FAILED",
                        error_category=type(exc).__name__,
                        retryable=True,
                    )
                )
        return all_vacancies, all_stats


EXPANSION_PROVIDERS: tuple[str, ...] = (
    "google_jobs",
    "naukri",
    "linkedin_jobs",
    "remotive",
    "remoteok",
    "weworkremotely",
    "workingnomads",
    "jobicy",
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "y", "on")


def build_expansion_providers(
    queries: list[tuple[str, str]] | None = None,
    *,
    include_naukri: bool | None = None,
    include_remotive: bool | None = None,
    include_remoteok: bool | None = None,
    include_weworkremotely: bool | None = None,
    include_workingnomads: bool | None = None,
    include_jobicy: bool | None = None,
    naukri_rate_limit_sec: float = 5.0,
) -> list[DiscoveryProvider]:
    """Build configured expansion providers without triggering unconfigured live calls."""
    from google_jobs_provider import GoogleJobsProvider
    from linkedin_jobs_provider import LinkedInJobsProvider
    from naukri_provider import NaukriProvider
    from remote_worldwide_providers import (
        JobicyProvider,
        WeWorkRemotelyProvider,
        WorkingNomadsProvider,
    )
    from remoteok_provider import RemoteOKProvider
    from remotive_provider import RemotiveProvider

    providers: list[DiscoveryProvider] = []
    if os.getenv("SERPAPI_KEY") or os.getenv("GOOGLE_JOBS_API_KEY"):
        providers.append(GoogleJobsProvider(queries=queries))

    naukri_enabled = (
        include_naukri
        if include_naukri is not None
        else os.getenv("ENABLE_NAUKRI_DISCOVERY", "").strip().lower() in ("1", "true", "yes")
    )
    if naukri_enabled:
        providers.append(NaukriProvider(queries=queries, rate_limit_sec=naukri_rate_limit_sec))

    if os.getenv("LINKEDIN_ACCESS_TOKEN"):
        providers.append(LinkedInJobsProvider(queries=queries))

    remotive_enabled = (
        include_remotive
        if include_remotive is not None
        else os.getenv("ENABLE_REMOTIVE_DISCOVERY", "").strip().lower() in ("1", "true", "yes")
    )
    if remotive_enabled:
        providers.append(RemotiveProvider())

    remoteok_enabled = (
        include_remoteok
        if include_remoteok is not None
        else os.getenv("ENABLE_REMOTEOK_DISCOVERY", "").strip().lower() in ("1", "true", "yes")
    )
    if remoteok_enabled:
        providers.append(RemoteOKProvider())

    # Worldwide-remote feeds: free, no API key. Default ON so fresh worldwide
    # Flutter/mobile postings are found even before any .env provider keys exist.
    ww_enabled = (
        include_weworkremotely
        if include_weworkremotely is not None
        else _env_bool("ENABLE_WEWORKREMOTELY_DISCOVERY", True)
    )
    if ww_enabled:
        providers.append(WeWorkRemotelyProvider())

    wn_enabled = (
        include_workingnomads
        if include_workingnomads is not None
        else _env_bool("ENABLE_WORKINGNOMADS_DISCOVERY", True)
    )
    if wn_enabled:
        providers.append(WorkingNomadsProvider())

    jobicy_enabled = (
        include_jobicy
        if include_jobicy is not None
        else _env_bool("ENABLE_JOBICY_DISCOVERY", True)
    )
    if jobicy_enabled:
        providers.append(JobicyProvider())

    return providers


def build_default_providers(
    *,
    greenhouse_boards: list[dict[str, str]] | None = None,
    lever_boards: list[dict[str, str]] | None = None,
    ashby_boards: list[dict[str, str]] | None = None,
    smartrecruiters_boards: list[dict[str, str]] | None = None,
    keka_boards: list[dict[str, str]] | None = None,
    career_sites: list[dict[str, str]] | None = None,
    simplyhired_queries: list[tuple[str, str]] | None = None,
    expansion_queries: list[tuple[str, str]] | None = None,
    include_expansion: bool = False,
) -> list[DiscoveryProvider]:
    """Build providers in priority order: ATS APIs -> Career Pages -> SimplyHired -> Expansion."""
    providers: list[DiscoveryProvider] = []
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
    if career_sites:
        providers.append(OfficialCareerPageProvider(career_sites))
    if simplyhired_queries:
        providers.append(SimplyHiredProvider(simplyhired_queries))
    if include_expansion:
        providers.extend(build_expansion_providers(queries=expansion_queries))
    return providers
