from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime

from company_registry import auto_enrich_companies_without_ats
from config import Settings
from db import IST, explain_discovery_run, get_pending_jobs, record_discovery_run
from discover import (
    discover_simplyhired_vacancies,
    ingest_vacancies,
    record_provider_telemetry,
    run_local_company_discovery,
    run_verified_discovery,
)
from discovery_providers import EXPANSION_PROVIDERS, ProviderStats, build_expansion_providers

PHASE2B_SIMPLYHIRED_QUERIES: tuple[tuple[str, str], ...] = (
    ("Flutter Developer", "Ahmedabad"),
    ("Flutter", "Ahmedabad"),
    ("Flutter Developer", "Gandhinagar"),
    ("Flutter Developer", "GIFT City"),
    ("Junior Flutter Developer", "Ahmedabad"),
    ("Flutter Intern", "Ahmedabad"),
    ("Flutter Fresher", "Ahmedabad"),
    ("Mobile App Developer", "Ahmedabad"),
    ("Mobile Developer", "Ahmedabad"),
    ("Dart Developer", "Ahmedabad"),
    ("Cross-platform Developer", "Ahmedabad"),
    ("Junior Flutter Developer", "Gandhinagar"),
    ("Mobile App Developer", "Gandhinagar"),
    ("Flutter", "Gujarat"),
    ("Flutter Developer", "Remote"),
    ("Junior Flutter Developer", "Remote"),
    ("Flutter Intern", "Remote"),
    ("Flutter", "India"),
)

PHASE2B_NAUKRI_QUERIES: tuple[tuple[str, str], ...] = (
    ("flutter developer", "ahmedabad"),
    ("flutter fresher", "ahmedabad"),
    ("flutter developer", "gandhinagar"),
    ("flutter developer", "remote"),
)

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
    job_location: str = ""
    india_remote_eligible: str = "UNKNOWN"
    ats_provider: str = ""
    ats_job_id: str = ""
    discovery_score: int | None = None
    tailor_score: int | None = None
    email_evidence: str = ""
    email_source_url: str = ""
    email_confidence: str = ""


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

    def discover(
        self,
        max_new: int = 80,
        *,
        simplyhired_max_pages: int = 3,
        simplyhired_max_queries: int | None = 18,
        simplyhired_delay_seconds: float = 0.3,
        include_local_companies: bool | None = None,
    ) -> int:
        run_id = datetime.now(IST).strftime("%Y%m%dT%H%M%S")
        logger.info("ScoutAgent starting discovery (run_id=%s) in order: %s", run_id, " -> ".join(self.PROVIDER_ORDER))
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
            res = run_verified_discovery(self.settings, exclude_irrelevant=True, run_id=run_id)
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

        # Stage 3: Bounded SimplyHired
        sh_res = discover_simplyhired_vacancies(
            self.settings,
            queries=list(PHASE2B_SIMPLYHIRED_QUERIES),
            max_details=min(max_new, 80),
            max_pages=simplyhired_max_pages,
            max_queries=simplyhired_max_queries,
            delay_seconds=simplyhired_delay_seconds,
            exclude_irrelevant=True,
            run_id=run_id,
        )
        lead_inserted = int(sh_res.get("summary", {}).get("inserted", 0))
        logger.info("ScoutAgent [provider=simplyhired_in/leads] inserted=%d", lead_inserted)

        # Stage 4: Bounded Expansion providers (Google Jobs, Naukri, LinkedIn Jobs, Remotive, RemoteOK)
        expansion_inserted = 0
        expansion_providers = build_expansion_providers(
            queries=list(PHASE2B_NAUKRI_QUERIES),
            naukri_rate_limit_sec=5.0,
        )
        enabled_exp_names = {p.name for p in expansion_providers}
        for pname in EXPANSION_PROVIDERS:
            if pname not in enabled_exp_names:
                record_discovery_run(
                    self.settings.db_path,
                    provider=pname,
                    run_id=run_id,
                    source=pname,
                    outcome="DISABLED",
                    error_category="NOT_CONFIGURED",
                )
        for prov in expansion_providers:
            pt0 = time.monotonic()
            try:
                p_vacs, p_stats = prov.discover()
            except Exception as exc:
                logger.warning("Expansion provider %s failed (isolated): %s", prov.name, exc)
                p_vacs = []
                p_stats = ProviderStats(
                    provider=prov.name,
                    errors=[str(exc)],
                    outcome="FAILED",
                    error_category=type(exc).__name__,
                    retryable=True,
                )
            p_summary = ingest_vacancies(self.settings.db_path, p_vacs, exclude_irrelevant=True) if p_vacs else {"inserted": 0}
            p_inserted = int(p_summary.get("inserted", 0))
            expansion_inserted += p_inserted
            record_provider_telemetry(
                self.settings.db_path,
                run_id=run_id,
                stats=p_stats,
                summary=p_summary,
                duration_sec=time.monotonic() - pt0,
            )
            logger.info(
                "ScoutAgent [provider=%s] outcome=%s scanned=%d retrieved=%d inserted=%d errors=%d",
                prov.name,
                p_stats.outcome or "OK",
                p_stats.companies_scanned,
                p_stats.listings_retrieved,
                p_inserted,
                len(p_stats.errors),
            )

        # Stage 5: Optional bounded local-company discovery (company leads only)
        local_enabled = (
            include_local_companies
            if include_local_companies is not None
            else os.getenv("ENABLE_LOCAL_COMPANY_DISCOVERY", "").strip().lower() in ("1", "true", "yes")
        )
        if local_enabled:
            try:
                local_res = run_local_company_discovery(self.settings.db_path, run_id=run_id)
                logger.info("ScoutAgent [provider=google_maps_companies] %s", local_res)
            except Exception as exc:
                logger.warning("Local company discovery failed: %s", exc)

        explanation = explain_discovery_run(self.settings.db_path, run_id=run_id)
        logger.info("Discovery run_id=%s summary: %s", run_id, explanation.get("totals"))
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
                job_location=str(r.get("job_location") or ""),
                india_remote_eligible=str(r.get("india_remote_eligible") or "UNKNOWN"),
                ats_provider=str(r.get("ats_provider") or ""),
                ats_job_id=str(r.get("ats_job_id") or ""),
                discovery_score=r.get("discovery_score"),
                tailor_score=r.get("tailor_score"),
                email_evidence=str(r.get("email_evidence") or ""),
                email_source_url=str(r.get("email_source_url") or ""),
                email_confidence=str(r.get("email_confidence") or ""),
            )
            for r in rows
        ]
