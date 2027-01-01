from __future__ import annotations

import logging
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

DEFAULT_REMOTIVE_SEARCHES: list[str] = ["flutter", "android", "mobile"]


class RemotiveProvider(BaseDiscoveryProvider):
    """Public Remotive JSON API discovery provider (no API key required)."""

    name = "remotive"
    _API_ENDPOINT = "https://remotive.com/api/remote-jobs"

    def __init__(
        self,
        searches: list[str] | None = None,
        *,
        category: str = "software-dev",
        limit: int = 25,
        timeout: float = 15.0,
    ) -> None:
        self.searches = list(searches) if searches is not None else list(DEFAULT_REMOTIVE_SEARCHES)
        self.category = category
        self.limit = max(1, int(limit))
        self.timeout = timeout

    @staticmethod
    def parse_response(data: dict[str, Any]) -> list[DiscoveredVacancy]:
        """Parse Remotive API JSON payload into DiscoveredVacancy items."""
        out: list[DiscoveredVacancy] = []
        for item in data.get("jobs") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            company = str(item.get("company_name") or "").strip()
            listing_url = str(item.get("url") or "").strip()
            if not title or not company or not listing_url:
                continue

            location = str(item.get("candidate_required_location") or "Remote").strip()
            description = _strip_html(str(item.get("description") or ""))
            published_at = str(item.get("publication_date") or "").strip()
            salary_text = str(item.get("salary") or "").strip()
            employment_type = str(item.get("job_type") or "").strip()
            ats_provider, _ = detect_ats_from_url(listing_url)

            out.append(
                DiscoveredVacancy(
                    company=company,
                    title=title,
                    source="remotive",
                    listing_url=listing_url,
                    application_url=listing_url,
                    ats_provider=ats_provider,
                    ats_job_id=str(item.get("id") or ""),
                    location=location,
                    workplace_type="remote",
                    description=description,
                    published_at=published_at,
                    salary_text=salary_text,
                    employment_type=employment_type,
                    source_evidence="remotive_api",
                    raw_meta={"tags": item.get("tags") or [], "category": item.get("category") or ""},
                )
            )
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name)
        vacancies: list[DiscoveredVacancy] = []
        seen_urls: set[str] = set()

        own_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        try:
            for term in self.searches:
                stats.companies_scanned += 1
                params = urllib.parse.urlencode(
                    {
                        "category": self.category,
                        "search": term,
                        "limit": str(self.limit),
                    }
                )
                url = f"{self._API_ENDPOINT}?{params}"
                try:
                    resp = fetch_with_retry(http, url)
                    resp.raise_for_status()
                    payload = resp.json()
                    parsed = self.parse_response(payload if isinstance(payload, dict) else {})
                    stats.raw_fetched += len(parsed)
                    stats.parsed_count += len(parsed)
                    for v in parsed:
                        if v.listing_url not in seen_urls:
                            seen_urls.add(v.listing_url)
                            vacancies.append(v)
                    stats.query_records.append(
                        {
                            "query_id": f"remotive_{stats.companies_scanned}",
                            "role_term": term,
                            "location_term": "Remote",
                            "endpoint_url": url,
                            "pages_requested": 1,
                            "pages_fetched": 1,
                            "outcome": "SUCCESS" if parsed else "EMPTY",
                            "raw_listings": len(parsed),
                            "parsed_listings": len(parsed),
                        }
                    )
                except Exception as exc:
                    stats.errors.append(f"Remotive ({term}): {exc}")
                    stats.error_category = stats.error_category or type(exc).__name__
                    stats.retryable = True
                    stats.query_records.append(
                        {
                            "query_id": f"remotive_{stats.companies_scanned}",
                            "role_term": term,
                            "location_term": "Remote",
                            "endpoint_url": url,
                            "pages_requested": 1,
                            "pages_fetched": 0,
                            "outcome": "FAILED",
                            "error_category": type(exc).__name__,
                            "retryable": True,
                        }
                    )
        finally:
            if own_client:
                http.close()

        stats.listings_retrieved = len(vacancies)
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
        return vacancies, stats
