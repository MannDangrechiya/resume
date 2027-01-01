from __future__ import annotations

import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from discovery_providers import (
    BaseDiscoveryProvider,
    DiscoveredVacancy,
    ProviderStats,
    build_http_client,
    detect_ats_from_url,
    fetch_with_retry,
)

logger = logging.getLogger(__name__)

MOBILE_KEYWORDS: tuple[str, ...] = ("flutter", "dart", "android", "mobile", "ios")
LOCATION_KEYWORDS: tuple[str, ...] = ("worldwide", "anywhere", "global", "india", "remote")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html_text(value: str, limit: int = 12000) -> str:
    text = _TAG_RE.sub(" ", value or "")
    text = re.sub(r"\s+", " ", text).strip()
    # Feeds occasionally carry a contact email/phone in the body; drop emails
    # so downstream mailers never treat body text as an application target.
    text = _EMAIL_RE.sub("", text)
    return text[:limit]


def _matches_mobile(title: str, description: str, tags: Any = None) -> bool:
    tag_text = " ".join(str(t) for t in (tags or [])) if isinstance(tags, (list, tuple)) else str(tags or "")
    hay = f"{title} {description[:2000]} {tag_text}".lower()
    return any(re.search(rf"\b{re.escape(kw)}\b", hay) for kw in MOBILE_KEYWORDS)


def _salary_text(item: dict[str, Any]) -> str:
    lo = item.get("salary_min") or item.get("min_salary") or item.get("salary_from")
    hi = item.get("salary_max") or item.get("max_salary") or item.get("salary_to")
    cur = item.get("salary_currency") or item.get("currency") or ""
    try:
        lo_i = int(lo) if lo else 0
        hi_i = int(hi) if hi else 0
    except (TypeError, ValueError):
        return ""
    if lo_i and hi_i:
        return f"{cur} {lo_i:,} - {hi_i:,}".strip()
    if lo_i:
        return f"{cur} {lo_i:,}+".strip()
    if hi_i:
        return f"Up to {cur} {hi_i:,}".strip()
    raw = str(item.get("salary") or "").strip()
    return raw[:120]


def _iso_from_rfc822(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
        if dt is None:
            return ""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return ""


def _first_text(parent: ET.Element, tag: str) -> str:
    el = parent.find(tag)
    if el is None:
        # namespaced fallback
        for child in parent:
            if child.tag.split("}")[-1] == tag:
                el = child
                break
    return (el.text or "").strip() if el is not None and el.text else ""


def _finalize_stats(stats: ProviderStats, vacancies: list[DiscoveredVacancy]) -> ProviderStats:
    stats.listings_retrieved = len(vacancies)
    stats.parsed_count = len(vacancies)
    if stats.errors and not vacancies:
        stats.outcome = "FAILED"
    elif stats.errors and vacancies:
        stats.outcome = "PARTIAL"
    elif vacancies:
        stats.outcome = "SUCCESS"
    else:
        stats.outcome = "EMPTY"
    if vacancies or not stats.errors:
        stats.last_success_at = "ok"
    if not stats.query_records:
        stats.query_records.append(
            {
                "query_id": f"{stats.provider}_1",
                "outcome": stats.outcome,
                "listings_retrieved": len(vacancies),
                "errors": stats.errors[:5],
            }
        )
    return stats


class WeWorkRemotelyProvider(BaseDiscoveryProvider):
    """We Work Remotely public RSS feed (programming category). No key needed.

    Feed: https://weworkremotely.com/categories/remote-programming-jobs.rss
    Attribution to We Work Remotely is required by their feed terms; listings
    keep the weworkremotely.com URL as the apply link.
    """

    name = "weworkremotely"
    _FEED_URL = "https://weworkremotely.com/categories/remote-programming-jobs.rss"

    def __init__(self, *, limit: int = 50, timeout: float = 15.0, feed_url: str | None = None) -> None:
        self.limit = max(1, int(limit))
        self.timeout = timeout
        self.feed_url = feed_url or self._FEED_URL

    @staticmethod
    def parse_response(xml_text: str) -> tuple[list[DiscoveredVacancy], int]:
        """Parse WWR RSS text into vacancies; returns (vacancies, raw_item_count)."""
        try:
            root = ET.fromstring(xml_text or "")
        except ET.ParseError:
            return [], 0
        items = root.findall(".//item")
        out: list[DiscoveredVacancy] = []
        for item in items:
            title = _first_text(item, "title")
            link = _first_text(item, "link")
            guid = _first_text(item, "guid") or link
            company = _first_text(item, "company")
            if not company:
                # WWR titles are usually "Role at Company"
                m = re.split(r"\s+at\s+", title, maxsplit=1)
                if len(m) == 2:
                    title, company = m[0].strip(), m[1].strip()
            description = _strip_html_text(_first_text(item, "description"))
            region = _first_text(item, "region") or "Worldwide"
            if not title or not link:
                continue
            if not _matches_mobile(title, description):
                continue
            ats_provider, _ = detect_ats_from_url(link)
            out.append(
                DiscoveredVacancy(
                    company=company or "Unknown",
                    title=title,
                    source="weworkremotely",
                    listing_url=link,
                    application_url=link,
                    ats_provider=ats_provider,
                    ats_job_id=guid,
                    location=region,
                    workplace_type="remote",
                    description=description,
                    published_at=_iso_from_rfc822(_first_text(item, "pubDate")),
                    employment_type=_first_text(item, "type") or "full_time",
                    source_evidence="weworkremotely_rss",
                    raw_meta={"region": region, "category": "programming"},
                )
            )
        return out, len(items)

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name, companies_scanned=1)
        vacancies: list[DiscoveredVacancy] = []
        own_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        try:
            resp = fetch_with_retry(http, self.feed_url, min_interval_sec=1.0)
            resp.raise_for_status()
            vacancies, raw_count = self.parse_response(resp.text or "")
            stats.raw_fetched = raw_count
            stats.prefiltered_count = max(0, raw_count - len(vacancies))
            vacancies = vacancies[: self.limit]
        except Exception as exc:
            stats.errors.append(f"WeWorkRemotely: {exc}")
            stats.error_category = stats.error_category or type(exc).__name__
            stats.retryable = True
        finally:
            if own_client:
                http.close()
        return vacancies, _finalize_stats(stats, vacancies)


class WorkingNomadsProvider(BaseDiscoveryProvider):
    """Working Nomads public JSON feed. No key needed.

    Feed: https://www.workingnomads.com/api/exposed_jobs/
    Returns a JSON list of the newest postings (small, ~tens of jobs).
    """

    name = "workingnomads"
    _API_ENDPOINT = "https://www.workingnomads.com/api/exposed_jobs/"

    def __init__(self, *, limit: int = 50, timeout: float = 15.0, endpoint_url: str | None = None) -> None:
        self.limit = max(1, int(limit))
        self.timeout = timeout
        self.endpoint_url = endpoint_url or self._API_ENDPOINT

    @staticmethod
    def parse_response(payload: Any) -> tuple[list[DiscoveredVacancy], int]:
        items = payload if isinstance(payload, list) else []
        out: list[DiscoveredVacancy] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            company = str(item.get("company_name") or item.get("company") or "").strip()
            url = str(item.get("url") or item.get("apply_url") or "").strip()
            if not title or not company or not url:
                continue
            description = _strip_html_text(str(item.get("description") or ""))
            tags = item.get("tags") or []
            if not _matches_mobile(title, description, tags):
                continue
            location = str(item.get("location") or item.get("country") or "Worldwide").strip() or "Worldwide"
            if not any(k in location.lower() for k in LOCATION_KEYWORDS):
                location = "Worldwide"
            ats_provider, _ = detect_ats_from_url(url)
            out.append(
                DiscoveredVacancy(
                    company=company,
                    title=title,
                    source="workingnomads",
                    listing_url=url,
                    application_url=url,
                    ats_provider=ats_provider,
                    ats_job_id=str(item.get("id") or ""),
                    location=location,
                    workplace_type="remote",
                    description=description,
                    published_at=str(item.get("pub_date") or item.get("date") or "").strip(),
                    salary_text=_salary_text(item),
                    employment_type=str(item.get("category") or item.get("job_type") or "").strip(),
                    source_evidence="workingnomads_api",
                    raw_meta={"tags": tags, "category": item.get("category") or ""},
                )
            )
        return out, len(items)

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name, companies_scanned=1)
        vacancies: list[DiscoveredVacancy] = []
        own_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        try:
            resp = fetch_with_retry(http, self.endpoint_url, use_cache=False)
            resp.raise_for_status()
            payload = resp.json()
            vacancies, raw_count = self.parse_response(payload)
            stats.raw_fetched = raw_count
            stats.prefiltered_count = max(0, raw_count - len(vacancies))
            vacancies = vacancies[: self.limit]
        except Exception as exc:
            stats.errors.append(f"WorkingNomads: {exc}")
            stats.error_category = stats.error_category or type(exc).__name__
            stats.retryable = True
        finally:
            if own_client:
                http.close()
        return vacancies, _finalize_stats(stats, vacancies)


class JobicyProvider(BaseDiscoveryProvider):
    """Jobicy public JSON API (documented, no key). Remote tech jobs, last 7 days.

    API: https://jobicy.com/api/jobs?count=50&geo=remote&industry=marketing
    We query the general remote feed and filter client-side for mobile roles,
    which keeps one call instead of many industry calls.
    """

    name = "jobicy"
    _API_ENDPOINT = "https://jobicy.com/api/jobs"

    def __init__(self, *, limit: int = 50, timeout: float = 15.0, endpoint_url: str | None = None) -> None:
        self.limit = max(1, int(limit))
        self.timeout = timeout
        self.endpoint_url = endpoint_url or self._API_ENDPOINT

    @staticmethod
    def parse_response(payload: Any) -> tuple[list[DiscoveredVacancy], int]:
        jobs = payload.get("jobs") if isinstance(payload, dict) else []
        if not isinstance(jobs, list):
            jobs = []
        out: list[DiscoveredVacancy] = []
        for item in jobs:
            if not isinstance(item, dict):
                continue
            title = str(item.get("jobTitle") or item.get("title") or "").strip()
            company = str(item.get("companyName") or item.get("company") or "").strip()
            url = str(item.get("url") or item.get("jobLink") or "").strip()
            if not title or not company or not url:
                continue
            description = _strip_html_text(str(item.get("jobDescription") or item.get("description") or ""))
            tags = item.get("tags") or []
            if not _matches_mobile(title, description, tags):
                continue
            location = str(item.get("jobGeo") or item.get("location") or "Worldwide").strip() or "Worldwide"
            ats_provider, _ = detect_ats_from_url(url)
            apply_url = str(item.get("jobLink") or url).strip() or url
            out.append(
                DiscoveredVacancy(
                    company=company,
                    title=title,
                    source="jobicy",
                    listing_url=url,
                    application_url=apply_url,
                    ats_provider=ats_provider,
                    ats_job_id=str(item.get("id") or ""),
                    location=location,
                    workplace_type="remote",
                    description=description,
                    published_at=str(item.get("pubDate") or item.get("date") or "").strip(),
                    salary_text=_salary_text(item),
                    employment_type=str(item.get("jobType") or item.get("job_type") or "").strip(),
                    source_evidence="jobicy_api",
                    raw_meta={"tags": tags, "industry": item.get("industry") or ""},
                )
            )
        return out, len(jobs)

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name, companies_scanned=1)
        vacancies: list[DiscoveredVacancy] = []
        own_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        params = urllib.parse.urlencode({"count": str(self.limit), "geo": "remote"})
        try:
            resp = fetch_with_retry(http, f"{self.endpoint_url}?{params}", use_cache=False)
            resp.raise_for_status()
            payload = resp.json()
            vacancies, raw_count = self.parse_response(payload)
            stats.raw_fetched = raw_count
            stats.prefiltered_count = max(0, raw_count - len(vacancies))
            vacancies = vacancies[: self.limit]
        except Exception as exc:
            stats.errors.append(f"Jobicy: {exc}")
            stats.error_category = stats.error_category or type(exc).__name__
            stats.retryable = True
        finally:
            if own_client:
                http.close()
        return vacancies, _finalize_stats(stats, vacancies)



