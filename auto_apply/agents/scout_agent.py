from __future__ import annotations

import logging
from dataclasses import dataclass

from config import Settings
from db import get_pending_jobs
from discover import run_discovery, run_verified_discovery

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

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def discover(self, max_new: int = 150) -> int:
        verified_inserted = 0
        try:
            res = run_verified_discovery(self.settings, exclude_irrelevant=True)
            verified_inserted = int(res.get("summary", {}).get("inserted", 0))
            for prov in res.get("providers", []):
                if prov.get("errors"):
                    logger.warning(
                        "Provider %s reported %d error(s): %s",
                        prov.get("provider"),
                        len(prov["errors"]),
                        prov["errors"][:3],
                    )
        except Exception as exc:
            logger.warning("Verified discovery failed: %s", exc)
            verified_inserted = 0
        lead_inserted = run_discovery(self.settings, max_new=max_new, include_maps_and_excel=False)
        return verified_inserted + lead_inserted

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
