from __future__ import annotations

import logging
from dataclasses import dataclass

from company_registry import auto_enrich_companies_without_ats
from config import Settings
from db import get_pending_jobs
from discover import ingest_vacancies, run_discovery, run_verified_discovery
from discovery_providers import ProviderRegistry, build_expansion_providers

logger = logging.getLogger(__name__)


@dataclass
class JobCandidate:
    id: int
    url: str
    company: str
    role: str
    source: str
    hr_email: str
    priority_tier: int = 2
    role_family: str = "flutter"
    jd_text: str = ""
    verification_status: str = ""
    match_category: str = ""
    experience_req: str = "UNKNOWN"
    application_url: str = ""
    retry_count: int = 0


class ScoutAgent:
    """Discovers fresh 0-2 yr Flutter/Android/Mobile jobs and stores them in state.db."""

    PROVIDER_ORDER: tuple[str, ...] = (
        "ats_apis",
        "official_career_pages",
        "simplyhired_in",
        "google_jobs",
        "naukri",
        "linkedin_jobs",
    )

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def discover(self, max_new: int = 150) -> int:
        logger.info("ScoutAgent starting discovery in order: %s", " -> ".join(self.PROVIDER_ORDER))
        try:
            enrich_summary = auto_enrich_companies_without_ats(self.settings.db_path)
            logger.info(
                "Pre-discovery company enrichment: scanned=%d enriched=%d",
                enrich_summary.get("scanned", 0),
                enrich_summary.get("enriched", 0),
            )
        except Exception as exc:
            logger.warning("Pre-discovery company enrichment failed: %s", exc)

        # Stage 1 & 2: ATS APIs -> Official Career Pages
        verified_inserted = 0
        try:
            res = run_verified_discovery(self.settings, exclude_irrelevant=True)
            verified_inserted = int(res.get("summary", {}).get("inserted", 0))
            for prov in res.get("providers", []):
                logger.info(
                    "ScoutAgent [provider=%s] scanned=%d retrieved=%d errors=%d",
                    prov.get("provider"),
                    int(prov.get("companies_scanned", 0)),
                    int(prov.get("listings_retrieved", 0)),
                    len(prov.get("errors") or []),
                )
                if prov.get("errors"):
                    logger.warning(
                        "Provider %s reported %d error(s): %s",
                        prov.get("provider"),
                        len(prov["errors"]),
                        prov["errors"][:3],
                    )
        except Exception as exc:
            logger.warning("Verified discovery (ATS APIs / Career Pages) failed: %s", exc)
            verified_inserted = 0

        # Stage 3: SimplyHired
        lead_inserted = run_discovery(self.settings, max_new=max_new, include_maps_and_excel=False)
        logger.info("ScoutAgent [provider=simplyhired_in/leads] inserted=%d", lead_inserted)

        # Stage 4: Expansion providers (Google Jobs, Naukri, LinkedIn Jobs) when configured
        expansion_inserted = 0
        try:
            exp_queries = [
                (role, loc)
                for role in (self.settings.target_roles or ["Flutter Developer"])[:2]
                for loc in (self.settings.target_locations or ["Ahmedabad", "India"])[:2]
            ]
            expansion_providers = build_expansion_providers(queries=exp_queries)
            if expansion_providers:
                exp_vacs, exp_stats = ProviderRegistry(expansion_providers).run_all()
                for st in exp_stats:
                    logger.info(
                        "ScoutAgent [provider=%s] scanned=%d retrieved=%d errors=%d",
                        st.provider,
                        st.companies_scanned,
                        st.listings_retrieved,
                        len(st.errors),
                    )
                    if st.errors:
                        logger.warning("Expansion provider %s error(s): %s", st.provider, st.errors[:3])
                if exp_vacs:
                    exp_summary = ingest_vacancies(self.settings.db_path, exp_vacs, exclude_irrelevant=True)
                    expansion_inserted = int(exp_summary.get("inserted", 0))
                    logger.info("ScoutAgent [stage=expansion] inserted=%d", expansion_inserted)
            else:
                logger.info("ScoutAgent [stage=expansion] skipped (no expansion providers configured)")
        except Exception as exc:
            logger.warning("Expansion discovery failed: %s", exc)

        return verified_inserted + lead_inserted + expansion_inserted

    def fetch_pending(self, limit: int = 100) -> list[JobCandidate]:
        rows = get_pending_jobs(self.settings.db_path, limit=limit)
        return [
            JobCandidate(
                id=r["id"],
                url=r["url"],
                company=r["company"],
                role=r["role"],
                source=r["source"],
                hr_email=r["hr_email"],
                priority_tier=int(r.get("priority_tier", 2)),
                role_family=str(r.get("role_family", "flutter")),
                jd_text=str(r.get("jd_text") or ""),
                verification_status=str(r.get("verification_status") or ""),
                match_category=str(r.get("match_category") or ""),
                experience_req=str(r.get("experience_req") or "UNKNOWN"),
                application_url=str(r.get("application_url") or ""),
                retry_count=int(r.get("retry_count") or 0),
            )
            for r in rows
        ]
