from __future__ import annotations

from dataclasses import dataclass

from config import Settings
from db import get_jobs_by_status
from discover import run_discovery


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


class ScoutAgent:
    """Discovers fresh 0-2 yr Flutter/Android/Mobile jobs and stores them in state.db."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def discover(self, max_new: int = 150) -> int:
        return run_discovery(self.settings, max_new=max_new)

    def fetch_pending(self, limit: int = 100) -> list[JobCandidate]:
        rows = get_jobs_by_status(self.settings.db_path, "DISCOVERED", limit=limit)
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
            )
            for r in rows
        ]
