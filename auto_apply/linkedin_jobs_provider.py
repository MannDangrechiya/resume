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

DEFAULT_LINKEDIN_QUERIES: list[tuple[str, str]] = [
    ("Flutter Developer", "Ahmedabad, Gujarat, India"),
    ("Flutter Developer", "India"),
]


class LinkedInJobsProvider(BaseDiscoveryProvider):
    """LinkedIn Jobs API v2 discovery provider (optional LINKEDIN_ACCESS_TOKEN)."""

    name = "linkedin_jobs"
    _API_ENDPOINT = "https://api.linkedin.com/v2/jobSearch"

    def __init__(
        self,
        queries: list[tuple[str, str]] | None = None,
        *,
        access_token: str | None = None,
        timeout: float = 15.0,
        count: int = 25,
    ) -> None:
        self.queries = list(queries) if queries is not None else list(DEFAULT_LINKEDIN_QUERIES)
        self.access_token = (access_token or "").strip()
        self.timeout = timeout
        self.count = max(1, min(100, int(count)))

    def _resolve_token(self) -> str:
        if self.access_token:
            return self.access_token
        return (os.getenv("LINKEDIN_ACCESS_TOKEN") or "").strip()

    @staticmethod
    def parse_response(data: dict[str, Any], *, search_location: str = "") -> list[DiscoveredVacancy]:
        """Normalize LinkedIn Jobs API v2 JSON response into DiscoveredVacancy items."""
        out: list[DiscoveredVacancy] = []
        for el in data.get("elements") or []:
            if not isinstance(el, dict):
                continue
            title = str(el.get("title") or "").strip()
            comp_details = el.get("companyDetails") or {}
            company = str(
                el.get("companyName")
                or (comp_details.get("companyName") if isinstance(comp_details, dict) else "")
                or ""
            ).strip()
            location = str(el.get("formattedLocation") or el.get("location") or search_location).strip()

            desc_raw = el.get("description") or ""
            if isinstance(desc_raw, dict):
                desc_raw = desc_raw.get("text") or ""
            description = _strip_html(str(desc_raw))

            apply_method = el.get("applyMethod") or {}
            company_apply_url = (
                str(apply_method.get("companyApplyUrl") or "").strip()
                if isinstance(apply_method, dict)
                else ""
            )
            job_id = str(el.get("jobId") or el.get("id") or "").strip()
            entity_urn = str(el.get("entityUrn") or "").strip()
            if not job_id and entity_urn:
                job_id = entity_urn.rsplit(":", 1)[-1]

            listing_url = str(
                el.get("jobPostingUrl")
                or company_apply_url
                or (f"https://www.linkedin.com/jobs/view/{job_id}" if job_id else "")
            ).strip()
            if not title or not listing_url:
                continue

            application_url = company_apply_url or listing_url
            ats_provider, _ = detect_ats_from_url(application_url)
            workplace_raw = str(el.get("workplaceTypes") or el.get("workplaceType") or "").lower()
            remote_allowed = bool(el.get("remoteAllowed"))
            workplace_type = (
                "remote"
                if (remote_allowed or "remote" in workplace_raw or "remote" in location.lower())
                else ("hybrid" if ("hybrid" in workplace_raw or "hybrid" in location.lower()) else "")
            )

            listed_at = el.get("listedAt")
            published_at = ""
            if isinstance(listed_at, (int, float)) and listed_at > 0:
                ts = listed_at / 1000.0 if listed_at > 1e12 else float(listed_at)
                published_at = time.strftime("%Y-%m-%d", time.gmtime(ts))
            elif isinstance(listed_at, str):
                published_at = listed_at.strip()[:10]

            out.append(
                DiscoveredVacancy(
                    company=company or "Unknown",
                    title=title,
                    source="linkedin_jobs",
                    listing_url=listing_url,
                    application_url=application_url,
                    ats_provider=ats_provider,
                    ats_job_id=job_id,
                    location=location,
                    workplace_type=workplace_type,
                    description=description,
                    published_at=published_at,
                    employment_type=str(el.get("employmentStatus") or "").strip(),
                    is_open=True,
                    source_evidence="linkedin_jobs_api_v2",
                )
            )
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        token = self._resolve_token()
        if not token:
            logger.info("LinkedInJobsProvider skipped: LINKEDIN_ACCESS_TOKEN not configured.")
            stats.outcome = "DISABLED"
            stats.error_category = "MISSING_CREDENTIALS"
            return [], stats

        auth_headers = {
            "Authorization": f"Bearer {token}",
            "X-Restli-Protocol-Version": "2.0.0",
        }
        owns_client = client is None
        http = client or build_http_client(timeout=self.timeout, headers=auth_headers)
        vacancies: list[DiscoveredVacancy] = []
        seen_urls: set[str] = set()
        try:
            for role, loc in self.queries:
                stats.companies_scanned += 1
                params = urllib.parse.urlencode(
                    {
                        "q": "keywordsAndLocation",
                        "keywords": role,
                        "location": loc,
                        "count": self.count,
                    }
                )
                url = f"{self._API_ENDPOINT}?{params}"
                try:
                    resp = fetch_with_retry(
                        http,
                        url,
                        use_cache=False,
                        headers=auth_headers if client is not None else None,
                    )
                    if resp.status_code in (401, 403, 429):
                        logger.warning(
                            "LinkedInJobsProvider received HTTP %d; stopping queries cleanly.",
                            resp.status_code,
                        )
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
