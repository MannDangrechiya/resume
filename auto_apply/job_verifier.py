from __future__ import annotations

import json
import math
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from config import CANDIDATE_KNOWN_SKILLS, DISCOVERY_CONFIG, MATCH_WEIGHTS
from db import get_conn
from discovery_providers import DiscoveredVacancy, detect_ats_from_url

# Primary anchor: Ahmedabad, Gujarat, India (23.0225, 72.5714)
PRIMARY_LAT = 23.0225
PRIMARY_LON = 72.5714

KNOWN_CITY_COORDS: dict[str, tuple[float, float]] = {
    "ahmedabad": (23.0225, 72.5714),
    "amdavad": (23.0225, 72.5714),
    "gandhinagar": (23.2156, 72.6369),
    "gift city": (23.1620, 72.6845),
    "sanand": (22.9918, 72.3818),
    "kalol": (23.2417, 72.4991),
    "bareja": (22.8431, 72.5964),
    "dholka": (22.7259, 72.4384),
    "kheda": (22.7507, 72.6847),
    "nadiad": (22.6916, 72.8634),
    "mehsana": (23.5880, 72.3693),
    "surat": (21.1702, 72.8311),
    "vadodara": (22.3072, 73.1812),
    "baroda": (22.3072, 73.1812),
    "rajkot": (22.3039, 70.8022),
    "mumbai": (19.0760, 72.8777),
    "pune": (18.5204, 73.8567),
    "bengaluru": (12.9716, 77.5946),
    "bangalore": (12.9716, 77.5946),
    "hyderabad": (17.3850, 78.4867),
    "chennai": (13.0827, 80.2707),
    "noida": (28.5355, 77.3910),
    "gurgaon": (28.4595, 77.0266),
    "gurugram": (28.4595, 77.0266),
    "delhi": (28.6139, 77.2090),
    "indore": (22.7196, 75.8577),
    "jaipur": (26.9124, 75.7873),
    "kolkata": (22.5726, 88.3639),
}

TRACKING_QUERY_PARAMS = frozenset({"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref", "gh_src"})
COMPANY_SUFFIX_RE = re.compile(
    r"\b(pvt\.?|private|ltd\.?|limited|llp|inc\.?|incorporated|corp\.?|corporation|llc|co\.?|company|solutions|technologies|technology|infotech|software|systems)\b",
    re.IGNORECASE,
)
CLOSED_LISTING_RE = re.compile(
    r"(no longer accepting applications|this job has expired|position has been filled|"
    r"this role is closed|job not found|opening is closed|vacancy closed)",
    re.IGNORECASE,
)
AUTH_URL_RE = re.compile(r"(/login|/signin|/sign-in|/auth|/sso)(/|$|\?)", re.IGNORECASE)
GENERIC_CAREER_PATHS = frozenset({"", "/", "/careers", "/career", "/jobs", "/join-us", "/work-with-us", "/openings"})

FLUTTER_RE = re.compile(r"\bflutter\b", re.IGNORECASE)
DART_RE = re.compile(r"\bdart\b", re.IGNORECASE)
NON_FLUTTER_PRIMARY_RE = re.compile(
    r"\b(react\s*native|kotlin\s*only|ios\s*only|swift\s*only|web\s*only|frontend\s*only|backend\s*only|"
    r"java\s+backend|node\.?js\s+backend|php\s+developer)\b",
    re.IGNORECASE,
)
NON_DEV_ROLE_RE = re.compile(
    r"\b(trainer|faculty|tutor|instructor|teacher|mentor)\b",
    re.IGNORECASE,
)
SENIOR_TITLE_RE = re.compile(r"\b(senior|sr\.?|lead|principal|staff|architect|head|director|vp|engineering\s+manager)\b", re.IGNORECASE)
FRESHER_TITLE_RE = re.compile(r"\b(fresher|entry[\s-]?level|junior|jr\.?|trainee|intern|internship|graduate|associate)\b", re.IGNORECASE)
EXP_RANGE_RE = re.compile(r"\b(\d{1,2})\s*(?:\+|-\s*(\d{1,2})|to\s*(\d{1,2}))?\s*(?:years?|yrs?|y)\b", re.IGNORECASE)

REMOTE_RE = re.compile(r"\b(remote|work\s*from\s*home|wfh|telecommute|distributed)\b", re.IGNORECASE)
INDIA_RE = re.compile(
    r"\b(india|indian|ist|utc\s*\+\s*5:30|apac|worldwide|anywhere|global|inr|"
    r"bengaluru|bangalore|hyderabad|pune|mumbai|chennai|delhi|noida|gurgaon|gurugram|ahmedabad|gandhinagar|gujarat)\b",
    re.IGNORECASE,
)
NON_INDIA_REMOTE_RE = re.compile(
    r"\b(us\s*only|usa\s*only|united\s*states\s*only|north\s*america\s*only|uk\s*only|eu\s*only|"
    r"emea\s*only|europe\s*only|canada\s*only|australia\s*only|latam\s*only|americas\s*only|"
    r"must\s*reside\s*in\s*(?:the\s*)?(?:us|uk|eu|canada|germany)|authorized\s*to\s*work\s*in\s*(?:the\s*)?(?:us|uk|canada))\b",
    re.IGNORECASE,
)
# Explicit worldwide/anywhere remote eligibility (candidate is India-based and
# actively targeting worldwide-remote roles). Checked BEFORE the stricter India
# test but AFTER NON_INDIA_REMOTE_RE so "US only" style restrictions still win.
WORLDWIDE_REMOTE_RE = re.compile(
    r"\b(worldwide|anywhere(?:\s+in\s+the\s+world)?|work\s+from\s+anywhere|"
    r"globally\s+remote|remote\s*-\s*worldwide|world\s+wide|any\s+location|"
    r"no\s+location\s+restriction|distributed\s+team)\b",
    re.IGNORECASE,
)
GLOBAL_REMOTE_RE = re.compile(r"\b(remote|work\s*from\s*home|wfh|distributed)\b", re.IGNORECASE)


def _is_worldwide_remote(location: str, workplace_type: str, description: str) -> bool:
    """True when a remote role is open worldwide/anywhere (India included)."""
    loc = location or ""
    wp = workplace_type or ""
    blob = f"{loc} {wp} {description[:2000]}"
    if not (GLOBAL_REMOTE_RE.search(f"{loc} {wp}") or WORLDWIDE_REMOTE_RE.search(blob)):
        return False
    return bool(WORLDWIDE_REMOTE_RE.search(blob))


def rank_score_for(score: int, published_at: str = "", *, now: datetime | None = None) -> int:
    """Bounded ranking score: match score plus a small freshness bonus.

    Keeps ``score`` (match quality, /100) untouched for category thresholds
    while letting the dashboard/pending queue surface fresh (<48h) postings
    first. Bonus: <=48h +10, <=7d +5, <=30d +2, unknown/older +0. Clamped 0-100
    after clamping the base score into 0..90 so the bonus never overflows.
    """
    try:
        base = int(score)
    except (TypeError, ValueError):
        base = 0
    base = max(0, min(90, base))
    if not published_at:
        return base
    pub = parse_published_at(published_at)
    if pub is None:
        return base
    ref = now or datetime.now(timezone.utc)
    if pub.tzinfo is None:
        pub = pub.replace(tzinfo=timezone.utc)
    age_days = (ref - pub).total_seconds() / 86400.0
    if age_days < 0:
        age_days = 0.0
    if age_days <= 2:
        bonus = 10
    elif age_days <= 7:
        bonus = 5
    elif age_days <= 30:
        bonus = 2
    else:
        bonus = 0
    return max(0, min(100, base + bonus))


def parse_published_at(value: str) -> datetime | None:
    """Best-effort parse of provider ``published_at``/``posted_at`` strings."""
    raw = (value or "").strip()
    if not raw:
        return None
    # Relative strings from job boards, e.g. "2 days ago", "3h ago", "30d ago"
    m = re.search(r"(\d+)\s*(d|day|days)\s*ago", raw, re.IGNORECASE)
    if m:
        try:
            return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - _timedelta(days=int(m.group(1)))
        except Exception:
            return None
    m = re.search(r"(\d+)\s*h(?:our|ours|rs?)?\s*ago", raw, re.IGNORECASE)
    if m:
        try:
            return datetime.now(timezone.utc) - _timedelta(hours=int(m.group(1)))
        except Exception:
            return None
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[: len(fmt) + 6] if "%z" in fmt else raw, fmt) if "%z" not in fmt else datetime.strptime(raw, fmt)
        except Exception:
            continue
    # ISO-8601 with Z / offset
    try:
        norm = raw.replace("Z", "+00:00") if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(norm)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _timedelta(**kwargs: Any):  # local indirection, avoids a top-level import shuffle
    from datetime import timedelta

    return timedelta(**kwargs)

JOB_BOARD_HOSTS = (
    "simplyhired.co.in",
    "simplyhired.com",
    "indeed.com",
    "indeed.co.in",
    "naukri.com",
    "linkedin.com",
    "glassdoor.com",
    "glassdoor.co.in",
    "foundit.in",
    "shine.com",
)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def normalize_company_name(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "").strip()
    s = re.sub(r"'s\s+website\s*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\(.*?\)", " ", s)
    s = COMPANY_SUFFIX_RE.sub(" ", s)
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def normalize_job_title(title: str) -> str:
    s = unicodedata.normalize("NFKC", title or "").strip().lower()
    s = re.sub(r"[^a-z0-9+#]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw or not raw.startswith(("http://", "https://")):
        return raw
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.netloc or "").lower().removeprefix("www.")
    path = (parsed.path or "").rstrip("/") or "/"
    qs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    filtered = [(k, v) for k, v in qs if k.lower() not in TRACKING_QUERY_PARAMS]
    query = urllib.parse.urlencode(sorted(filtered))
    return urllib.parse.urlunparse((parsed.scheme.lower(), host, path, "", query, ""))


def extract_domain(url: str) -> str:
    raw = unicodedata.normalize("NFKC", url or "").strip().lower()
    raw = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2212]", "-", raw)
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    return (urllib.parse.urlparse(raw).netloc or "").split(":")[0].removeprefix("www.").strip(".")


def is_job_board_url(url: str) -> bool:
    dom = extract_domain(url)
    return any(dom == b or dom.endswith(f".{b}") for b in JOB_BOARD_HOSTS)


def evaluate_location_eligibility(
    location: str,
    workplace_type: str = "",
    description: str = "",
    *,
    config: dict[str, Any] | None = None,
) -> tuple[bool, str, str, float | None]:
    """Return (eligible, location_class, india_remote_eligible, distance_km).

    location_class: NEARBY_AHMEDABAD | INDIA_REMOTE | NON_ELIGIBLE | UNKNOWN
    india_remote_eligible: YES | NO | UNKNOWN
    """
    cfg = config or DISCOVERY_CONFIG
    radius_km = float(cfg.get("nearby_radius_km", 50))
    include_india_remote = bool(cfg.get("include_india_remote", True))

    loc_low = (location or "").lower()
    wp_low = (workplace_type or "").lower()
    blob = f"{location} {workplace_type} {description[:1500]}".lower()

    # 1. Check distance to known cities mentioned in job location
    min_dist: float | None = None
    for city, (lat, lon) in KNOWN_CITY_COORDS.items():
        if re.search(rf"\b{re.escape(city)}\b", loc_low):
            dist = round(haversine_km(PRIMARY_LAT, PRIMARY_LON, lat, lon), 1)
            if min_dist is None or dist < min_dist:
                min_dist = dist
    if min_dist is not None and min_dist <= radius_km:
        return True, "NEARBY_AHMEDABAD", ("YES" if REMOTE_RE.search(f"{loc_low} {wp_low}") and INDIA_RE.search(blob) else "UNKNOWN"), min_dist

    # 2. Check remote eligibility (never assume "remote" alone means India-eligible)
    is_remote = wp_low == "remote" or bool(REMOTE_RE.search(f"{loc_low} {wp_low}"))
    if is_remote:
        if NON_INDIA_REMOTE_RE.search(blob):
            return False, "NON_ELIGIBLE", "NO", min_dist
        if _is_worldwide_remote(location, workplace_type, description):
            return (include_india_remote, "INDIA_REMOTE" if include_india_remote else "NON_ELIGIBLE", "YES", min_dist)
        if INDIA_RE.search(f"{loc_low} {description[:1500]}") or "₹" in description[:1500]:
            return (include_india_remote, "INDIA_REMOTE" if include_india_remote else "NON_ELIGIBLE", "YES", min_dist)
        return False, "UNKNOWN", "UNKNOWN", min_dist

    if min_dist is not None and min_dist > radius_km:
        return False, "NON_ELIGIBLE", "NO", min_dist

    if not loc_low.strip():
        return False, "UNKNOWN", "UNKNOWN", None
    return False, "NON_ELIGIBLE", "NO", min_dist


_TIER_1_CITY_RE = re.compile(
    r"\b(ahmedabad|amdavad|gandhinagar|gift\s*city|sg\s*highway|navrangpura|prahlad\s*nagar|sanand|kalol)\b",
    re.IGNORECASE,
)
_TIER_2_GUJARAT_RE = re.compile(
    r"\b(surat|vadodara|baroda|rajkot|gujarat)\b",
    re.IGNORECASE,
)
_OTHER_INDIA_CITY_RE = re.compile(
    r"\b(bengaluru|bangalore|blr|mumbai|navi\s*mumbai|thane|pune|hyderabad|chennai|noida|gurgaon|gurugram|delhi|ncr|indore|jaipur|kolkata|kochi|chandigarh|mohali|coimbatore|nagpur|lucknow)\b",
    re.IGNORECASE,
)


def classify_location_and_tier(
    *,
    job_location: str = "",
    workplace_type: str = "",
    india_remote_eligible: str = "UNKNOWN",
    description: str = "",
    company: str = "",
    role: str = "",
    url: str = "",
    source: str = "",
    hr_email: str = "",
    config: dict[str, Any] | None = None,
) -> tuple[str, int, str]:
    """Single source of truth for (display_city, priority_tier, india_remote_eligible).

    Prioritizes structured `job_location`, `workplace_type`, and `india_remote_eligible`
    before falling back to `company` / `role` / `url` / `hr_email` (never `qa_notes` or `error`).
    """
    loc_clean = (job_location or "").strip()
    wp_clean = (workplace_type or "").strip()
    ir_clean = (india_remote_eligible or "UNKNOWN").strip().upper()
    if ir_clean not in ("YES", "NO", "UNKNOWN"):
        ir_clean = "UNKNOWN"

    # 1. Structured job_location takes absolute precedence over other fields
    if loc_clean:
        if _TIER_1_CITY_RE.search(loc_clean):
            loc_ok, loc_class, det_ir, _ = evaluate_location_eligibility(loc_clean, wp_clean, description, config=config)
            final_ir = ir_clean if ir_clean != "UNKNOWN" else det_ir
            city = "Gandhinagar" if re.search(r"\b(gandhinagar|gift\s*city|kalol)\b", loc_clean, re.I) else "Ahmedabad"
            return city, 1, final_ir

        loc_ok, loc_class, det_ir, _ = evaluate_location_eligibility(loc_clean, wp_clean, description, config=config)
        final_ir = ir_clean if ir_clean != "UNKNOWN" else det_ir

        if loc_class == "NEARBY_AHMEDABAD":
            city = "Gandhinagar" if re.search(r"\b(gandhinagar|gift\s*city)\b", loc_clean, re.I) else "Ahmedabad"
            return city, 1, final_ir
        if final_ir == "YES" or (loc_class == "INDIA_REMOTE" and loc_ok):
            if _is_worldwide_remote(loc_clean, wp_clean, description):
                return "Remote (Worldwide)", 2, "YES"
            return "Remote (India)", 2, "YES"
        if final_ir == "NO" and (wp_clean.lower() == "remote" or REMOTE_RE.search(loc_clean)):
            return "Remote (Non-India)", 3, "NO"
        if _TIER_2_GUJARAT_RE.search(loc_clean):
            return loc_clean.split(",")[0].strip().title(), 2, final_ir
        if _OTHER_INDIA_CITY_RE.search(loc_clean):
            m = _OTHER_INDIA_CITY_RE.search(loc_clean)
            return (m.group(1).title() if m else loc_clean), 3, final_ir
        if wp_clean.lower() == "remote" or REMOTE_RE.search(loc_clean):
            return "Remote/Unknown", (2 if final_ir == "YES" else 3), final_ir
        return loc_clean.split(",")[0].strip(), 3, final_ir

    # 2. Explicit workplace_type / india_remote_eligible when job_location is empty
    if ir_clean == "YES":
        if _is_worldwide_remote(loc_clean, wp_clean, description):
            return "Remote (Worldwide)", 2, "YES"
        return "Remote (India)", 2, "YES"
    if ir_clean == "NO" and wp_clean.lower() == "remote":
        return "Remote (Non-India)", 3, "NO"

    # 3. Fallback for legacy rows without structured job_location (never uses qa_notes or error)
    low_url = (url or "").lower()
    if "simplyhired." in low_url and "/search" in low_url:
        haystack = company or ""
    else:
        netloc = urllib.parse.urlparse(url).netloc if "://" in (url or "") else ""
        haystack = " ".join(x for x in (company, role, hr_email, netloc) if x)

    if _TIER_1_CITY_RE.search(haystack):
        city = "Gandhinagar" if re.search(r"\b(gandhinagar|gift\s*city)\b", haystack, re.I) else "Ahmedabad"
        return city, 1, ir_clean
    if _TIER_2_GUJARAT_RE.search(haystack):
        m = _TIER_2_GUJARAT_RE.search(haystack)
        return (m.group(1).title() if m else "Gujarat"), 2, ir_clean
    if _OTHER_INDIA_CITY_RE.search(haystack) or source == "companies_xlsx":
        m = _OTHER_INDIA_CITY_RE.search(haystack)
        return (m.group(1).title() if m else "India/Other"), 3, ir_clean
    if REMOTE_RE.search(haystack) or wp_clean.lower() == "remote":
        return "Remote/Unknown", 2, ir_clean
    return "Remote/Unknown", 2, ir_clean


def classify_flutter_relevance(title: str, description: str = "") -> tuple[str, str]:
    """Return (relevance_tag, reason).

    relevance_tag: FLUTTER_CORE | DART_ONLY_REVIEW | NON_FLUTTER | INCIDENTAL_FLUTTER
    """
    t = title or ""
    d = description or ""
    t_flutter = bool(FLUTTER_RE.search(t))
    d_flutter = len(FLUTTER_RE.findall(d))
    t_dart = bool(DART_RE.search(t))
    d_dart = bool(DART_RE.search(d))

    if NON_DEV_ROLE_RE.search(t):
        return "NON_FLUTTER", "Title indicates a training/teaching role rather than software development"
    if NON_FLUTTER_PRIMARY_RE.search(t) and not t_flutter:
        return "NON_FLUTTER", "Title indicates a non-Flutter primary stack"
    if t_flutter:
        return "FLUTTER_CORE", "Flutter explicitly named in job title"
    if d_flutter >= 2:
        return "FLUTTER_CORE", f"Flutter mentioned {d_flutter} times in job description"
    if d_flutter == 1:
        if re.search(r"\b(nice\s+to\s+have|plus|bonus|exposure\s+to|familiar\s+with)\s+flutter\b", d, re.IGNORECASE):
            return "INCIDENTAL_FLUTTER", "Flutter appears incidental (nice-to-have/bonus only)"
        return "DART_ONLY_REVIEW", "Single Flutter mention in description; needs review"
    if t_dart or d_dart:
        return "DART_ONLY_REVIEW", "Dart role without explicit Flutter confirmation; needs manual/AI review"
    return "NON_FLUTTER", "No Flutter or Dart requirement detected"


def classify_experience_detailed(title: str, description: str = "") -> tuple[str, str]:
    """Return (exp_label, suitability_category).

    exp_label: FRESHER | ENTRY_LEVEL | JUNIOR | INTERNSHIP | 0_1_YEARS | 0_2_YEARS | 1_2_YEARS | 2_PLUS_YEARS | SENIOR | UNKNOWN
    suitability_category: EXPLICITLY_FRESHER_FRIENDLY | POTENTIALLY_SUITABLE | EXPERIENCE_UNCLEAR | SENIOR_ONLY | NOT_RELEVANT
    """
    t = (title or "").lower()
    d = (description or "").lower()
    blob = f"{t} {d}"
    fresher_excluded = bool(
        re.search(
            r"\b(?:not\s+(?:for|meant\s+for|suitable\s+for|open\s+(?:for|to)|eligible\s+for)\s+freshers?"
            r"|freshers?\s+(?:are\s+)?not\s+(?:eligible|allowed|preferred|considered)"
            r"|no\s+freshers?)\b",
            blob,
        )
    )

    if SENIOR_TITLE_RE.search(title or ""):
        return "SENIOR", "SENIOR_ONLY"
    if re.search(r"\bintern(ship)?\b", t):
        return "INTERNSHIP", "EXPLICITLY_FRESHER_FRIENDLY"
    if (not fresher_excluded) and re.search(r"\bfresher(s)?\b", blob):
        return "FRESHER", "EXPLICITLY_FRESHER_FRIENDLY"
    if (not fresher_excluded) and re.search(r"\bentry[\s-]?level\b", blob):
        return "ENTRY_LEVEL", "EXPLICITLY_FRESHER_FRIENDLY"
    if (not fresher_excluded) and re.search(r"\b(junior|jr\.?)\b", t):
        return "JUNIOR", "EXPLICITLY_FRESHER_FRIENDLY"
    if re.search(r"\b0\s*(?:-|to)\s*1\s*(?:years?|yrs?)\b", blob):
        return "0_1_YEARS", "EXPLICITLY_FRESHER_FRIENDLY"
    if re.search(r"\b0\s*(?:-|to)\s*2\s*(?:years?|yrs?)\b", blob):
        return "0_2_YEARS", "EXPLICITLY_FRESHER_FRIENDLY"
    if re.search(r"\b1\s*(?:-|to)\s*2\s*(?:years?|yrs?)\b", blob):
        return "1_2_YEARS", "POTENTIALLY_SUITABLE"
    if re.search(r"\b2\s*(?:\+|-\s*[3-9]|to\s*[3-9])\s*(?:years?|yrs?|y)\b", blob) or re.search(
        r"\b2\s*y\s*(?:-|to)\s*[3-9]\s*y\b", blob
    ):
        return "2_PLUS_YEARS", "SENIOR_ONLY"
    if re.search(r"\b(?:up\s+to\s+)?2\s*(?:years?|yrs?)\b", blob) and not re.search(
        r"\b(?:minimum|at\s+least)\s+2\s*\+\s*(?:years?|yrs?)\b", blob
    ):
        return "2_YEARS", "POTENTIALLY_SUITABLE"
    if re.search(r"\b(?:minimum\s+)?([3-9]|1\d)\s*\+?\s*(?:years?|yrs?|y)\b", blob):
        return "SENIOR", "SENIOR_ONLY"

    matches = list(EXP_RANGE_RE.finditer(description or ""))
    if matches:
        min_req = min(int(m.group(1)) for m in matches)
        if min_req == 0:
            return "0_1_YEARS", "EXPLICITLY_FRESHER_FRIENDLY"
        if min_req == 1:
            return "1_2_YEARS", "POTENTIALLY_SUITABLE"
        if min_req == 2:
            return "2_YEARS", "POTENTIALLY_SUITABLE"
        return "SENIOR", "SENIOR_ONLY"

    return "UNKNOWN", "EXPERIENCE_UNCLEAR"


def extract_experience_requirement(title: str, description: str = "") -> tuple[str, str]:
    """Return (exp_label, eligibility): FRESHER_OK | SENIOR_EXCLUDED | UNKNOWN."""
    label, suit = classify_experience_detailed(title, description)
    if suit == "EXPLICITLY_FRESHER_FRIENDLY":
        return label, "FRESHER_OK"
    if suit == "SENIOR_ONLY":
        return label, "SENIOR_EXCLUDED"
    return label, "UNKNOWN"


@dataclass
class VerificationOutcome:
    verification_status: str  # VERIFIED_ACTIVE | VERIFIED_CLOSED | NEEDS_REVIEW | UNVERIFIED | INVALID_LISTING | DUPLICATE
    reason: str
    evidence: str
    confidence: int  # 0-100
    is_official: bool


def verify_vacancy(
    vacancy: DiscoveredVacancy,
    *,
    is_duplicate: bool = False,
) -> VerificationOutcome:
    """Central verification rules. Never marks a listing VERIFIED_ACTIVE from HTTP 200 alone."""
    if is_duplicate:
        return VerificationOutcome("DUPLICATE", "Matched existing canonical vacancy", vacancy.source_evidence, 95, False)

    listing_url = (vacancy.listing_url or "").strip()
    apply_url = (vacancy.application_url or listing_url).strip()

    if not listing_url.startswith(("http://", "https://")):
        return VerificationOutcome("INVALID_LISTING", "Missing or invalid listing URL", vacancy.source_evidence, 0, False)
    if AUTH_URL_RE.search(listing_url) or AUTH_URL_RE.search(apply_url):
        return VerificationOutcome("NEEDS_REVIEW", "URL points to login/auth wall", vacancy.source_evidence, 25, False)
    if vacancy.is_open is False:
        return VerificationOutcome("VERIFIED_CLOSED", "ATS reports listing is unlisted/closed", vacancy.source_evidence, 95, True)
    if vacancy.description and CLOSED_LISTING_RE.search(vacancy.description):
        return VerificationOutcome("VERIFIED_CLOSED", "Description states vacancy is closed/expired", vacancy.source_evidence, 90, True)

    is_ats_official = vacancy.ats_provider in ("greenhouse", "lever", "ashby", "smartrecruiters", "keka") and bool(vacancy.ats_job_id)
    if is_ats_official:
        if not vacancy.company or not vacancy.title:
            return VerificationOutcome("INVALID_LISTING", "Missing company or title in ATS listing", vacancy.source_evidence, 20, True)
        return VerificationOutcome(
            "VERIFIED_ACTIVE",
            f"Active listing confirmed via official {vacancy.ats_provider} public feed",
            vacancy.source_evidence or f"{vacancy.ats_provider}:{vacancy.ats_job_id}",
            92,
            True,
        )

    if vacancy.source == "official_career_jsonld":
        return VerificationOutcome(
            "VERIFIED_ACTIVE",
            "Structured JobPosting JSON-LD confirmed on official career page",
            vacancy.source_evidence or listing_url,
            85,
            True,
        )

    if is_job_board_url(listing_url):
        return VerificationOutcome(
            "NEEDS_REVIEW",
            "Job-board lead only; official company/ATS listing not yet confirmed",
            vacancy.source_evidence or listing_url,
            40,
            False,
        )

    parsed_path = (urllib.parse.urlparse(listing_url).path or "").rstrip("/").lower()
    if parsed_path in GENERIC_CAREER_PATHS:
        return VerificationOutcome(
            "NEEDS_REVIEW",
            "Points to generic careers homepage rather than a specific vacancy",
            vacancy.source_evidence or listing_url,
            35,
            False,
        )

    return VerificationOutcome(
        "UNVERIFIED",
        "Insufficient official evidence to confirm active vacancy",
        vacancy.source_evidence or listing_url,
        30,
        False,
    )


@dataclass
class MatchResult:
    score: int
    category: str  # HIGH_MATCH | GOOD_MATCH | POSSIBLE_MATCH | NOT_RELEVANT | NEEDS_MANUAL_REVIEW
    factors: dict[str, int] = field(default_factory=dict)
    positives: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    concerns: list[str] = field(default_factory=list)
    rank_score: int | None = None  # freshness-adjusted ranking score (match score untouched)

    def explanation_text(self) -> str:
        parts = [f"Category={self.category} ({self.score}/100)"]
        if self.rank_score is not None and self.rank_score != self.score:
            parts.append(f"Rank={self.rank_score}/100 (freshness-adjusted)")
        if self.positives:
            parts.append("Positives: " + "; ".join(self.positives))
        if self.missing:
            parts.append("Unknown/Missing: " + "; ".join(self.missing))
        if self.concerns:
            parts.append("Concerns: " + "; ".join(self.concerns))
        return " | ".join(parts)

    def breakdown_json(self) -> str:
        return json.dumps(
            {
                "factors": self.factors,
                "positives": self.positives,
                "missing": self.missing,
                "concerns": self.concerns,
            }
        )


def score_vacancy(
    vacancy: DiscoveredVacancy,
    *,
    verification: VerificationOutcome | None = None,
    config: dict[str, Any] | None = None,
    weights: dict[str, int] | None = None,
) -> MatchResult:
    """Transparent 100-point fresher Flutter match scorer using only verified candidate facts."""
    w = weights or MATCH_WEIGHTS
    cfg = config or DISCOVERY_CONFIG

    positives: list[str] = []
    missing: list[str] = []
    concerns: list[str] = []
    factors: dict[str, int] = {}

    # 1. Flutter relevance (30)
    fl_tag, fl_reason = classify_flutter_relevance(vacancy.title, vacancy.description)
    if fl_tag == "FLUTTER_CORE":
        factors["flutter_relevance"] = w["flutter_relevance"]
        positives.append(fl_reason)
    elif fl_tag == "DART_ONLY_REVIEW":
        factors["flutter_relevance"] = w["flutter_relevance"] // 2
        concerns.append(fl_reason)
    elif fl_tag == "INCIDENTAL_FLUTTER":
        factors["flutter_relevance"] = 5
        concerns.append(fl_reason)
    else:
        factors["flutter_relevance"] = 0
        concerns.append(fl_reason)

    # 2. Experience eligibility (25) — candidate accepts 0-2 years (FRESHER/INTERN/0-1/1-2/2_YEARS)
    exp_label, exp_elig = extract_experience_requirement(vacancy.title, vacancy.description)
    if exp_elig == "FRESHER_OK":
        factors["experience_eligibility"] = w["experience_eligibility"]
        positives.append(f"Fresher/entry-level eligible ({exp_label})")
    elif exp_label in ("1_2_YEARS", "2_YEARS"):
        factors["experience_eligibility"] = 20
        positives.append(f"Within 0-2 year experience target ({exp_label})")
    elif exp_elig == "SENIOR_EXCLUDED":
        factors["experience_eligibility"] = 0
        concerns.append(f"Senior/experienced requirement excluded ({exp_label})")
    else:
        factors["experience_eligibility"] = 10
        missing.append(f"Experience requirement unclear/unknown ({exp_label})")

    # 3. Location compatibility (15)
    loc_ok, loc_class, _india_remote, dist_km = evaluate_location_eligibility(
        vacancy.location, vacancy.workplace_type, vacancy.description, config=cfg
    )
    if loc_class == "NEARBY_AHMEDABAD":
        factors["location_compatibility"] = w["location_compatibility"]
        positives.append(f"Within {cfg.get('nearby_radius_km', 50)} km of Ahmedabad ({dist_km} km)")
    elif loc_class == "INDIA_REMOTE" and loc_ok:
        factors["location_compatibility"] = w["location_compatibility"]
        positives.append("Explicitly India-eligible remote role")
    elif loc_class == "UNKNOWN":
        factors["location_compatibility"] = 5
        missing.append("Location or India-remote eligibility unclear")
    else:
        factors["location_compatibility"] = 0
        concerns.append(f"Location not eligible ({vacancy.location or 'unspecified'})")

    # 4. Skills match against verified candidate skills ONLY (15)
    hay = f"{vacancy.title} {vacancy.description}".lower()
    matched_skills = sorted({s for s in CANDIDATE_KNOWN_SKILLS if re.search(rf"\b{re.escape(s)}\b", hay)})
    if matched_skills:
        skill_pts = min(w["skills_match"], round(w["skills_match"] * min(len(matched_skills), 5) / 5))
        factors["skills_match"] = skill_pts
        positives.append(f"Matched known skills: {', '.join(matched_skills)}")
    else:
        factors["skills_match"] = 0
        missing.append("No matching candidate skills explicitly listed")

    # 5. Role relevance (10)
    entry_adjacent_re = re.compile(
        r"\b(mobile\s*(?:app(?:lication)?\s*)?developer|android\s+developer|trainee\s+software|"
        r"junior\s+software|associate\s+software|react\s+native)\b",
        re.IGNORECASE,
    )
    is_adjacent_dev = bool(entry_adjacent_re.search(vacancy.title or "")) and not NON_DEV_ROLE_RE.search(vacancy.title or "")
    if re.search(r"\b(flutter|mobile|android|app\s+developer|software\s+engineer|software\s+developer|dart)\b", vacancy.title or "", re.IGNORECASE):
        factors["role_relevance"] = w["role_relevance"]
        if vacancy.is_mnc and cfg.get("prioritize_mncs", True):
            positives.append("MNC/enterprise priority company")
    elif is_adjacent_dev:
        factors["role_relevance"] = 7
    else:
        factors["role_relevance"] = 3

    # 6. Listing quality (5)
    if verification and verification.verification_status == "VERIFIED_ACTIVE":
        factors["listing_quality"] = w["listing_quality"]
        positives.append("Verified active official listing")
    elif vacancy.description:
        factors["listing_quality"] = 3
    else:
        factors["listing_quality"] = 1
        missing.append("Full job description missing")

    total = sum(factors.values())

    if exp_elig == "SENIOR_EXCLUDED":
        category = "NOT_RELEVANT"
    elif fl_tag == "NON_FLUTTER":
        if is_adjacent_dev and len(matched_skills) >= 2:
            if re.search(r"\breact\s*native\b", vacancy.title or "", re.IGNORECASE) and not FLUTTER_RE.search(hay):
                concerns.append("React Native role without Flutter — verify React Native skill gap")
                category = "NEEDS_MANUAL_REVIEW" if total >= 45 else "NOT_RELEVANT"
            elif total >= 65 and exp_label != "UNKNOWN":
                category = "GOOD_MATCH"
            else:
                category = "NEEDS_MANUAL_REVIEW" if total >= 45 else "NOT_RELEVANT"
        else:
            category = "NOT_RELEVANT"
    elif fl_tag == "DART_ONLY_REVIEW" or (exp_label == "UNKNOWN" and total >= 50):
        category = "NEEDS_MANUAL_REVIEW"
    elif total >= 80:
        category = "HIGH_MATCH"
    elif total >= 65:
        category = "GOOD_MATCH"
    elif total >= 45:
        category = "POSSIBLE_MATCH"
    else:
        category = "NOT_RELEVANT"

    return MatchResult(
        score=total,
        category=category,
        factors=factors,
        positives=positives,
        missing=missing,
        concerns=concerns,
        rank_score=rank_score_for(total, getattr(vacancy, "published_at", "")),
    )


class Deduplicator:
    """Centralized deduplicator preserving cross-source references without merging distinct roles."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._by_ats: dict[tuple[str, str], int] = {}
        self._by_url: dict[str, int] = {}
        self._by_key: dict[tuple[str, str, str], int] = {}
        if db_path and db_path.exists():
            self.load_from_db(db_path)

    def load_from_db(self, db_path: Path) -> None:
        with get_conn(db_path) as conn:
            rows = conn.execute(
                """
                SELECT id, url, official_listing_url, application_url,
                       company, role, job_location, ats_provider, ats_job_id
                FROM jobs
                """
            ).fetchall()
            src_rows = conn.execute(
                "SELECT job_id, source_url, ats_provider, ats_job_id FROM job_sources"
            ).fetchall()
        for r in rows:
            jid = int(r["id"])
            ats_p = str(r["ats_provider"] or "").strip().lower()
            ats_id = str(r["ats_job_id"] or "").strip()
            if ats_p and ats_id:
                self._by_ats[(ats_p, ats_id)] = jid
            for col in ("url", "official_listing_url", "application_url"):
                u = normalize_url(str(r[col] or ""))
                if u:
                    self._by_url[u] = jid
            comp = normalize_company_name(str(r["company"] or ""))
            title = normalize_job_title(str(r["role"] or ""))
            loc = normalize_job_title(str(r["job_location"] or ""))
            if comp and title:
                self._by_key[(comp, title, loc)] = jid
        for sr in src_rows:
            jid = int(sr["job_id"])
            ats_p = str(sr["ats_provider"] or "").strip().lower()
            ats_id = str(sr["ats_job_id"] or "").strip()
            if ats_p and ats_id:
                self._by_ats[(ats_p, ats_id)] = jid
            su = normalize_url(str(sr["source_url"] or ""))
            if su:
                self._by_url[su] = jid

    def find_duplicate(self, vacancy: DiscoveredVacancy) -> int | None:
        # 1. Exact ATS provider + ATS job ID
        if vacancy.ats_provider and vacancy.ats_job_id:
            hit = self._by_ats.get((vacancy.ats_provider.lower(), vacancy.ats_job_id.strip()))
            if hit is not None:
                return hit

        # 2. Canonical official/listing/application URL
        for raw_u in (vacancy.listing_url, vacancy.application_url):
            norm_url = normalize_url(raw_u)
            if norm_url and norm_url in self._by_url:
                return self._by_url[norm_url]

        # 3. Normalized (company, title, location)
        comp = normalize_company_name(vacancy.company)
        title = normalize_job_title(vacancy.title)
        loc = normalize_job_title(vacancy.location)
        if comp and title:
            exact_key = (comp, title, loc)
            if exact_key in self._by_key:
                return self._by_key[exact_key]
            # 4. High similarity on title for same company & same normalized location
            for (k_comp, k_title, k_loc), jid in self._by_key.items():
                if k_comp != comp or k_loc != loc:
                    continue
                if SequenceMatcher(None, k_title, title).ratio() >= 0.92:
                    return jid
        return None

    def register(self, job_id: int, vacancy: DiscoveredVacancy) -> None:
        if vacancy.ats_provider and vacancy.ats_job_id:
            self._by_ats[(vacancy.ats_provider.lower(), vacancy.ats_job_id.strip())] = job_id
        for raw_u in (vacancy.listing_url, vacancy.application_url):
            norm_url = normalize_url(raw_u)
            if norm_url:
                self._by_url[norm_url] = job_id
        comp = normalize_company_name(vacancy.company)
        title = normalize_job_title(vacancy.title)
        loc = normalize_job_title(vacancy.location)
        if comp and title:
            self._by_key[(comp, title, loc)] = job_id
