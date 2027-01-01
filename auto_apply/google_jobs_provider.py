from __future__ import annotations

import logging
import os
import time
import urllib.parse
from typing import Any

import httpx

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

DEFAULT_GOOGLE_JOBS_QUERIES: list[tuple[str, str]] = [
    ("Flutter Developer", "Ahmedabad, Gujarat, India"),
    ("Junior Flutter Developer", "India"),
]


class GoogleJobsProvider(BaseDiscoveryProvider):
    """Google Jobs discovery provider via SerpApi (read-only; optional API key)."""

    name = "google_jobs"
    _SERPAPI_ENDPOINT = "https://serpapi.com/search.json"

    def __init__(
        self,
        queries: list[tuple[str, str]] | None = None,
        *,
        api_key: str | None = None,
        timeout: float = 15.0,
        gl: str = "in",
        hl: str = "en",
    ) -> None:
        self.queries = list(queries) if queries is not None else list(DEFAULT_GOOGLE_JOBS_QUERIES)
        self.api_key = (api_key or "").strip()
        self.timeout = timeout
        self.gl = gl
        self.hl = hl

    def _resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        return (os.getenv("SERPAPI_KEY") or os.getenv("GOOGLE_JOBS_API_KEY") or "").strip()

    @staticmethod
    def parse_response(data: dict[str, Any], *, search_location: str = "") -> list[DiscoveredVacancy]:
        """Normalize SerpApi Google Jobs JSON response into DiscoveredVacancy items."""
        out: list[DiscoveredVacancy] = []
        for j in data.get("jobs_results") or []:
            if not isinstance(j, dict):
                continue
            title = str(j.get("title") or "").strip()
            company = str(j.get("company_name") or "").strip()
            location = str(j.get("location") or search_location).strip()
            description = _strip_html(str(j.get("description") or ""))
            job_id = str(j.get("job_id") or "").strip()

            apply_options = j.get("apply_options") or []
            application_url = ""
            if isinstance(apply_options, list) and apply_options:
                first_opt = apply_options[0]
                if isinstance(first_opt, dict):
                    application_url = str(first_opt.get("link") or "").strip()

            related_links = j.get("related_links") or []
            fallback_link = ""
            if isinstance(related_links, list) and related_links and isinstance(related_links[0], dict):
                fallback_link = str(related_links[0].get("link") or "").strip()

            listing_url = str(j.get("share_link") or application_url or fallback_link).strip()
            if not title or not listing_url:
                continue

            app_url = application_url or listing_url
            ats_provider, _ = detect_ats_from_url(app_url)
            extensions = j.get("detected_extensions") or {}
            if not isinstance(extensions, dict):
                extensions = {}
            published_at = str(extensions.get("posted_at") or "").strip()
            salary_text = str(extensions.get("salary") or "").strip()
            employment_type = str(extensions.get("schedule_type") or "").strip()
            work_from_home = bool(extensions.get("work_from_home"))
            workplace_type = (
                "remote"
                if (work_from_home or "remote" in location.lower())
                else ("hybrid" if "hybrid" in location.lower() else "")
            )

            out.append(
                DiscoveredVacancy(
                    company=company or "Unknown",
                    title=title,
                    source="google_jobs",
                    listing_url=listing_url,
                    application_url=app_url,
                    ats_provider=ats_provider,
                    ats_job_id=job_id,
                    location=location,
                    workplace_type=workplace_type,
                    description=description,
                    published_at=published_at,
                    salary_text=salary_text,
                    employment_type=employment_type,
                    is_open=True,
                    source_evidence="google_jobs_serpapi",
                    raw_meta={"via": j.get("via") or "", "extensions": extensions},
                )
            )
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        key = self._resolve_api_key()
        if not key:
            logger.info("GoogleJobsProvider skipped: SERPAPI_KEY / GOOGLE_JOBS_API_KEY not configured.")
            stats.outcome = "DISABLED"
            stats.error_category = "MISSING_CREDENTIALS"
            return [], stats

        owns_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        vacancies: list[DiscoveredVacancy] = []
        seen_urls: set[str] = set()
        try:
            for role, loc in self.queries:
                stats.companies_scanned += 1
                params = urllib.parse.urlencode(
                    {
                        "engine": "google_jobs",
                        "q": role,
                        "location": loc,
                        "gl": self.gl,
                        "hl": self.hl,
                        "api_key": key,
                    }
                )
                url = f"{self._SERPAPI_ENDPOINT}?{params}"
                try:
                    resp = fetch_with_retry(http, url, use_cache=False)
                    if resp.status_code in (401, 403, 429):
                        logger.warning("GoogleJobsProvider received HTTP %d; stopping queries cleanly.", resp.status_code)
                        stats.errors.append(f"HTTP {resp.status_code}")
                        break
                    if resp.status_code != 200:
                        stats.errors.append(f"{role}@{loc}: HTTP {resp.status_code}")
                        continue
                    parsed = self.parse_response(resp.json(), search_location=loc)
                    for vac in parsed:
                        if vac.listing_url not in seen_urls:
                            seen_urls.add(vac.listing_url)
                            vacancies.append(vac)
                            stats.listings_retrieved += 1
                    stats.last_success_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                except Exception as exc:
                    stats.errors.append(f"{role}@{loc}: {exc}")
        finally:
            if owns_client:
                http.close()
        return vacancies, stats
