from __future__ import annotations

import logging
from datetime import datetime, timezone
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

DEFAULT_REMOTEOK_KEYWORDS: tuple[str, ...] = ("flutter", "android", "mobile", "dart")


class RemoteOKProvider(BaseDiscoveryProvider):
    """Public RemoteOK JSON API discovery provider (no API key required)."""

    name = "remoteok"
    _API_ENDPOINT = "https://remoteok.com/api"

    def __init__(
        self,
        keywords: tuple[str, ...] | list[str] | None = None,
        *,
        limit: int = 50,
        timeout: float = 15.0,
    ) -> None:
        self.keywords = tuple(k.lower() for k in (keywords if keywords is not None else DEFAULT_REMOTEOK_KEYWORDS))
        self.limit = max(1, int(limit))
        self.timeout = timeout

    @staticmethod
    def _format_salary(sal_min: Any, sal_max: Any) -> str:
        try:
            lo = int(sal_min or 0)
            hi = int(sal_max or 0)
        except (TypeError, ValueError):
            return ""
        if lo > 0 and hi > 0:
            return f"${lo:,} - ${hi:,}"
        if lo > 0:
            return f"${lo:,}+"
        if hi > 0:
            return f"Up to ${hi:,}"
        return ""

    @classmethod
    def parse_response(
        cls,
        data: list[Any],
        *,
        keywords: tuple[str, ...] = DEFAULT_REMOTEOK_KEYWORDS,
        limit: int = 50,
    ) -> list[DiscoveredVacancy]:
        """Parse RemoteOK JSON list payload into DiscoveredVacancy items."""
        out: list[DiscoveredVacancy] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            title = str(item.get("position") or "").strip()
            company = str(item.get("company") or "").strip()
            listing_url = str(item.get("url") or "").strip()
            if not title or not company or not listing_url:
                continue

            tags = [str(t).lower() for t in (item.get("tags") or []) if t]
            description = _strip_html(str(item.get("description") or ""))
            haystack = f"{title.lower()} {' '.join(tags)} {description[:400].lower()}"
            if keywords and not any(kw in haystack for kw in keywords):
                continue

            apply_url = str(item.get("apply_url") or listing_url).strip()
            location = str(item.get("location") or "Remote").strip() or "Remote"
            published_at = str(item.get("date") or "").strip()
            if not published_at and item.get("epoch"):
                try:
                    published_at = datetime.fromtimestamp(int(item["epoch"]), tz=timezone.utc).isoformat()
                except (TypeError, ValueError, OSError):
                    published_at = ""

            ats_provider, _ = detect_ats_from_url(apply_url)
            out.append(
                DiscoveredVacancy(
                    company=company,
                    title=title,
                    source="remoteok",
                    listing_url=listing_url,
                    application_url=apply_url,
                    ats_provider=ats_provider,
                    ats_job_id=str(item.get("id") or ""),
                    location=location,
                    workplace_type="remote",
                    description=description,
                    published_at=published_at,
                    salary_text=cls._format_salary(item.get("salary_min"), item.get("salary_max")),
                    source_evidence="remoteok_api",
                    raw_meta={"tags": item.get("tags") or [], "slug": item.get("slug") or ""},
                )
            )
            if len(out) >= limit:
                break
        return out

    def discover(self, client: httpx.Client | None = None) -> tuple[list[DiscoveredVacancy], ProviderStats]:
        stats = ProviderStats(provider=self.name, companies_scanned=1)
        vacancies: list[DiscoveredVacancy] = []

        own_client = client is None
        http = client or build_http_client(timeout=self.timeout)
        try:
            resp = fetch_with_retry(http, self._API_ENDPOINT)
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, list):
                raw_cnt = sum(1 for x in payload if isinstance(x, dict) and x.get("position"))
                stats.raw_fetched = raw_cnt
                vacancies = self.parse_response(payload, keywords=self.keywords, limit=self.limit)
                stats.parsed_count = len(vacancies)
                stats.prefiltered_count = max(0, raw_cnt - len(vacancies))
        except Exception as exc:
            stats.errors.append(f"RemoteOK: {exc}")
            stats.error_category = type(exc).__name__
            stats.retryable = True
        finally:
            if own_client:
                http.close()

        stats.listings_retrieved = len(vacancies)
        if stats.errors and not vacancies:
            stats.outcome = "FAILED"
        elif vacancies:
            stats.outcome = "SUCCESS"
        else:
            stats.outcome = "EMPTY"
        stats.query_records.append(
            {
                "query_id": "remoteok_1",
                "role_term": ",".join(self.keywords),
                "location_term": "Remote",
                "endpoint_url": self._API_ENDPOINT,
                "pages_requested": 1,
                "pages_fetched": 0 if stats.errors else 1,
                "outcome": stats.outcome,
                "error_category": stats.error_category,
                "retryable": stats.retryable,
                "raw_listings": stats.raw_fetched,
                "parsed_listings": stats.parsed_count,
                "prefiltered_listings": stats.prefiltered_count,
            }
        )
        if vacancies or not stats.errors:
            stats.last_success_at = "ok"
        return vacancies, stats
