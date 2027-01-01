from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
RESUME_DIR = BASE_DIR.parent / "resume"

# Load .env from auto_apply/.env if present
load_dotenv(BASE_DIR / ".env")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_csv(value: str | None, default: list[str]) -> list[str]:
    if not value or not value.strip():
        return default
    return [item.strip() for item in value.split(",") if item.strip()]


def _resolve_path(raw: str | None, default_rel: str) -> Path:
    val = (raw or default_rel).strip()
    p = Path(val)
    if p.is_absolute():
        return p
    return (BASE_DIR / p).resolve()


DISCOVERY_CONFIG: dict[str, object] = {
    "primary_location": "Ahmedabad, Gujarat, India",
    "nearby_radius_km": 50,
    "include_india_remote": True,
    "include_worldwide_remote": True,
    "experience_level": "0-1_years",
    "company_scope": "all",
    "prioritize_mncs": True,
    "include_startups": True,
    "include_small_companies": True,
    "include_medium_companies": True,
    "include_large_companies": True,
}

AUTO_PROCESS_POLICY: dict[str, object] = {
    "allowed_tiers": (1, 2),
    "allow_verified_india_remote": True,
    "allow_verified_worldwide_remote": True,
}

MATCH_WEIGHTS: dict[str, int] = {
    "flutter_relevance": 30,
    "experience_eligibility": 25,
    "location_compatibility": 15,
    "skills_match": 15,
    "role_relevance": 10,
    "listing_quality": 5,
}

# Verified candidate facts from existing profile/resume (never fabricate beyond these)
CANDIDATE_KNOWN_SKILLS: tuple[str, ...] = (
    "flutter",
    "dart",
    "riverpod",
    "provider",
    "getx",
    "bloc",
    "freezed",
    "dio",
    "drift",
    "sqlite",
    "firebase",
    "rest api",
    "rest apis",
    "git",
    "shorebird",
    "android",
    "mobile",
    "kotlin",
    "java",
    "python",
    "typescript",
    "sql",
    "fastapi",
    "next.js",
    "docker",
    "ble",
    "ci/cd",
)

# Companies explicitly excluded by user preference (never discover, queue, or apply)
EXCLUDED_COMPANIES: tuple[str, ...] = (
    "webito",
    "webearl",
)


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str
    gmail_address: str
    gmail_app_password: str
    resume_pdf_path: Path
    tracker_xlsx_path: Path
    companies_xlsx_path: Path
    db_path: Path
    proofs_dir: Path
    reports_dir: Path
    exports_dir: Path
    target_roles: list[str]
    target_locations: list[str]
    max_daily_applications: int
    auto_send_emails: bool
    auto_submit_forms: bool
    require_explicit_approval: bool
    applicant_name: str
    applicant_phone: str
    applicant_email: str
    github_url: str
    linkedin_url: str
    portfolio_url: str
    notice_period: str
    experience_years: str
    auto_process_tiers: tuple[int, ...] = (1, 2)
    auto_process_india_remote: bool = True
    auto_process_worldwide_remote: bool = True


def get_settings() -> Settings:
    # Safe defaults remain effective even if environment variables contain unsafe values.
    # Live sending/submission requires BOTH explicit env opt-in AND explicit per-job approval.
    explicit_live_opt_in = _parse_bool(os.getenv("ALLOW_LIVE_OUTREACH"), False)
    raw_send = _parse_bool(os.getenv("AUTO_SEND_EMAILS"), False)
    raw_submit = _parse_bool(os.getenv("AUTO_SUBMIT_FORMS"), False)
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gmail_address=os.getenv("GMAIL_ADDRESS", "manndangrechiya@gmail.com").strip(),
        gmail_app_password=os.getenv("GMAIL_APP_PASSWORD", "").strip(),
        resume_pdf_path=_resolve_path(
            os.getenv("RESUME_PDF_PATH"),
            "../resume/Mann_Dangrechiya_Resume_2027.pdf",
        ),
        tracker_xlsx_path=_resolve_path(
            os.getenv("TRACKER_XLSX_PATH"),
            "../resume/Job_Application_Tracker_Final.xlsx",
        ),
        companies_xlsx_path=_resolve_path(
            os.getenv("COMPANIES_XLSX_PATH"),
            "../resume/400+ Service Based Companies List.xlsx",
        ),
        db_path=BASE_DIR / "state.db",
        proofs_dir=BASE_DIR / "proofs",
        reports_dir=BASE_DIR / "reports",
        exports_dir=BASE_DIR / "exports",
        target_roles=_parse_csv(
            os.getenv("TARGET_ROLES"),
            [
                "Flutter Developer",
                "Junior Flutter Developer",
                "Flutter Intern",
                "Mobile App Intern",
                "Android Developer",
                "Junior Android Developer",
                "Mobile App Developer",
                "Cross-platform Developer",
                "Cross-Platform Mobile Developer",
                "Dart Developer",
                "Mobile UI Firebase Developer",
                "Junior Python Developer",
                "Junior Full-Stack Developer",
            ],
        ),
        target_locations=_parse_csv(
            os.getenv("TARGET_LOCATIONS"),
            ["Ahmedabad", "Gandhinagar", "Remote India", "Remote Worldwide"],
        ),
        max_daily_applications=int(os.getenv("MAX_DAILY_APPLICATIONS", "15")),
        auto_send_emails=bool(explicit_live_opt_in and raw_send),
        auto_submit_forms=bool(explicit_live_opt_in and raw_submit),
        require_explicit_approval=True,
        applicant_name=os.getenv("APPLICANT_NAME", "Mann Dangrechiya").strip(),
        applicant_phone=os.getenv("APPLICANT_PHONE", "+91 8866945433").strip(),
        applicant_email=os.getenv("APPLICANT_EMAIL", "manndangrechiya@gmail.com").strip(),
        github_url=os.getenv("GITHUB_URL", "https://github.com/MannDangrechiya").strip(),
        linkedin_url=os.getenv(
            "LINKEDIN_URL",
            "https://linkedin.com/in/mann-dangrechiya-b00276254",
        ).strip(),
        portfolio_url=os.getenv(
            "PORTFOLIO_URL",
            "https://devportfolio.manndangrechiya.workers.dev",
        ).strip(),
        notice_period=os.getenv("NOTICE_PERIOD", "Immediate").strip(),
        experience_years=os.getenv("EXPERIENCE_YEARS", "1").strip(),
        auto_process_tiers=tuple(
            int(x) for x in _parse_csv(os.getenv("AUTO_PROCESS_TIERS"), ["1", "2"]) if x.isdigit()
        )
        or (1, 2),
        auto_process_india_remote=_parse_bool(os.getenv("AUTO_PROCESS_INDIA_REMOTE"), True),
        auto_process_worldwide_remote=_parse_bool(os.getenv("AUTO_PROCESS_WORLDWIDE_REMOTE"), True),
    )
