from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import openpyxl

try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    IST = timezone(timedelta(hours=5, minutes=30), "IST")

CITY_COORDS: dict[str, tuple[float, float]] = {
    "Ahmedabad": (23.0225, 72.5714),
    "Gandhinagar": (23.2156, 72.6369),
    "GIFT City": (23.1620, 72.6845),
    "Surat": (21.1702, 72.8311),
    "Vadodara": (22.3072, 73.1812),
    "Mumbai": (19.0760, 72.8777),
    "Pune": (18.5204, 73.8567),
    "Bengaluru": (12.9716, 77.5946),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Delhi NCR": (28.6139, 77.2090),
    "Noida": (28.5355, 77.3910),
    "Gurgaon": (28.4595, 77.0266),
    "Indore": (22.7196, 75.8577),
    "Jaipur": (26.9124, 75.7873),
    "Kolkata": (22.5726, 88.3639),
    "Remote/Unknown": (22.9734, 78.6569),
}

def _project_latlon_to_svg(lat: float, lon: float) -> tuple[float, float]:
    """Project real (lat, lon) onto viewBox='0 0 420 460' matching the official India outline."""
    svg_min_x, svg_max_x = 22.4, 397.6
    svg_min_y, svg_max_y = 20.0, 440.0
    min_lon, max_lon = 68.18, 97.41
    min_lat, max_lat = 8.07, 37.09
    return (
        round(svg_min_x + ((lon - min_lon) / (max_lon - min_lon)) * (svg_max_x - svg_min_x), 1),
        round(svg_min_y + ((max_lat - lat) / (max_lat - min_lat)) * (svg_max_y - svg_min_y), 1),
    )


CITY_SVG_COORDS: dict[str, tuple[float, float]] = {
    city: _project_latlon_to_svg(lat, lon)
    for city, (lat, lon) in CITY_COORDS.items()
}

INDIA_SVG_PATH = (
    "M115.9,20.0 L97.4,26.6 L90.8,33.2 L90.8,35.8 L92.2,38.4 L97.4,38.4 L100.1,39.7 L102.7,43.7 "
    "L109.3,49.0 L109.3,51.6 L100.1,59.5 L100.1,76.6 L101.4,79.2 L105.3,81.9 L110.6,83.2 "
    "L117.2,88.5 L121.1,88.5 L123.8,91.1 L123.8,93.7 L114.5,97.7 L111.9,100.3 L111.9,110.8 "
    "L106.6,117.4 L105.3,122.7 L101.4,125.3 L98.7,125.3 L96.1,128.0 L94.8,134.5 L89.5,141.1 "
    "L85.6,142.4 L82.9,145.1 L81.6,149.0 L75.0,155.6 L72.4,156.9 L61.9,156.9 L59.2,151.7 "
    "L54.0,154.3 L43.4,166.1 L43.4,168.8 L47.4,172.7 L50.0,172.7 L52.7,175.4 L52.7,179.3 "
    "L50.0,181.9 L54.0,187.2 L57.9,188.5 L59.2,195.1 L61.9,199.1 L61.9,205.6 L59.2,208.3 "
    "L54.0,208.3 L52.7,207.0 L48.7,209.6 L44.8,209.6 L43.4,208.3 L32.9,208.3 L31.6,207.0 "
    "L29.0,210.9 L23.7,210.9 L22.4,213.5 L35.5,228.0 L38.2,229.3 L44.8,226.7 L48.7,226.7 "
    "L50.0,228.0 L50.0,230.7 L47.4,233.3 L40.8,235.9 L34.2,234.6 L31.6,235.9 L31.6,238.6 "
    "L36.9,242.5 L42.1,250.4 L54.0,260.9 L57.9,260.9 L63.2,258.3 L71.1,257.0 L76.4,250.4 "
    "L80.3,251.7 L84.3,262.3 L82.9,268.8 L80.3,272.8 L80.3,280.7 L81.6,282.0 L84.3,299.1 "
    "L86.9,304.4 L89.5,326.8 L97.4,341.3 L102.7,347.8 L104.0,359.7 L105.3,361.0 L108.0,374.2 "
    "L111.9,382.1 L115.9,384.7 L119.8,390.0 L121.1,396.6 L126.4,407.1 L127.7,417.6 L133.0,430.8 "
    "L143.5,438.7 L148.8,440.0 L156.7,433.4 L156.7,429.5 L159.3,425.5 L169.8,424.2 L171.2,422.9 "
    "L169.8,421.6 L169.8,416.3 L172.5,413.7 L172.5,409.7 L173.8,408.4 L183.0,408.4 L181.7,384.7 "
    "L185.6,379.4 L185.6,376.8 L190.9,367.6 L187.0,358.4 L187.0,336.0 L190.9,332.0 L197.5,332.0 "
    "L202.8,324.1 L210.7,324.1 L213.3,322.8 L217.2,318.9 L218.6,313.6 L230.4,304.4 L230.4,301.8 "
    "L234.4,296.5 L237.0,296.5 L243.6,291.2 L250.2,280.7 L256.7,274.1 L260.7,274.1 L267.3,271.5 "
    "L275.2,262.3 L276.5,258.3 L275.2,251.7 L277.8,249.1 L283.1,247.8 L291.0,242.5 L298.9,242.5 "
    "L301.5,239.9 L300.2,232.0 L298.9,230.7 L298.9,224.1 L294.9,217.5 L294.9,212.2 L296.2,209.6 "
    "L287.0,203.0 L287.0,200.4 L293.6,193.8 L296.2,193.8 L297.6,191.2 L287.0,183.3 L287.0,179.3 "
    "L288.3,178.0 L294.9,178.0 L296.2,176.7 L298.9,176.7 L301.5,179.3 L306.8,179.3 L308.1,180.6 "
    "L308.1,189.8 L312.0,192.5 L338.4,189.8 L339.7,191.2 L338.4,200.4 L333.1,205.6 L329.2,207.0 "
    "L326.5,209.6 L326.5,213.5 L329.2,218.8 L333.1,222.8 L334.4,222.8 L334.4,216.2 L337.1,212.2 "
    "L339.7,212.2 L342.3,214.9 L345.0,222.8 L345.0,226.7 L346.3,228.0 L346.3,234.6 L350.2,239.9 "
    "L352.9,237.2 L352.9,221.4 L355.5,218.8 L355.5,208.3 L356.8,207.0 L362.1,207.0 L366.0,201.7 "
    "L368.7,193.8 L368.7,184.6 L372.6,178.0 L372.6,167.5 L379.2,160.9 L383.1,154.3 L392.4,154.3 "
    "L393.7,155.6 L396.3,154.3 L393.7,150.3 L393.7,147.7 L397.6,142.4 L397.6,139.8 L393.7,137.2 "
    "L388.4,137.2 L387.1,135.9 L387.1,129.3 L384.5,125.3 L380.5,122.7 L372.6,129.3 L368.7,129.3 "
    "L362.1,126.6 L358.1,130.6 L358.1,134.5 L356.8,135.9 L348.9,135.9 L347.6,137.2 L347.6,141.1 "
    "L345.0,142.4 L338.4,150.3 L327.8,150.3 L326.5,149.0 L327.8,154.3 L334.4,156.9 L334.4,164.8 "
    "L333.1,166.1 L326.5,166.1 L325.2,167.5 L317.3,167.5 L316.0,166.1 L310.7,168.8 L300.2,168.8 "
    "L294.9,166.1 L293.6,153.0 L288.3,150.3 L284.4,151.7 L284.4,160.9 L283.1,162.2 L285.7,167.5 "
    "L285.7,175.4 L284.4,176.7 L262.0,175.4 L258.1,172.7 L250.2,172.7 L244.9,170.1 L242.3,164.8 "
    "L237.0,162.2 L231.7,162.2 L227.8,164.8 L222.5,164.8 L215.9,159.6 L206.7,158.2 L196.2,149.0 "
    "L187.0,146.4 L184.3,143.8 L187.0,130.6 L190.9,128.0 L194.9,122.7 L190.9,121.4 L185.6,116.1 "
    "L176.4,112.2 L172.5,106.9 L168.5,105.6 L165.9,97.7 L165.9,93.7 L176.4,85.8 L173.8,81.9 "
    "L173.8,77.9 L168.5,75.3 L169.8,67.4 L171.2,66.1 L175.1,66.1 L176.4,62.1 L184.3,54.2 "
    "L184.3,50.3 L187.0,46.3 L185.6,43.7 L179.1,38.4 L173.8,38.4 L172.5,39.7 L164.6,39.7 "
    "L156.7,45.0 L151.4,45.0 L150.1,41.1 L143.5,39.7 L142.2,35.8 L139.6,33.2 L135.6,31.8 "
    "L127.7,22.6 L122.4,20.0 Z"
)

CITY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GIFT City", re.compile(r"\bgift\s*city\b", re.IGNORECASE)),
    ("Gandhinagar", re.compile(r"\bgandhinagar\b", re.IGNORECASE)),
    ("Ahmedabad", re.compile(r"\bahmedabad|\bamdavad\b|\bahm\b|\bsg\s*highway\b|\bnavrangpura\b|\bprahlad\s*nagar\b", re.IGNORECASE)),
    ("Surat", re.compile(r"\bsurat\b", re.IGNORECASE)),
    ("Vadodara", re.compile(r"\bvadodara\b|\bbaroda\b", re.IGNORECASE)),
    ("Mumbai", re.compile(r"\bmumbai\b|\bnavi\s*mumbai\b|\bthane\b|\bandheri\b|\bbandra\b", re.IGNORECASE)),
    ("Pune", re.compile(r"\bpune\b|\bhinjewadi\b", re.IGNORECASE)),
    ("Bengaluru", re.compile(r"\bbengaluru\b|\bbangalore\b|\bblr\b", re.IGNORECASE)),
    ("Hyderabad", re.compile(r"\bhyderabad\b|\bhitech\s*city\b|\bgachibowli\b", re.IGNORECASE)),
    ("Chennai", re.compile(r"\bchennai\b", re.IGNORECASE)),
    ("Noida", re.compile(r"\bnoida\b", re.IGNORECASE)),
    ("Gurgaon", re.compile(r"\bgurgaon\b|\bgurugram\b", re.IGNORECASE)),
    ("Delhi NCR", re.compile(r"\bdelhi\b|\bnew\s*delhi\b|\bncr\b|\bfaridabad\b|\bghaziabad\b", re.IGNORECASE)),
    ("Indore", re.compile(r"\bindore\b", re.IGNORECASE)),
    ("Jaipur", re.compile(r"\bjaipur\b", re.IGNORECASE)),
    ("Kolkata", re.compile(r"\bkolkata\b", re.IGNORECASE)),
]

TIER_1_CITIES = {"Ahmedabad", "Gandhinagar", "GIFT City"}
GUJARAT_SECONDARY_CITIES = {"Surat", "Vadodara"}

PLACEHOLDER_EMAIL_EXACT = {
    "john@company.com",
    "johndoe@work.com",
    "jane@company.com",
    "test@test.com",
}
PLACEHOLDER_DOMAINS = (
    "company.com",
    "work.com",
    "example.com",
    "example.org",
    "domain.com",
    "test.com",
    "sentry.io",
    "wixpress.com",
)
GENERIC_PREFIXES = ("sales@", "info@", "admin@", "support@", "hello@", "noreply@", "no-reply@")

MULTI_PART_TLDS = (".co.in", ".com.in", ".org.in", ".net.in", ".co.uk", ".com.au", ".co.jp")
KNOWN_UPPERCASE_BRANDS = {
    "tcs": "TCS",
    "ibm": "IBM",
    "hp": "HP",
    "hcl": "HCL",
    "hcltech": "HCLTech",
    "drc": "DRC",
    "ltimindtree": "LTIMindtree",
    "wipro": "Wipro",
    "infosys": "Infosys",
    "ey": "EY",
    "pwc": "PwC",
    "kpmg": "KPMG",
    "aws": "AWS",
    "cg": "CG",
}

LEGACY_SKIP_DIRS = {"auto_apply", "node_modules", "site_fix", ".git", ".venv", "__pycache__"}
LEGACY_SKIP_FILES = {"400+ service based companies list.xlsx"}


def _parse_to_ist(raw_ts: Any) -> tuple[str, str]:
    """Return (display_ist, date_iso_yyyy_mm_dd) for an ISO timestamp or datetime."""
    if isinstance(raw_ts, datetime):
        dt = raw_ts if raw_ts.tzinfo else raw_ts.replace(tzinfo=IST)
        ist_dt = dt.astimezone(IST)
        return ist_dt.strftime("%Y-%m-%d %H:%M IST"), ist_dt.strftime("%Y-%m-%d")
    s = str(raw_ts or "").strip()
    if not s or s.lower() == "none":
        return "—", ""
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        if len(iso) >= 5 and iso[-5] in ("+", "-") and iso[-3] != ":":
            iso = f"{iso[:-2]}:{iso[-2:]}"
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        ist_dt = dt.astimezone(IST)
        return ist_dt.strftime("%Y-%m-%d %H:%M IST"), ist_dt.strftime("%Y-%m-%d")
    except ValueError:
        m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
        return (s, m.group(1)) if m else (s, "")


def _company_from_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    try:
        parsed = urlparse(u if "://" in u else f"https://{u}")
        host = (parsed.netloc or "").lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    if not host or "simplyhired." in host or "indeed." in host or "naukri." in host or "linkedin." in host:
        return ""
    base = host
    for tld in MULTI_PART_TLDS:
        if base.endswith(tld):
            base = base[: -len(tld)]
            break
    else:
        if "." in base:
            base = base.rsplit(".", 1)[0]
    parts = [p for p in re.split(r"[-_.\s]+", base) if p]
    if not parts:
        return host
    readable: list[str] = []
    for p in parts:
        if p in KNOWN_UPPERCASE_BRANDS:
            readable.append(KNOWN_UPPERCASE_BRANDS[p])
        else:
            readable.append(p.capitalize())
    return " ".join(readable)


def _clean_company_name(company: str, url: str) -> str:
    c = (company or "").strip()
    if not c or c.isdigit() or re.fullmatch(r"\d+(\.\d+)?", c):
        derived = _company_from_url(url)
        if derived:
            return derived
    # Strip trailing "'s website" noise from Google Maps names for cleaner display
    c = re.sub(r"'s\s+website\s*$", "", c, flags=re.IGNORECASE).strip()
    return c


def _is_search_url(url: str) -> bool:
    low = (url or "").lower()
    return any(
        tok in low
        for tok in (
            "/search",
            "/srp/results",
            "indeed.com/jobs?q=",
            "indeed.co.in/jobs?q=",
            "linkedin.com/jobs/search",
            "naukri.com/flutter",
            "wellfound.com/role/",
            "cutshort.io/jobs/",
            "arc.dev/remote-jobs",
            "lemon.io/for-developers",
            "codementor.io/freelance-jobs",
            "freelancer.in/jobs/",
            "upwork.com/nx/search",
            "reddit.com/r/forhire",
        )
    )


def _infer_city(row: dict[str, Any]) -> str:
    # Prefer explicit location field if present (legacy tracker rows)
    explicit_loc = str(row.get("location") or "").strip()
    if explicit_loc:
        for city, pattern in CITY_PATTERNS:
            if pattern.search(explicit_loc):
                return city
        if "remote" in explicit_loc.lower():
            return "Remote/Unknown"

    url = str(row.get("url") or "").strip()
    role = str(row.get("role") or "").strip()
    company = str(row.get("company") or "").strip()

    # Do NOT infer city from simplyhired.co.in/search?... query strings or search-title roles
    if _is_search_url(url):
        safe_parts = [company]
    else:
        safe_parts = [
            company,
            role,
            str(row.get("hr_email") or ""),
            urlparse(url).netloc if "://" in url else "",
            str(row.get("qa_notes") or ""),
            str(row.get("error") or ""),
        ]
    haystack = " ".join(safe_parts)
    for city, pattern in CITY_PATTERNS:
        if pattern.search(haystack):
            return city
    return "Remote/Unknown"


def _compute_priority_tier(city: str, source: str, location_hint: str = "", work_mode: str = "") -> int:
    if city in TIER_1_CITIES:
        return 1
    loc_low = f"{location_hint} {work_mode}".lower()
    if city in GUJARAT_SECONDARY_CITIES or "gujarat" in loc_low:
        return 2
    if city == "Remote/Unknown" and source != "companies_xlsx":
        return 2
    if "remote" in loc_low:
        return 2
    return 3


def _email_flag(hr_email: str) -> str:
    """Return 'PLACEHOLDER', 'GENERIC', or ''."""
    e = (hr_email or "").strip().lower()
    if not e:
        return ""
    if e in PLACEHOLDER_EMAIL_EXACT:
        return "PLACEHOLDER"
    if "@" in e:
        domain = e.rsplit("@", 1)[-1].strip()
        if any(domain == bad or domain.endswith(f".{bad}") for bad in PLACEHOLDER_DOMAINS):
            return "PLACEHOLDER"
    if e.startswith(GENERIC_PREFIXES):
        return "GENERIC"
    return ""


def _infer_method(row: dict[str, Any]) -> str:
    status = str(row.get("status", "") or "").upper()
    hr_email = str(row.get("hr_email", "") or "").strip()
    url = str(row.get("url", "") or "").strip()
    platform = str(row.get("platform", "") or "").lower()
    if status == "APPLIED_EMAIL" or "email" in platform:
        return "Email"
    if status == "APPLIED_FORM":
        return "Form"
    if hr_email:
        return "Email"
    if url.startswith(("http://", "https://")):
        return "Form"
    return "—"


def _normalize_legacy_status(raw_status: str) -> str:
    low = (raw_status or "").strip().lower()
    if not low:
        return "DISCOVERED"
    if "reject" in low or "closed" in low:
        return "REJECTED"
    if "interview" in low or "shortlist" in low or "reply" in low:
        return "INTERVIEW"
    if "applied" in low or "sent" in low:
        return "APPLIED_LEGACY"
    if "to apply" in low or "pending" in low or "queue" in low:
        return "DISCOVERED"
    if "skip" in low:
        return "SKIPPED"
    return raw_status.strip().upper()[:24]


def _build_proof_index(proofs_dir: Path) -> dict[int, str]:
    index: dict[int, str] = {}
    if not proofs_dir.exists():
        return index
    pat = re.compile(r"^job_(\d+)_.*\.png$", re.IGNORECASE)
    for p in sorted(proofs_dir.glob("job_*.png")):
        m = pat.match(p.name)
        if m:
            index[int(m.group(1))] = f"../proofs/{p.name}"
    return index


def _extract_email_from_text(val: str) -> str:
    m = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", val or "")
    return m.group(0).strip() if m else ""


def _read_legacy_xlsx(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    origin = f"legacy:{path.stem}"
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return rows

    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            all_rows = list(ws.iter_rows(values_only=True))
            if len(all_rows) < 2:
                continue
            headers = [str(h or "").strip().lower() for h in all_rows[0]]
            # Only ingest sheets that look like job/freelance trackers
            has_company_or_plat = any(h in ("company", "platform", "organization", "employer") for h in headers)
            has_status_or_role = any(h in ("status", "role", "role focus", "job link", "direct search / apply url") for h in headers)
            if not (has_company_or_plat and has_status_or_role):
                continue

            col_idx = {h: i for i, h in enumerate(headers) if h}

            def get(r: tuple[Any, ...], *names: str) -> Any:
                for n in names:
                    idx = col_idx.get(n)
                    if idx is not None and idx < len(r) and r[idx] is not None:
                        return r[idx]
                return ""

            for r in all_rows[1:]:
                company = str(get(r, "company", "organization", "employer", "platform") or "").strip()
                role = str(get(r, "role", "role focus", "best for", "category") or "").strip()
                url = str(get(r, "job link", "url", "direct search / apply url", "where to apply") or "").strip()
                if not url.startswith(("http://", "https://")):
                    url_candidate = url
                    url = ""
                else:
                    url_candidate = ""
                contact = str(get(r, "contact email / linkedin", "email", "hr_email", "contact") or "").strip()
                hr_email = _extract_email_from_text(contact)
                location = str(get(r, "location") or "").strip()
                work_mode = str(get(r, "work mode") or "").strip()
                raw_status = str(get(r, "status") or "").strip()
                platform = str(get(r, "platform", "where to apply") or sheet_name).strip()
                date_val = get(r, "last update", "date applied", "updated_at")
                raw_follow_up = get(r, "follow-up due", "follow up due", "follow_up_due")
                if isinstance(raw_follow_up, datetime):
                    follow_up_due = raw_follow_up.strftime("%Y-%m-%d")
                else:
                    fu_str = str(raw_follow_up or "").strip()
                    fu_match = re.match(r"(\d{4}-\d{2}-\d{2})", fu_str)
                    follow_up_due = fu_match.group(1) if fu_match else fu_str
                notes = str(get(r, "notes", "next action") or "").strip()
                if url_candidate and url_candidate not in notes:
                    notes = f"{url_candidate} | {notes}".strip(" |")

                if not company and not role and not url:
                    continue
                if company.lower() in ("total", "summary", "header"):
                    continue

                rows.append(
                    {
                        "origin": origin,
                        "source": f"{path.name}:{sheet_name}",
                        "company": company,
                        "role": role or "Mobile / Flutter Opportunity",
                        "location": location,
                        "work_mode": work_mode,
                        "platform": platform,
                        "follow_up_due": follow_up_due,
                        "url": url,
                        "hr_email": hr_email,
                        "status": _normalize_legacy_status(raw_status),
                        "raw_ts": date_val,
                        "reason": notes,
                    }
                )
    finally:
        wb.close()
    return rows


def _read_legacy_csv(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    origin = f"legacy:{path.stem}"
    try:
        with path.open("r", encoding="utf-8-sig", errors="ignore") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames:
                return rows
            fields = {k.strip().lower(): k for k in reader.fieldnames if k}
            if not any(k in fields for k in ("company", "role", "url", "job_url")):
                return rows
            for r in reader:
                def g(*names: str) -> str:
                    for n in names:
                        orig = fields.get(n)
                        if orig and r.get(orig):
                            return str(r[orig]).strip()
                    return ""

                company = g("company", "organization")
                role = g("role", "position", "title")
                url = g("url", "job_url", "job link", "link")
                if not company and not role and not url:
                    continue
                rows.append(
                    {
                        "origin": origin,
                        "source": path.name,
                        "company": company,
                        "role": role,
                        "location": g("location", "city"),
                        "work_mode": g("work mode", "remote"),
                        "platform": g("platform", "source"),
                        "url": url,
                        "hr_email": _extract_email_from_text(g("hr_email", "email", "contact")),
                        "status": _normalize_legacy_status(g("status")),
                        "raw_ts": g("updated_at", "date applied", "date"),
                        "reason": g("notes", "reason", "error"),
                    }
                )
    except Exception:
        return rows
    return rows


def _read_legacy_json(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if path.name.lower() in ("package.json", "package-lock.json", "tsconfig.json", "metadata.json"):
        return rows
    origin = f"legacy:{path.stem}"
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return rows
    items = data if isinstance(data, list) else (data.get("jobs") or data.get("applications") or [])
    if not isinstance(items, list):
        return rows
    for item in items:
        if not isinstance(item, dict):
            continue
        company = str(item.get("company") or item.get("organization") or "").strip()
        role = str(item.get("role") or item.get("title") or "").strip()
        url = str(item.get("url") or item.get("job_link") or "").strip()
        if not (company or role or url):
            continue
        rows.append(
            {
                "origin": origin,
                "source": path.name,
                "company": company,
                "role": role,
                "location": str(item.get("location") or item.get("city") or "").strip(),
                "work_mode": str(item.get("work_mode") or "").strip(),
                "platform": str(item.get("platform") or item.get("source") or "").strip(),
                "url": url,
                "hr_email": _extract_email_from_text(str(item.get("hr_email") or item.get("email") or "")),
                "status": _normalize_legacy_status(str(item.get("status") or "")),
                "raw_ts": item.get("updated_at") or item.get("date_applied") or "",
                "reason": str(item.get("notes") or item.get("reason") or item.get("error") or "").strip(),
            }
        )
    return rows


def _read_legacy_sqlite(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    origin = f"legacy:{path.stem}"
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except Exception:
        return rows
    try:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        target = "jobs" if "jobs" in tables else ("applications" if "applications" in tables else "")
        if not target:
            return rows
        for r in conn.execute(f"SELECT * FROM {target}").fetchall():
            d = dict(r)
            company = str(d.get("company") or "").strip()
            role = str(d.get("role") or "").strip()
            url = str(d.get("url") or "").strip()
            if not (company or role or url):
                continue
            rows.append(
                {
                    "origin": origin,
                    "source": f"{path.name}:{target}",
                    "company": company,
                    "role": role,
                    "location": str(d.get("location") or d.get("city") or "").strip(),
                    "work_mode": "",
                    "platform": str(d.get("source") or "").strip(),
                    "url": url,
                    "hr_email": _extract_email_from_text(str(d.get("hr_email") or d.get("email") or "")),
                    "status": _normalize_legacy_status(str(d.get("status") or "")),
                    "raw_ts": d.get("updated_at") or d.get("created_at") or "",
                    "reason": str(d.get("error") or d.get("qa_notes") or d.get("notes") or "").strip(),
                }
            )
    finally:
        conn.close()
    return rows


def _discover_legacy_rows(resume_root: Path) -> list[dict[str, Any]]:
    """Read-only scan for legacy tracker files under resume_root outside auto_apply/."""
    collected: list[dict[str, Any]] = []
    if not resume_root.exists():
        return collected
    for p in sorted(resume_root.rglob("*")):
        if not p.is_file():
            continue
        if p.name.startswith("~$") or p.name.lower() in LEGACY_SKIP_FILES:
            continue
        if any(part in LEGACY_SKIP_DIRS for part in p.relative_to(resume_root).parts):
            continue
        ext = p.suffix.lower()
        if ext == ".xlsx":
            collected.extend(_read_legacy_xlsx(p))
        elif ext == ".csv":
            collected.extend(_read_legacy_csv(p))
        elif ext == ".json":
            collected.extend(_read_legacy_json(p))
        elif ext in (".db", ".sqlite", ".sqlite3"):
            collected.extend(_read_legacy_sqlite(p))
    return collected


def _load_tracker_extra_sheets(resume_root: Path | None) -> dict[str, Any]:
    """Read-only extraction of Platforms, Daily routine, and Search log sheets from Job_Application_Tracker_Final.xlsx."""
    empty: dict[str, Any] = {"platforms": [], "daily_routine": [], "search_log": [], "search_log_name": "Search log"}
    if resume_root is None or not resume_root.exists():
        return empty

    xlsx_path = resume_root / "resume" / "Job_Application_Tracker_Final.xlsx"
    if not xlsx_path.exists():
        xlsx_path = resume_root / "Job_Application_Tracker_Final.xlsx"
    if not xlsx_path.exists():
        return empty

    try:
        wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    except Exception:
        return empty

    def _clean_rows(ws: Any) -> list[list[str]]:
        out: list[list[str]] = []
        for r in ws.iter_rows(values_only=True):
            vals = [str(c).strip() if c is not None else "" for c in r]
            if any(vals):
                out.append(vals)
        return out

    try:
        platforms: list[list[str]] = []
        if "Platforms" in wb.sheetnames:
            platforms = _clean_rows(wb["Platforms"])

        daily_routine: list[str] = []
        if "Daily routine" in wb.sheetnames:
            for vals in _clean_rows(wb["Daily routine"]):
                line = " ".join(v for v in vals if v).strip()
                if line:
                    daily_routine.append(line)

        search_log: list[list[str]] = []
        search_log_name = "Search log"
        for name in wb.sheetnames:
            if name.lower().startswith("search log"):
                search_log_name = name
                search_log = _clean_rows(wb[name])
                break

        return {
            "platforms": platforms,
            "daily_routine": daily_routine,
            "search_log": search_log,
            "search_log_name": search_log_name,
        }
    finally:
        wb.close()


def _load_db_data(db_path: Path, proofs_dir: Path, resume_root: Path | None = None) -> dict[str, Any]:
    jobs_out: list[dict[str, Any]] = []
    runs_out: list[dict[str, Any]] = []
    invalid_out: list[dict[str, Any]] = []
    companies_out: list[dict[str, Any]] = []
    approvals_out: list[dict[str, Any]] = []
    gmail_events_out: list[dict[str, Any]] = []
    sources_by_job: dict[int, list[str]] = {}
    coverage_stats: dict[str, Any] = {}
    invalid_set: set[str] = set()

    proof_index = _build_proof_index(proofs_dir)

    seen_urls: set[str] = set()
    seen_company_role: set[tuple[str, str]] = set()

    if db_path.exists():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

            if "invalid_emails" in tables:
                for r in conn.execute(
                    "SELECT email, company_domain, reason, detected_at FROM invalid_emails ORDER BY detected_at DESC"
                ).fetchall():
                    email_val = str(r["email"] or "").strip()
                    if email_val:
                        invalid_set.add(email_val.lower())
                    disp_ts, _ = _parse_to_ist(r["detected_at"])
                    invalid_out.append(
                        {
                            "email": email_val,
                            "company_domain": str(r["company_domain"] or ""),
                            "reason": str(r["reason"] or ""),
                            "detected_at_ist": disp_ts,
                        }
                    )

            if "runs" in tables:
                for r in conn.execute("SELECT * FROM runs ORDER BY id DESC").fetchall():
                    runs_out.append(dict(r))

            if "approval_requests" in tables:
                for r in conn.execute("SELECT * FROM approval_requests ORDER BY id DESC LIMIT 200").fetchall():
                    approvals_out.append(dict(r))

            if "gmail_events" in tables:
                for r in conn.execute("SELECT * FROM gmail_events ORDER BY id DESC LIMIT 200").fetchall():
                    gmail_events_out.append(dict(r))

            followups_out: list[dict[str, Any]] = []
            if "follow_ups" in tables:
                for r in conn.execute(
                    """
                    SELECT f.id, f.job_id, f.provenance_event_id, f.channel, f.target,
                           f.due_at, f.timezone, f.status, f.cancel_reason, f.created_at,
                           j.company, j.role
                    FROM follow_ups f
                    LEFT JOIN jobs j ON j.id = f.job_id
                    ORDER BY f.id DESC LIMIT 200
                    """
                ).fetchall():
                    followups_out.append(dict(r))

            from db import list_stale_executing_approvals

            stale_exec_out = list_stale_executing_approvals(db_path) if "approval_requests" in tables else []

            if "job_sources" in tables:
                for r in conn.execute("SELECT job_id, source, source_url FROM job_sources ORDER BY id ASC").fetchall():
                    sources_by_job.setdefault(int(r["job_id"]), []).append(f"{r['source']}: {r['source_url']}")

            if "companies" in tables:
                active_by_dom: dict[str, int] = {}
                if "jobs" in tables:
                    for r in conn.execute(
                        "SELECT LOWER(company_domain) AS dom, COUNT(*) AS cnt FROM jobs WHERE verification_status = 'VERIFIED_ACTIVE' AND company_domain != '' GROUP BY LOWER(company_domain)"
                    ).fetchall():
                        active_by_dom[str(r["dom"])] = int(r["cnt"])
                for r in conn.execute("SELECT * FROM companies ORDER BY verified DESC, COALESCE(first_discovered_at, last_checked_at) DESC, id DESC").fetchall():
                    cd = dict(r)
                    dom = str(cd.get("company_domain") or "").lower()
                    cd["active_jobs_count"] = active_by_dom.get(dom, 0)
                    companies_out.append(cd)
                today_prefix = datetime.now(IST).strftime("%Y-%m-%d")
                ats_counts: dict[str, int] = {}
                for c in companies_out:
                    ap = str(c.get("ats_provider") or "").strip().lower() or "none"
                    ats_counts[ap] = ats_counts.get(ap, 0) + 1
                disc_errors_today = 0
                if "discovery_runs" in tables:
                    row_err = conn.execute(
                        "SELECT COALESCE(SUM(errors_count), 0) FROM discovery_runs WHERE recorded_at LIKE ?",
                        (f"{today_prefix}%",),
                    ).fetchone()
                    disc_errors_today = int(row_err[0] or 0) if row_err else 0
                coverage_stats = {
                    "total_companies": len(companies_out),
                    "new_companies_today": sum(1 for c in companies_out if str(c.get("first_discovered_at") or "").startswith(today_prefix)),
                    "verified_companies": sum(1 for c in companies_out if c.get("verified")),
                    "review_companies": sum(1 for c in companies_out if c.get("verification_status") in ("NEEDS_REVIEW", "UNVERIFIED")),
                    "scanned_companies": sum(1 for c in companies_out if c.get("last_success_at")),
                    "failed_companies": sum(1 for c in companies_out if c.get("last_error")),
                    "last_successful_scan": max((str(c.get("last_success_at") or "") for c in companies_out), default=""),
                    "ats_breakdown": ats_counts,
                    "discovery_errors": disc_errors_today,
                    "today_ist": today_prefix,
                }

            if "jobs" in tables:
                for r in conn.execute("SELECT * FROM jobs ORDER BY id DESC").fetchall():
                    row = dict(r)
                    job_id = int(row["id"])
                    url = str(row.get("url") or "").strip()
                    raw_company = str(row.get("company") or "").strip()
                    company = _clean_company_name(raw_company, url)
                    role = str(row.get("role") or "").strip()
                    source = str(row.get("source") or "").strip()
                    hr_email = str(row.get("hr_email") or "").strip()
                    err_text = str(row.get("error") or "").strip()
                    qa_text = str(row.get("qa_notes") or "").strip()
                    disp_ist, date_key = _parse_to_ist(row.get("updated_at") or row.get("created_at"))

                    from job_verifier import classify_location_and_tier

                    city, tier_val, _ = classify_location_and_tier(
                        job_location=str(row.get("job_location") or ""),
                        workplace_type=str(row.get("workplace_type") or ""),
                        india_remote_eligible=str(row.get("india_remote_eligible") or "UNKNOWN"),
                        company=company,
                        role=role,
                        url=url,
                        source=source,
                        hr_email=hr_email,
                    )
                    stored_tier = row.get("priority_tier")
                    if not str(row.get("job_location") or "").strip() and stored_tier in (1, 2, 3):
                        tier_val = int(stored_tier)
                    disc_score = row.get("discovery_score")
                    tail_score = row.get("tailor_score")
                    compat_score = (
                        tail_score
                        if tail_score is not None
                        else (disc_score if disc_score is not None else row.get("match_score"))
                    )
                    status_val = str(row.get("status") or "DISCOVERED").strip()
                    is_bounced = (status_val == "BOUNCED") or (bool(hr_email) and hr_email.lower() in invalid_set)

                    if url:
                        seen_urls.add(url.rstrip("/").lower())
                    if company:
                        seen_company_role.add((company.lower(), role.lower()))

                    jobs_out.append(
                        {
                            "id": job_id,
                            "origin": "state_db",
                            "date_ist": disp_ist,
                            "date_key": date_key,
                            "company": company,
                            "role": role,
                            "source": source,
                            "platform": source or "state_db",
                            "follow_up_due": "",
                            "city": city,
                            "priority_tier": tier_val,
                            "tier": tier_val,
                            "status": status_val,
                            "method": _infer_method(row),
                            "hr_email": hr_email,
                            "email_flag": _email_flag(hr_email),
                            "url": url,
                            "match_score": compat_score,
                            "discovery_score": disc_score,
                            "tailor_score": tail_score,
                            "match_category": str(row.get("match_category") or ""),
                            "match_explanation": str(row.get("match_explanation") or ""),
                            "verification_status": str(row.get("verification_status") or ""),
                            "verification_reason": str(row.get("verification_reason") or ""),
                            "ats_provider": str(row.get("ats_provider") or ""),
                            "job_location": str(row.get("job_location") or ""),
                            "india_remote_eligible": str(row.get("india_remote_eligible") or "UNKNOWN"),
                            "experience_req": str(row.get("experience_req") or "UNKNOWN"),
                            "company_size": str(row.get("company_size") or "UNKNOWN"),
                            "last_checked_at": str(row.get("last_checked_at") or ""),
                            "jd_text": str(row.get("jd_text") or "")[:4000],
                            "official_company_url": str(row.get("official_company_url") or ""),
                            "career_page_url": str(row.get("career_page_url") or ""),
                            "official_listing_url": str(row.get("official_listing_url") or ""),
                            "application_url": str(row.get("application_url") or ""),
                            "workplace_type": str(row.get("workplace_type") or ""),
                            "salary_text": str(row.get("salary_text") or ""),
                            "employment_type": str(row.get("employment_type") or ""),
                            "cover_letter_text": str(row.get("cover_letter_text") or "")[:2000],
                            "cover_letter_pdf": Path(str(row.get("cover_letter_pdf_path") or "")).name if row.get("cover_letter_pdf_path") else "",
                            "resume_path": Path(str(row.get("resume_path") or "")).name if row.get("resume_path") else "",
                            "email_send_allowed": bool(row.get("email_send_allowed")),
                            "application_answers_json": str(row.get("application_answers_json") or ""),
                            "prepared_at": str(row.get("prepared_at") or ""),
                            "discovery_sources": sources_by_job.get(job_id, []),
                            "reason": err_text or qa_text,
                            "is_bounced": is_bounced,
                            "proof": proof_index.get(job_id, ""),
                        }
                    )
            if "skipped_blocklist" in tables:
                for r in conn.execute("SELECT url, company FROM skipped_blocklist").fetchall():
                    u_k = str(r["url"] or "").strip().rstrip("/").lower()
                    if u_k:
                        seen_urls.add(u_k)
                    c_k = _clean_company_name(str(r["company"] or ""), "").lower()
                    if c_k:
                        seen_company_role.add((c_k, "__block__"))
        finally:
            conn.close()

    seen_db_companies = {c.lower() for (c, _) in seen_company_role if c}

    # Read-only legacy tracker ingestion & deduplication
    legacy_merged = 0
    if resume_root is not None:
        raw_legacy = _discover_legacy_rows(resume_root)
        next_legacy_id = 100001
        for lr in raw_legacy:
            url = str(lr.get("url") or "").strip()
            url_key = url.rstrip("/").lower() if url else ""
            company = _clean_company_name(str(lr.get("company") or ""), url)
            role = str(lr.get("role") or "").strip()
            cr_key = (company.lower(), role.lower())
            lr_status = str(lr.get("status") or "DISCOVERED").strip().upper()

            if url_key and url_key in seen_urls:
                continue
            if company and cr_key in seen_company_role:
                continue
            if lr_status == "DISCOVERED":
                if company and company.lower() in seen_db_companies:
                    continue
                if not url or _is_search_url(url) or url_key.endswith(("/careers", "/careers/apply.html")):
                    continue

            if url_key and not _is_search_url(url):
                seen_urls.add(url_key)
            if company:
                seen_company_role.add(cr_key)

            from job_verifier import classify_location_and_tier

            hr_email = str(lr.get("hr_email") or "").strip()
            disp_ist, date_key = _parse_to_ist(lr.get("raw_ts"))
            city, tier_val, _ = classify_location_and_tier(
                job_location=str(lr.get("location") or ""),
                workplace_type=str(lr.get("work_mode") or ""),
                company=company,
                role=role,
                url=url,
                source=str(lr.get("source") or ""),
                hr_email=hr_email,
            )
            is_bounced = bool(hr_email) and hr_email.lower() in invalid_set

            jobs_out.append(
                {
                    "id": next_legacy_id,
                    "origin": str(lr.get("origin") or "legacy"),
                    "date_ist": disp_ist,
                    "date_key": date_key,
                    "company": company,
                    "role": role,
                    "source": str(lr.get("source") or "legacy"),
                    "platform": str(lr.get("platform") or lr.get("source") or "legacy").strip(),
                    "follow_up_due": str(lr.get("follow_up_due") or "").strip(),
                    "city": city,
                    "priority_tier": tier_val,
                    "tier": tier_val,
                    "status": str(lr.get("status") or "DISCOVERED"),
                    "method": _infer_method(lr),
                    "hr_email": hr_email,
                    "email_flag": _email_flag(hr_email),
                    "url": url,
                    "match_score": None,
                    "discovery_score": None,
                    "tailor_score": None,
                    "reason": str(lr.get("reason") or ""),
                    "is_bounced": is_bounced,
                    "proof": "",
                }
            )
            next_legacy_id += 1
            legacy_merged += 1

    # Default sort: priority_tier ASC, date_ist DESC
    jobs_out.sort(key=lambda j: (j["priority_tier"], -(int(j["date_key"].replace("-", "")) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", j["date_key"]) else 0), -j["id"]))

    tracker_sheets = _load_tracker_extra_sheets(resume_root)
    from db import get_discovery_health
    discovery_health = get_discovery_health(db_path)

    return {
        "generated_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
        "legacy_merged": legacy_merged,
        "jobs": jobs_out,
        "runs": runs_out,
        "invalid_emails": invalid_out,
        "companies": companies_out,
        "approval_requests": approvals_out,
        "gmail_events": gmail_events_out,
        "follow_ups": followups_out,
        "stale_executing": stale_exec_out,
        "coverage_stats": coverage_stats,
        "discovery_health": discovery_health,
        "tracker_sheets": tracker_sheets,
        "city_coords": {k: [v[0], v[1]] for k, v in CITY_COORDS.items()},
        "city_svg_coords": {k: [v[0], v[1]] for k, v in CITY_SVG_COORDS.items()},
    }


def _render_html(payload: dict[str, Any]) -> str:
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Auto-Apply Tracker Dashboard</title>
  <link
    rel="stylesheet"
    href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
    crossorigin=""
  />
  <style>
    :root, [data-theme="dark"] {{
      --bg: #0b1120;
      --bg-glow: rgba(56, 189, 248, 0.06);
      --surface: #111a2e;
      --surface-alt: #16223b;
      --surface-hover: rgba(56, 189, 248, 0.065);
      --border: #233252;
      --border-soft: rgba(148, 163, 184, 0.16);
      --text: #e6edf7;
      --muted: #93a4be;
      --accent: #38bdf8;
      --accent-soft: rgba(56, 189, 248, 0.14);
      --green: #22c55e;
      --green-soft: rgba(34, 197, 94, 0.14);
      --amber: #f59e0b;
      --amber-soft: rgba(245, 158, 11, 0.15);
      --red: #f87171;
      --red-soft: rgba(239, 68, 68, 0.16);
      --purple: #c084fc;
      --purple-soft: rgba(168, 85, 247, 0.16);
      --map-bg: #0a1222;
      --svg-land: #1c2942;
      --svg-stroke: #475b7d;
      --shadow-sm: 0 1px 2px rgba(2, 6, 23, 0.25);
      --shadow-md: 0 10px 28px rgba(2, 6, 23, 0.35);
      --radius: 14px;
      --radius-sm: 9px;
      --color-scheme: dark;
    }}
    [data-theme="light"] {{
      --bg: #f4f7fb;
      --bg-glow: rgba(2, 132, 199, 0.06);
      --surface: #ffffff;
      --surface-alt: #f8fafc;
      --surface-hover: rgba(2, 132, 199, 0.05);
      --border: #dbe3ee;
      --border-soft: rgba(15, 23, 42, 0.08);
      --text: #0f172a;
      --muted: #52627a;
      --accent: #0284c7;
      --accent-soft: rgba(2, 132, 199, 0.1);
      --green: #15803d;
      --green-soft: rgba(22, 163, 74, 0.11);
      --amber: #b45309;
      --amber-soft: rgba(217, 119, 6, 0.12);
      --red: #b91c1c;
      --red-soft: rgba(220, 38, 38, 0.1);
      --purple: #7e22ce;
      --purple-soft: rgba(126, 34, 206, 0.1);
      --map-bg: #e8eef6;
      --svg-land: #dde6f2;
      --svg-stroke: #8599b5;
      --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.05);
      --shadow-md: 0 10px 28px rgba(15, 23, 42, 0.08);
      --color-scheme: light;
    }}
    *, *::before, *::after {{ box-sizing: border-box; }}
    html {{
      -webkit-text-size-adjust: 100%;
      color-scheme: var(--color-scheme);
    }}
    body {{
      margin: 0;
      min-height: 100dvh;
      font-family: Inter, ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background:
        radial-gradient(1100px 420px at 50% -120px, var(--bg-glow), transparent 70%),
        var(--bg);
      color: var(--text);
      line-height: 1.48;
      overflow-x: hidden;
      transition: background-color 0.18s ease, color 0.18s ease;
    }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.92em;
      padding: 1px 5px;
      border-radius: 5px;
      background: var(--surface-alt);
      border: 1px solid var(--border-soft);
    }}
    .container {{
      width: 100%;
      max-width: 1560px;
      margin: 0 auto;
      padding: max(16px, env(safe-area-inset-top)) max(18px, env(safe-area-inset-right)) max(48px, env(safe-area-inset-bottom)) max(18px, env(safe-area-inset-left));
    }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px 16px;
      padding: 14px 18px;
      margin-bottom: 16px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: var(--shadow-sm);
    }}
    .header-brand {{ min-width: 0; }}
    .header-right {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
    }}
    h1 {{
      margin: 0;
      font-size: clamp(18px, 2.2vw, 23px);
      font-weight: 750;
      letter-spacing: -0.025em;
      line-height: 1.2;
    }}
    .subtitle {{ font-size: 12.5px; color: var(--muted); margin-top: 3px; }}
    .meta-pill {{
      display: inline-flex;
      align-items: center;
      padding: 5px 10px;
      border-radius: 999px;
      background: var(--surface-alt);
      border: 1px solid var(--border);
      font-size: 12px;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
      max-width: 100%;
    }}
    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(9, minmax(0, 1fr));
      gap: 10px;
      margin-bottom: 16px;
    }}
    @media (max-width: 1380px) {{ .kpi-grid {{ grid-template-columns: repeat(5, minmax(0, 1fr)); }} }}
    @media (max-width: 960px) {{ .kpi-grid {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }} }}
    @media (max-width: 520px) {{
      .kpi-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }}
      .kpi-grid .kpi-card:last-child {{ grid-column: 1 / -1; }}
    }}
    .kpi-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 13px 14px;
      box-shadow: var(--shadow-sm);
      min-width: 0;
      transition: border-color 0.15s ease, transform 0.15s ease;
    }}
    .kpi-card:hover {{ border-color: rgba(56, 189, 248, 0.45); transform: translateY(-1px); }}
    .kpi-label {{
      font-size: 10.5px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.055em;
      color: var(--muted);
      margin-bottom: 6px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .kpi-value {{
      font-size: clamp(20px, 2vw, 24px);
      font-weight: 750;
      letter-spacing: -0.02em;
      color: var(--text);
      font-variant-numeric: tabular-nums;
      line-height: 1.15;
    }}
    .kpi-value.small {{ font-size: 12.5px; font-weight: 600; padding-top: 5px; line-height: 1.3; }}
    .kpi-green {{ color: var(--green); }}
    .kpi-amber {{ color: var(--amber); }}
    .kpi-red {{ color: var(--red); }}
    .kpi-accent {{ color: var(--accent); }}
    .panel {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 15px 16px;
      margin-bottom: 16px;
      box-shadow: var(--shadow-sm);
      min-width: 0;
    }}
    .filters-grid {{
      display: grid;
      grid-template-columns: minmax(220px, 1.8fr) repeat(3, minmax(0, 1fr));
      gap: 10px 12px;
      align-items: end;
    }}
    .filters-grid .date-pair {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      gap: 8px;
    }}
    @media (max-width: 1080px) {{
      .filters-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    }}
    @media (max-width: 600px) {{
      .filters-grid {{ grid-template-columns: 1fr; }}
    }}
    label.field {{
      display: flex;
      flex-direction: column;
      gap: 5px;
      font-size: 11.5px;
      font-weight: 600;
      color: var(--muted);
      min-width: 0;
    }}
    input[type="text"], input[type="date"], select {{
      width: 100%;
      min-width: 0;
      min-height: 36px;
      background: var(--surface-alt);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: var(--radius-sm);
      padding: 7px 10px;
      font-size: 13px;
      font-family: inherit;
      outline: none;
      transition: border-color 0.14s ease, box-shadow 0.14s ease;
    }}
    input:focus, select:focus {{
      border-color: var(--accent);
      box-shadow: 0 0 0 3px var(--accent-soft);
    }}
    .controls-row {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px 12px;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid var(--border-soft);
    }}
    .chips {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      min-width: 0;
      flex: 1 1 320px;
    }}
    .chip {{
      background: var(--surface-alt);
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 5px 11px;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
      transition: all 0.14s ease;
    }}
    .chip:hover {{ border-color: var(--accent); color: var(--text); }}
    .chip.active {{
      background: var(--accent-soft);
      color: var(--accent);
      border-color: var(--accent);
    }}
    .actions {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px 10px;
    }}
    .toggle {{
      display: inline-flex;
      align-items: center;
      gap: 7px;
      font-size: 12.5px;
      color: var(--text);
      cursor: pointer;
      user-select: none;
      min-height: 34px;
    }}
    .toggle input {{ width: 15px; height: 15px; accent-color: var(--accent); }}
    button.btn, a.btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 5px;
      min-height: 34px;
      background: var(--surface-alt);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: var(--radius-sm);
      padding: 6px 12px;
      font-size: 12.5px;
      font-weight: 600;
      font-family: inherit;
      cursor: pointer;
      text-decoration: none;
      white-space: nowrap;
      transition: border-color 0.14s ease, color 0.14s ease, background-color 0.14s ease;
    }}
    button.btn:hover:not(:disabled), a.btn:hover {{
      border-color: var(--accent);
      color: var(--accent);
      text-decoration: none;
    }}
    button.btn:disabled {{ opacity: 0.45; cursor: not-allowed; }}
    button.btn-primary {{
      background: #0284c7;
      border-color: #0284c7;
      color: #fff;
    }}
    button.btn-primary:hover:not(:disabled) {{
      background: #0369a1;
      border-color: #0369a1;
      color: #fff;
    }}
    .btn-sm {{
      min-height: 28px;
      padding: 3px 9px;
      font-size: 11px;
    }}
    .btn-apply {{ color: var(--green); border-color: rgba(34, 197, 94, 0.45); }}
    .btn-skip {{ color: var(--red); border-color: rgba(239, 68, 68, 0.42); }}
    .add-company-details {{
      margin-top: 12px;
      border-top: 1px solid var(--border-soft);
      padding-top: 12px;
    }}
    .add-company-details summary {{
      cursor: pointer;
      font-weight: 650;
      font-size: 13px;
      color: var(--text);
      list-style: none;
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .add-company-details summary::before {{
      content: "▸";
      color: var(--accent);
      transition: transform 0.15s ease;
    }}
    .add-company-details[open] summary::before {{ transform: rotate(90deg); }}
    .add-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
      gap: 9px;
      margin-top: 12px;
      align-items: center;
    }}
    .map-header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 8px 12px;
      margin-bottom: 12px;
      font-size: 13px;
    }}
    .map-title-group {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px 10px;
    }}
    #india-map {{
      height: clamp(280px, 44vw, 400px);
      width: 100%;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--map-bg);
    }}
    #svg-map-wrap {{
      display: none;
      position: relative;
      width: 100%;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: radial-gradient(circle at 32% 45%, rgba(56, 189, 248, 0.08), var(--map-bg) 68%);
      padding: 12px;
      grid-template-columns: minmax(0, 1.15fr) minmax(0, 0.85fr);
      gap: 14px;
      align-items: stretch;
    }}
    #svg-map-wrap.active {{ display: grid; }}
    @media (max-width: 880px) {{
      #svg-map-wrap.active {{ grid-template-columns: 1fr; }}
    }}
    .svg-stage {{
      display: flex;
      align-items: center;
      justify-content: center;
      position: relative;
      background: rgba(15, 23, 42, 0.22);
      border-radius: 10px;
      border: 1px solid var(--border-soft);
      padding: 8px;
      min-width: 0;
    }}
    [data-theme="light"] .svg-stage {{ background: rgba(255, 255, 255, 0.65); }}
    #svg-india {{
      width: 100%;
      max-width: 430px;
      height: auto;
      max-height: 400px;
      display: block;
    }}
    .map-sidebar {{
      display: flex;
      flex-direction: column;
      gap: 10px;
      justify-content: space-between;
      min-width: 0;
    }}
    #svg-tooltip {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 14px;
      font-size: 12.5px;
      color: var(--text);
      min-height: 86px;
    }}
    #city-ranking {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 14px;
      flex: 1;
      overflow-y: auto;
      max-height: 290px;
    }}
    .rank-row {{
      display: flex;
      flex-direction: column;
      gap: 4px;
      padding: 6px 8px;
      border-radius: 7px;
      cursor: pointer;
      transition: background 0.12s ease;
    }}
    .rank-row:hover {{ background: var(--surface-hover); }}
    .rank-row.active {{ background: var(--accent-soft); outline: 1px solid var(--accent); }}
    .rank-top {{
      display: flex;
      justify-content: space-between;
      font-size: 12px;
      gap: 8px;
      font-variant-numeric: tabular-nums;
    }}
    .rank-bar-bg {{ height: 5px; width: 100%; border-radius: 999px; background: rgba(148,163,184,0.18); overflow: hidden; }}
    .rank-bar-fill {{ height: 100%; border-radius: 999px; }}
    .dist-bar {{
      display: flex;
      height: 11px;
      width: 100%;
      border-radius: 999px;
      overflow: hidden;
      background: rgba(148, 163, 184, 0.15);
      margin: 0 0 10px;
    }}
    .dist-seg {{ height: 100%; cursor: pointer; transition: opacity 0.15s ease; }}
    .dist-seg:hover {{ opacity: 0.82; }}
    .dist-legend {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px 14px;
      font-size: 11.5px;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
    }}
    .tag-legacy {{ background: var(--purple-soft); color: var(--purple); font-weight: 700; }}
    .table-meta {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 8px 12px;
      margin-bottom: 10px;
      font-size: 13px;
      color: var(--muted);
    }}
    .table-meta select {{ width: auto; min-width: 78px; }}
    .table-wrap {{
      width: 100%;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
      border: 1px solid var(--border);
      border-radius: 10px;
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
    thead th {{
      position: sticky;
      top: 0;
      z-index: 1;
      background: var(--surface-alt);
      color: var(--muted);
      text-align: left;
      padding: 10px 11px;
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
      font-size: 11.5px;
      font-weight: 650;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      cursor: pointer;
      user-select: none;
    }}
    thead th:hover {{ color: var(--text); }}
    tbody td {{
      padding: 9px 11px;
      border-bottom: 1px solid var(--border-soft);
      vertical-align: top;
      max-width: 280px;
      overflow-wrap: break-word;
    }}
    tbody td[data-label="Role"] {{ min-width: 140px; }}
    tbody td[data-label="Company"] {{ min-width: 165px; }}
    tbody td[data-label="Contact"] {{ overflow-wrap: anywhere; min-width: 170px; }}
    tbody td[data-label="Notes"] {{ min-width: 150px; }}
    tbody tr:last-child td {{ border-bottom: none; }}
    tbody tr:hover {{ background: var(--surface-hover); }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .badge {{
      display: inline-flex;
      align-items: center;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 10.5px;
      font-weight: 700;
      letter-spacing: 0.02em;
      white-space: nowrap;
    }}
    .st-APPLIED_EMAIL, .st-APPLIED_FORM, .st-APPLIED_LEGACY, .st-INTERVIEW {{ background: var(--green-soft); color: var(--green); }}
    .st-BOUNCED {{ background: var(--red-soft); color: var(--red); }}
    .st-MANUAL_REVIEW, .st-NEEDS_CAPTCHA {{ background: var(--amber-soft); color: var(--amber); }}
    .st-ERROR, .st-QA_REJECTED, .st-REJECTED {{ background: var(--red-soft); color: var(--red); }}
    .st-DISCOVERED, .st-QA_APPROVED {{ background: var(--accent-soft); color: var(--accent); }}
    .st-SKIPPED {{ background: rgba(100,116,139,0.2); color: var(--muted); }}
    .tag {{
      display: inline-block;
      margin-top: 3px;
      margin-right: 4px;
      padding: 1px 6px;
      border-radius: 4px;
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.02em;
    }}
    .tag-bounced {{ background: var(--red-soft); color: var(--red); }}
    .tag-placeholder {{ background: rgba(244,63,94,0.18); color: #fb7185; }}
    [data-theme="light"] .tag-placeholder {{ color: #be123c; }}
    .tag-generic {{ background: var(--amber-soft); color: var(--amber); }}
    .tag-origin {{ background: rgba(148,163,184,0.16); color: var(--muted); font-weight: 600; }}
    .cell-actions {{ display: flex; flex-wrap: wrap; gap: 5px; }}
    .pager {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-top: 12px;
      font-size: 12.5px;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
    }}
    details.panel summary {{
      cursor: pointer;
      font-weight: 650;
      font-size: 14px;
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }}
    details.panel summary::-webkit-details-marker {{ display: none; }}
    details.panel summary::after {{
      content: "Expand";
      font-size: 11px;
      font-weight: 600;
      color: var(--muted);
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface-alt);
    }}
    details.panel[open] summary {{ margin-bottom: 12px; }}
    details.panel[open] summary::after {{ content: "Hide"; color: var(--accent); border-color: var(--accent); }}
    .muted {{ color: var(--muted); }}
    .legend {{ display: flex; flex-wrap: wrap; gap: 8px 12px; font-size: 12px; color: var(--muted); align-items: center; }}
    .dot {{ display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 5px; vertical-align: middle; }}
    /* Proof modal */
    .modal-backdrop {{
      display: none;
      position: fixed;
      inset: 0;
      background: rgba(11, 17, 32, 0.84);
      backdrop-filter: blur(4px);
      z-index: 9999;
      align-items: center;
      justify-content: center;
      padding: 16px;
    }}
    .modal-backdrop.open {{ display: flex; }}
    .modal-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      max-width: min(96vw, 1180px);
      max-height: 92dvh;
      overflow: auto;
      padding: 14px;
      box-shadow: var(--shadow-md);
    }}
    .modal-head {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 10px;
      font-size: 13px;
    }}
    .modal-card img {{ max-width: 100%; max-height: 76dvh; border-radius: 8px; display: block; margin: 0 auto; }}
    /* Mobile responsive layout & card view for main jobs table */
    @media (max-width: 768px) {{
      .container {{ padding: 10px 10px 36px; }}
      header {{ padding: 12px 13px; }}
      .header-right {{ width: 100%; justify-content: space-between; }}
      .panel {{ padding: 12px 12px; border-radius: 12px; }}
      .chips {{
        flex-wrap: nowrap;
        overflow-x: auto;
        -webkit-overflow-scrolling: touch;
        padding-bottom: 4px;
        flex: 1 1 100%;
      }}
      .actions {{ width: 100%; justify-content: space-between; }}
      .jobs-table-wrap {{ border: none; overflow: visible; }}
      table.jobs-table,
      table.jobs-table tbody,
      table.jobs-table tr,
      table.jobs-table td {{ display: block; width: 100%; }}
      table.jobs-table thead {{ display: none; }}
      table.jobs-table tbody tr {{
        background: var(--surface-alt);
        border: 1px solid var(--border);
        border-radius: 12px;
        padding: 10px 12px;
        margin-bottom: 10px;
      }}
      table.jobs-table tbody tr:hover {{ background: var(--surface-alt); }}
      table.jobs-table tbody td {{
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        gap: 12px;
        padding: 5px 0;
        border-bottom: 1px dashed var(--border-soft);
        max-width: none;
        text-align: right;
        white-space: normal !important;
      }}
      table.jobs-table tbody td:last-child {{ border-bottom: none; padding-top: 8px; }}
      table.jobs-table tbody td::before {{
        content: attr(data-label);
        font-size: 10.5px;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.04em;
        color: var(--muted);
        text-align: left;
        flex: 0 0 92px;
        padding-top: 2px;
      }}
      table.jobs-table tbody td[data-label="Company"] {{
        flex-direction: column;
        align-items: flex-start;
        text-align: left;
        padding-top: 2px;
      }}
      table.jobs-table tbody td[data-label="Company"]::before {{ display: none; }}
      table.jobs-table tbody td[data-label="Company"] > strong {{ font-size: 14px; }}
      table.jobs-table tbody td[data-label="Contact"] .cell-contact {{
        display: flex; flex-direction: column; align-items: flex-end; gap: 3px; min-width: 0; flex: 1;
      }}
      table.jobs-table tbody td[data-label="Contact"] .cell-contact br {{ display: none; }}
      table.jobs-table tbody td[data-label="Contact"] .cell-contact a {{ word-break: break-all; }}
      table.jobs-table tbody td[colspan] {{ display: block; text-align: center; }}
      table.jobs-table tbody td[colspan]::before {{ display: none; }}
      table.jobs-table tbody td .cell-actions {{ justify-content: flex-end; }}
    }}
    @media (max-width: 480px) {{
      .actions button.btn {{ flex: 1 1 auto; }}
      .meta-pill {{ font-size: 11px; }}
      .map-header {{ font-size: 12.5px; }}
      button.btn, a.btn, input[type="text"], input[type="date"], select {{ min-height: 38px; }}
    }}
    @media (prefers-reduced-motion: reduce) {{
      *, *::before, *::after {{ transition: none !important; animation: none !important; }}
    }}
    .ui-toast {{
      position: fixed; right: 20px; bottom: 20px; z-index: 9999;
      background: var(--surface); color: var(--text);
      border: 1px solid var(--border); border-left: 4px solid #22c55e;
      border-radius: 10px; padding: 10px 16px; font-size: 13px; font-weight: 600;
      box-shadow: 0 10px 28px rgba(0,0,0,0.28);
      opacity: 0; transform: translateY(10px); pointer-events: none;
      transition: opacity 0.2s ease, transform 0.2s ease;
    }}
    .ui-toast.show {{ opacity: 1; transform: translateY(0); }}
    .ui-toast.err {{ border-left-color: #ef4444; }}
    @keyframes rowFlash {{
      0% {{ background-color: rgba(34, 197, 94, 0.22); }}
      100% {{ background-color: transparent; }}
    }}
    tr.row-flash {{ animation: rowFlash 0.9s ease-out; }}
  </style>
</head>
<body>
  <div id="ui-toast" class="ui-toast" role="status" aria-live="polite"></div>
  <div class="container">
    <header>
      <div class="header-brand">
        <h1>Auto-Apply Tracker Dashboard</h1>
        <div class="subtitle">Unified tracker: <code>state.db</code> + read-only legacy Excel/CSV/JSON/SQLite trackers</div>
      </div>
      <div class="header-right">
        <span class="meta-pill" id="header-meta"></span>
        <button class="btn" id="btn-theme" type="button">Light Mode</button>
      </div>
    </header>

    <section class="kpi-grid" id="kpi-grid"></section>

    <section class="panel" style="padding:12px 16px;">
      <div class="dist-bar" id="dist-bar"></div>
      <div class="dist-legend" id="dist-legend"></div>
    </section>

    <section class="panel">
      <div class="filters-grid">
        <label class="field">
          Search (Company / Role / Email / URL)
          <input type="text" id="f-search" placeholder="e.g. flutter, ahmedabad, tcs..." />
        </label>
        <label class="field">
          Origin
          <select id="f-origin">
            <option value="">All Origins</option>
          </select>
        </label>
        <label class="field">
          Platform
          <select id="f-platform">
            <option value="">All Platforms</option>
          </select>
        </label>
        <label class="field">
          Status
          <select id="f-status">
            <option value="">All Statuses</option>
          </select>
        </label>
        <label class="field">
          Priority Tier
          <select id="f-tier">
            <option value="">All Tiers</option>
            <option value="1">Tier 1 (Ahm / Gnr / GIFT)</option>
            <option value="2">Tier 2 (Remote / Gujarat)</option>
            <option value="3">Tier 3 (Other India / Ent)</option>
          </select>
        </label>
        <label class="field">
          City / Region
          <select id="f-city">
            <option value="">All Cities</option>
          </select>
        </label>
        <div class="date-pair">
          <label class="field">
            From
            <input type="date" id="f-from" />
          </label>
          <label class="field">
            To
            <input type="date" id="f-to" />
          </label>
        </div>
      </div>

      <div class="controls-row">
        <div class="chips" id="status-chips"></div>
        <div class="actions">
          <label class="toggle">
            <input type="checkbox" id="f-hide-bad" checked />
            Hide Bounced / Skipped
          </label>
          <button class="btn" id="btn-reset" type="button">Reset Filters</button>
          <button class="btn btn-primary" id="btn-export" type="button">Export Filtered CSV</button>
        </div>
      </div>

      <details class="add-company-details">
        <summary>Add / Mark Flutter Company Directly (saves to state.db)</summary>
        <div class="add-grid">
          <input type="text" id="add-company" placeholder="Company name *" />
          <input type="text" id="add-url" placeholder="Website / Career URL (optional)" />
          <input type="text" id="add-email" placeholder="HR Email (optional)" />
          <select id="add-tier">
            <option value="1">Tier 1 (Local: Ahd/Gnr/GIFT)</option>
            <option value="2">Tier 2 (India / Remote)</option>
          </select>
          <select id="add-status">
            <option value="APPLIED_FORM">Applied (Manual / Portal)</option>
            <option value="APPLIED_EMAIL">Applied (Email)</option>
            <option value="BOUNCED">Bounced</option>
            <option value="MANUAL_REVIEW">Needs Manual Apply</option>
            <option value="DISCOVERED">Queue (DISCOVERED)</option>
            <option value="SKIPPED">Skipped (No Flutter)</option>
          </select>
          <input type="text" id="add-note" placeholder="Note (e.g. Flutter hai, applied on LinkedIn)" />
          <button class="btn btn-primary" id="btn-add-job" type="button">Save Company</button>
          <span id="add-job-msg" class="muted" style="font-size:12px;"></span>
        </div>
      </details>
    </section>

    <section class="panel">
      <div class="map-header">
        <div class="map-title-group">
          <strong>India Opportunities Map</strong>
          <button class="btn btn-sm" id="btn-map-mode" type="button">Switch to Offline SVG</button>
        </div>
        <div class="legend">
          <span><span class="dot" style="background:#22c55e;"></span>Applied</span>
          <span><span class="dot" style="background:#f59e0b;"></span>Manual / CAPTCHA</span>
          <span><span class="dot" style="background:#ef4444;"></span>Error / Bounced</span>
          <span><span class="dot" style="background:#38bdf8;"></span>Discovered</span>
          <span id="remote-summary" class="muted"></span>
        </div>
      </div>
      <div id="india-map"></div>
      <div id="svg-map-wrap">
        <div class="svg-stage">
          <svg id="svg-india" viewBox="0 0 420 460" aria-label="Accurate Offline India Map">
            <defs>
              <linearGradient id="india-fill" x1="0%" y1="0%" x2="100%" y2="100%">
                <stop offset="0%" stop-color="var(--svg-land)" stop-opacity="0.98" />
                <stop offset="100%" stop-color="var(--surface-alt)" stop-opacity="0.9" />
              </linearGradient>
              <filter id="hub-glow" x="-60%" y="-60%" width="220%" height="220%">
                <feGaussianBlur stdDeviation="3.2" result="blur" />
                <feMerge>
                  <feMergeNode in="blur" />
                  <feMergeNode in="SourceGraphic" />
                </feMerge>
              </filter>
              <filter id="land-shadow" x="-10%" y="-10%" width="120%" height="120%">
                <feDropShadow dx="0" dy="4" stdDeviation="6" flood-color="#020617" flood-opacity="0.38" />
              </filter>
            </defs>
            <!-- Soft graticule lines -->
            <g stroke="var(--border)" stroke-width="0.6" stroke-dasharray="3,5" opacity="0.45">
              <line x1="20" y1="115" x2="400" y2="115" />
              <line x1="20" y1="215" x2="400" y2="215" />
              <line x1="20" y1="315" x2="400" y2="315" />
              <line x1="110" y1="20" x2="110" y2="440" />
              <line x1="210" y1="20" x2="210" y2="440" />
              <line x1="310" y1="20" x2="310" y2="440" />
            </g>
            <!-- Official India outline (290-pt) -->
            <path
              d="{INDIA_SVG_PATH}"
              fill="url(#india-fill)"
              stroke="var(--svg-stroke)"
              stroke-width="1.5"
              stroke-linejoin="round"
              filter="url(#land-shadow)"
            />
            <!-- Priority Tier 1 Gujarat highlight callout (Ahmedabad / Gandhinagar / GIFT City) -->
            <g id="gujarat-callout" opacity="0.92">
              <circle cx="81" cy="212" r="21" fill="rgba(56,189,248,0.10)" stroke="#38bdf8" stroke-width="1.2" stroke-dasharray="3,3" />
              <line x1="63" y1="202" x2="28" y2="176" stroke="#38bdf8" stroke-width="1" opacity="0.8" />
              <rect x="6" y="152" width="112" height="24" rx="5" fill="var(--surface)" stroke="#38bdf8" stroke-width="0.9" />
              <text x="62" y="167" text-anchor="middle" fill="#38bdf8" font-size="8.5" font-weight="700">T1: Ahm / Gnr / GIFT</text>
            </g>
            <g id="svg-bubbles"></g>
            <g id="svg-labels"></g>
          </svg>
        </div>
        <div class="map-sidebar">
          <div id="svg-tooltip">
            <strong>India Map Summary</strong>
            <p class="muted" style="margin:6px 0 0;">Hover or click any city bubble to inspect and filter jobs.</p>
          </div>
          <div id="city-ranking"></div>
        </div>
      </div>
    </section>

    <section class="panel">
      <div class="table-meta">
        <span id="table-count">Showing 0 rows</span>
        <label style="display:flex; align-items:center; gap:6px;">
          Rows/page
          <select id="f-pagesize">
            <option value="50">50</option>
            <option value="100">100</option>
            <option value="99999">All</option>
          </select>
        </label>
      </div>
      <div class="table-wrap jobs-table-wrap">
        <table class="jobs-table">
          <thead>
            <tr>
              <th data-sort="priority_tier">Tier</th>
              <th data-sort="date_ist">Date (IST)</th>
              <th data-sort="follow_up_due">Follow-up Due</th>
              <th data-sort="company">Company / Origin</th>
              <th data-sort="role">Role</th>
              <th data-sort="city">City</th>
              <th data-sort="platform">Platform</th>
              <th data-sort="status">Status</th>
              <th data-sort="method">Method</th>
              <th data-sort="hr_email">HR Email / URL</th>
              <th data-sort="reason">Reason / Error</th>
              <th>Proof</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody id="jobs-tbody"></tbody>
        </table>
      </div>
      <div class="pager">
        <span id="page-info">Page 1 / 1</span>
        <div style="display:flex; gap:8px;">
          <button class="btn" id="btn-prev" type="button">Prev</button>
          <button class="btn" id="btn-next" type="button">Next</button>
        </div>
      </div>
    </section>

    <details class="panel">
      <summary id="platforms-summary">Platforms Overview (Excel Tracker)</summary>
      <div class="table-wrap">
        <table id="platforms-table">
          <thead id="platforms-thead"></thead>
          <tbody id="platforms-tbody"></tbody>
        </table>
      </div>
    </details>

    <details class="panel">
      <summary id="routine-summary">Daily &amp; Weekly Routine (Excel Tracker)</summary>
      <ul id="routine-list" style="margin:10px 0 4px; padding-left:20px; line-height:1.7;"></ul>
    </details>

    <details class="panel">
      <summary id="searchlog-summary">Search Log (Excel Tracker)</summary>
      <div class="table-wrap">
        <table id="searchlog-table">
          <thead id="searchlog-thead"></thead>
          <tbody id="searchlog-tbody"></tbody>
        </table>
      </div>
    </details>

    <details class="panel">
      <summary id="runs-summary">Recent Pipeline Runs</summary>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>ID</th><th>Run Date</th><th>Found</th><th>QA Approved</th><th>QA Rejected</th>
              <th>Applied Email</th><th>Applied Form</th><th>Manual Review</th><th>Needs CAPTCHA</th><th>Errors</th>
            </tr>
          </thead>
          <tbody id="runs-tbody"></tbody>
        </table>
      </div>
    </details>

    <details class="panel">
      <summary id="invalid-summary">Bounced / Invalid Emails</summary>
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>Email</th><th>Domain</th><th>Reason</th><th>Detected At (IST)</th></tr>
          </thead>
          <tbody id="invalid-tbody"></tbody>
        </table>
      </div>
    </details>
  </div>

  <!-- Proof Screenshot Modal -->
  <div class="modal-backdrop" id="proof-modal" role="dialog" aria-modal="true" aria-label="Proof Screenshot">
    <div class="modal-card">
      <div class="modal-head">
        <strong id="proof-modal-title">Proof Screenshot</strong>
        <div style="display:flex; gap:8px;">
          <a id="proof-modal-link" class="btn" href="#" target="_blank" rel="noopener noreferrer">Open File</a>
          <button class="btn" id="proof-modal-close" type="button">Close</button>
        </div>
      </div>
      <img id="proof-modal-img" src="" alt="Proof Screenshot" />
    </div>
  </div>

  <script id="dashboard-data" type="application/json">{safe_json}</script>
  <script
    src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
    crossorigin=""
  ></script>
  <script>
    (function () {{
      const DATA = JSON.parse(document.getElementById("dashboard-data").textContent);
      const JOBS = DATA.jobs || [];
      const RUNS = DATA.runs || [];
      const INVALID = DATA.invalid_emails || [];
      const TRACKER_SHEETS = DATA.tracker_sheets || {{ platforms: [], daily_routine: [], search_log: [], search_log_name: "Search log" }};
      const COORDS = DATA.city_coords || {{}};
      const SVG_COORDS = DATA.city_svg_coords || {{}};

      const state = {{
        search: "",
        origin: "",
        platform: "",
        status: "",
        tier: "",
        city: "",
        dateFrom: "",
        dateTo: "",
        hideBad: true,
        sortKey: "priority_tier",
        sortDir: "asc",
        page: 1,
        pageSize: 50,
        useSvgMap: true,
      }};

      const esc = (s) =>
        String(s ?? "")
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;")
          .replace(/'/g, "&#39;");

      const countBy = (arr, fn) => arr.reduce((acc, x) => acc + (fn(x) ? 1 : 0), 0);

      // Theme persistence
      const savedTheme = (() => {{ try {{ return localStorage.getItem("aa-theme"); }} catch {{ return null; }} }})();
      if (savedTheme === "light" || savedTheme === "dark") {{
        document.documentElement.setAttribute("data-theme", savedTheme);
      }}
      function syncThemeBtn() {{
        const cur = document.documentElement.getAttribute("data-theme") || "dark";
        document.getElementById("btn-theme").textContent = cur === "dark" ? "Light Mode" : "Dark Mode";
      }}
      document.getElementById("btn-theme").addEventListener("click", () => {{
        const cur = document.documentElement.getAttribute("data-theme") || "dark";
        const next = cur === "dark" ? "light" : "dark";
        document.documentElement.setAttribute("data-theme", next);
        try {{ localStorage.setItem("aa-theme", next); }} catch {{}}
        syncThemeBtn();
      }});
      syncThemeBtn();

      function renderKPIs() {{
        const covStats = DATA.coverage_stats || {{}};
        const appReqs = DATA.approval_requests || [];
        const activeJobIds = new Set(JOBS.map(j => j.id));
        const pendingApp = countBy(appReqs, a => a.status === "PENDING" && activeJobIds.has(a.job_id));
        const isFlutterJob = (j) => /flutter|dart/i.test(j.role || "") || ["HIGH_MATCH","GOOD_MATCH","POSSIBLE_MATCH","NEEDS_MANUAL_REVIEW"].includes(j.match_category || "");
        const isFresherJob = (j) => ["FRESHER","JUNIOR","INTERNSHIP","ENTRY_LEVEL","0_1_YEARS","0_2_YEARS"].includes(j.experience_req || "");
        const todayIst = covStats.today_ist || "";
        const newJobsToday = todayIst ? countBy(JOBS, j => (j.date_key || "") === todayIst || (j.created_at || "").startsWith(todayIst)) : 0;
        const ahmedabadJobs = countBy(JOBS, j => /ahmedabad/i.test(j.city || "") || /ahmedabad/i.test(j.job_location || ""));
        const gandhinagarJobs = countBy(JOBS, j => /gandhinagar|gift city/i.test(j.city || "") || /gandhinagar|gift city/i.test(j.job_location || ""));
        const qualifiedJobs = countBy(JOBS, j => ["HIGH_MATCH","GOOD_MATCH"].includes(j.match_category || "") && !["REJECTED","QA_REJECTED","SKIPPED","BOUNCED"].includes(j.status || ""));
        const atsMap = covStats.ats_breakdown || {{}};
        const atsSummary = Object.entries(atsMap)
          .filter(([k, _v]) => k !== "none")
          .sort((a, b) => b[1] - a[1])
          .slice(0, 4)
          .map(([k, v]) => `${{k}}:${{v}}`)
          .join(", ") || "—";
        const discErrors = covStats.discovery_errors ?? 0;
        const kpis = [
          {{ label: "Total Companies", value: covStats.total_companies ?? (DATA.companies || []).length, cls: "kpi-accent" }},
          {{ label: "New Companies Today", value: covStats.new_companies_today ?? 0, cls: "kpi-accent" }},
          {{ label: "Verified Career Sources", value: covStats.verified_companies ?? 0, cls: "kpi-green" }},
          {{ label: "ATS Breakdown", value: atsSummary, cls: "small" }},
          {{ label: "New Jobs Today", value: newJobsToday, cls: "kpi-accent" }},
          {{ label: "Active Flutter Jobs", value: countBy(JOBS, j => isFlutterJob(j) && !["REJECTED","QA_REJECTED","SKIPPED","BOUNCED"].includes(j.status || "")), cls: "kpi-green" }},
          {{ label: "Fresher-Compatible", value: countBy(JOBS, isFresherJob), cls: "kpi-green" }},
          {{ label: "Ahmedabad Jobs", value: ahmedabadJobs, cls: "kpi-accent" }},
          {{ label: "Gandhinagar Jobs", value: gandhinagarJobs, cls: "kpi-accent" }},
          {{ label: "Remote India Jobs", value: countBy(JOBS, j => j.india_remote_eligible === "YES"), cls: "kpi-accent" }},
          {{ label: "Qualified Opportunities", value: qualifiedJobs, cls: "kpi-green" }},
          {{ label: "Pending Approvals", value: pendingApp, cls: pendingApp ? "kpi-amber" : "" }},
          {{ label: "Applications Confirmed", value: countBy(JOBS, j => ["APPLIED_EMAIL","APPLIED_FORM","APPLIED_LEGACY","SUBMITTED"].includes(j.status) && !j.is_bounced), cls: "kpi-green" }},
          {{ label: "Recruiter Responses", value: countBy(JOBS, j => j.status === "REPLIED"), cls: "kpi-green" }},
          {{ label: "Interview Opportunities", value: countBy(JOBS, j => j.status === "INTERVIEW"), cls: "kpi-green" }},
          {{ label: "Discovery Errors", value: discErrors, cls: discErrors ? "kpi-red" : "kpi-green" }},
          {{ label: "Last Updated IST", value: DATA.generated_at_ist || "—", cls: "small" }},
        ];
        document.getElementById("kpi-grid").innerHTML = kpis
          .map(k => `<div class="kpi-card"><div class="kpi-label">${{esc(k.label)}}</div><div class="kpi-value ${{k.cls}}">${{esc(k.value)}}</div></div>`)
          .join("");
        document.getElementById("header-meta").textContent = `${{JOBS.length}} total (${{countBy(JOBS, j => j.origin === "state_db")}} state.db + ${{DATA.legacy_merged || 0}} legacy) • ${{INVALID.length}} invalid`;

        // Status distribution stacked bar
        const groups = [
          {{ label: "Applied (Email/Form/Legacy)", statuses: ["APPLIED_EMAIL", "APPLIED_FORM", "APPLIED_LEGACY"], color: "#22c55e" }},
          {{ label: "Interview", statuses: ["INTERVIEW"], color: "#10b981" }},
          {{ label: "Manual / CAPTCHA", statuses: ["MANUAL_REVIEW", "NEEDS_CAPTCHA"], color: "#f59e0b" }},
          {{ label: "Discovered / QA Approved", statuses: ["DISCOVERED", "QA_APPROVED"], color: "#38bdf8" }},
          {{ label: "Error / Rejected", statuses: ["ERROR", "QA_REJECTED", "REJECTED"], color: "#ef4444" }},
          {{ label: "Skipped / Other", statuses: ["SKIPPED"], color: "#64748b" }},
        ];
        const total = Math.max(1, JOBS.length);
        let used = 0;
        const barParts = [];
        const legParts = [];
        groups.forEach(g => {{
          const c = countBy(JOBS, j => g.statuses.includes(j.status));
          if (!c) return;
          used += c;
          const pct = (c / total) * 100;
          barParts.push(`<div class="dist-seg" title="${{esc(g.label)}}: ${{c}} (${{pct.toFixed(1)}}%)" data-pick="${{esc(g.statuses[0])}}" style="width:${{pct}}%; background:${{g.color}};"></div>`);
          legParts.push(`<span><span class="dot" style="background:${{g.color}};"></span>${{esc(g.label)}}: <strong>${{c}}</strong> (${{pct.toFixed(0)}}%)</span>`);
        }});
        if (JOBS.length > used) {{
          const rest = JOBS.length - used;
          const pct = (rest / total) * 100;
          barParts.push(`<div class="dist-seg" title="Other: ${{rest}}" style="width:${{pct}}%; background:#475569;"></div>`);
        }}
        document.getElementById("dist-bar").innerHTML = barParts.join("");
        document.getElementById("dist-legend").innerHTML = legParts.join("");
        document.querySelectorAll(".dist-seg[data-pick]").forEach(el => {{
          el.addEventListener("click", () => {{
            state.status = el.dataset.pick || "";
            document.getElementById("f-status").value = state.status;
            state.page = 1;
            render();
          }});
        }});
      }}

      function populateDropdowns() {{
        const origins = [...new Set(JOBS.map(j => j.origin))].sort();
        const originSel = document.getElementById("f-origin");
        origins.forEach(o => {{
          const opt = document.createElement("option");
          opt.value = o;
          opt.textContent = `${{o}} (${{countBy(JOBS, j => j.origin === o)}})`;
          originSel.appendChild(opt);
        }});

        const platforms = [...new Set(JOBS.map(j => j.platform).filter(Boolean))].sort();
        const platSel = document.getElementById("f-platform");
        platforms.forEach(p => {{
          const opt = document.createElement("option");
          opt.value = p;
          opt.textContent = `${{p}} (${{countBy(JOBS, j => j.platform === p)}})`;
          platSel.appendChild(opt);
        }});

        const statuses = [...new Set(JOBS.map(j => j.status))].sort();
        const statusSel = document.getElementById("f-status");
        statuses.forEach(st => {{
          const opt = document.createElement("option");
          opt.value = st;
          opt.textContent = `${{st}} (${{countBy(JOBS, j => j.status === st)}})`;
          statusSel.appendChild(opt);
        }});

        const chips = ["", "APPLIED_EMAIL", "APPLIED_FORM", "APPLIED_LEGACY", "BOUNCED", "INTERVIEW", "MANUAL_REVIEW", "NEEDS_CAPTCHA", "DISCOVERED", "SKIPPED", "ERROR"];
        const chipBox = document.getElementById("status-chips");
        chipBox.innerHTML = chips
          .map(st => `<button type="button" class="chip" data-chip="${{esc(st)}}">${{esc(st || "ALL")}}</button>`)
          .join("");
        chipBox.addEventListener("click", (e) => {{
          const btn = e.target.closest(".chip");
          if (!btn) return;
          state.status = btn.dataset.chip || "";
          document.getElementById("f-status").value = state.status;
          state.page = 1;
          render();
        }});

        const cities = [...new Set(JOBS.map(j => j.city))].sort();
        const citySel = document.getElementById("f-city");
        cities.forEach(c => {{
          const opt = document.createElement("option");
          opt.value = c;
          opt.textContent = `${{c}} (${{countBy(JOBS, j => j.city === c)}})`;
          citySel.appendChild(opt);
        }});
      }}

      let map = null;
      let markersLayer = null;

      function syncMapModeUI() {{
        const leafEl = document.getElementById("india-map");
        const svgWrap = document.getElementById("svg-map-wrap");
        const btn = document.getElementById("btn-map-mode");
        if (state.useSvgMap || !map) {{
          leafEl.style.display = "none";
          svgWrap.classList.add("active");
          btn.textContent = typeof L !== "undefined" ? "Switch to Live Leaflet Map" : "Offline SVG Active";
        }} else {{
          leafEl.style.display = "block";
          svgWrap.classList.remove("active");
          btn.textContent = "Switch to Offline SVG Map";
          setTimeout(() => map.invalidateSize(), 60);
        }}
      }}

      function initMap() {{
        if (typeof L !== "undefined") {{
          try {{
            map = L.map("india-map", {{ scrollWheelZoom: true }}).setView([22.5937, 78.9629], 5);
            const tiles = L.tileLayer("https://{{s}}.basemaps.cartocdn.com/rastertiles/voyager/{{z}}/{{x}}/{{y}}{{r}}.png", {{
              attribution: "&copy; OpenStreetMap &copy; CARTO",
              maxZoom: 18,
            }});
            tiles.on("tileerror", () => {{
              if (!state.useSvgMap) {{
                state.useSvgMap = true;
                syncMapModeUI();
              }}
            }});
            tiles.addTo(map);
            markersLayer = L.layerGroup().addTo(map);
          }} catch {{
            state.useSvgMap = true;
          }}
        }}
        syncMapModeUI();
      }}

      function groupColorAndStats(items) {{
        const applied = countBy(items, x => x.status.startsWith("APPLIED_") || x.status === "INTERVIEW");
        const manual = countBy(items, x => x.status === "MANUAL_REVIEW" || x.status === "NEEDS_CAPTCHA");
        const bad = countBy(items, x => x.is_bounced || x.status === "BOUNCED" || x.status === "ERROR" || x.status === "QA_REJECTED" || x.status === "REJECTED");
        let color = "#38bdf8";
        if (applied > 0) color = "#22c55e";
        else if (manual > 0) color = "#f59e0b";
        else if (bad > 0) color = "#ef4444";
        return {{ applied, manual, bad, color }};
      }}

      function updateMap(filtered) {{
        const remoteCount = countBy(filtered, j => j.city === "Remote/Unknown");
        document.getElementById("remote-summary").textContent = `Remote/Unknown in filter: ${{remoteCount}}`;

        const groups = {{}};
        for (const j of filtered) {{
          const city = j.city || "Remote/Unknown";
          if (!groups[city]) groups[city] = [];
          groups[city].push(j);
        }}

        // Update Leaflet markers
        if (map && markersLayer) {{
          markersLayer.clearLayers();
          Object.entries(groups).forEach(([city, items]) => {{
            const coords = COORDS[city] || COORDS["Remote/Unknown"];
            if (!coords) return;
            const {{ applied, manual, bad, color }} = groupColorAndStats(items);
            const radius = Math.min(26, Math.max(7, 6 + Math.sqrt(items.length) * 2.1));
            const topCompanies = [...new Set(items.map(x => x.company || x.role).filter(Boolean))].slice(0, 6);
            const popup = `
              <div style="font-size:12px; color:#0f172a; min-width:170px;">
                <strong>${{esc(city)}}</strong> — ${{items.length}} job(s)<br/>
                Applied: ${{applied}} | Manual/CAPTCHA: ${{manual}} | Error/Bounced: ${{bad}}
                ${{topCompanies.length ? `<hr style="margin:6px 0;"/><div style="max-height:110px; overflow:auto;">${{topCompanies.map(c => "• " + esc(c)).join("<br/>")}}</div>` : ""}}
              </div>
            `;
            L.circleMarker(coords, {{
              radius, color, fillColor: color,
              fillOpacity: city === "Remote/Unknown" ? 0.3 : 0.65,
              weight: 2,
            }}).bindPopup(popup).addTo(markersLayer);
          }});
        }}

        // Update Offline SVG bubbles + smart labels + right-hand city ranking sidebar
        const svgNS = "http://www.w3.org/2000/svg";
        const g = document.getElementById("svg-bubbles");
        const labelsG = document.getElementById("svg-labels");
        g.innerHTML = "";
        labelsG.innerHTML = "";

        const labelOffsets = {{
          "Ahmedabad": [0, 32],
          "Mumbai": [-28, 4],
          "Pune": [28, 12],
          "Bengaluru": [-2, 24],
          "Hyderabad": [34, 4],
          "Chennai": [32, 6],
          "Delhi NCR": [28, -10],
          "Kolkata": [26, -6],
        }};

        const sortedCities = Object.entries(groups).sort((a, b) => b[1].length - a[1].length);
        const maxCount = Math.max(1, ...sortedCities.filter(([c]) => c !== "Remote/Unknown").map(([, items]) => items.length));

        const showCityTip = (city, items) => {{
          const {{ applied, manual, bad }} = groupColorAndStats(items);
          const topCompanies = [...new Set(items.map(x => x.company || x.role).filter(Boolean))].slice(0, 4);
          document.getElementById("svg-tooltip").innerHTML = `
            <div style="display:flex; justify-content:space-between; align-items:center;">
              <strong>${{esc(city)}}</strong>
              <span class="badge st-DISCOVERED">${{items.length}} job(s)</span>
            </div>
            <div class="muted" style="font-size:11.5px; margin-top:4px;">Applied: ${{applied}} • Manual/CAPTCHA: ${{manual}} • Error/Bounced: ${{bad}}</div>
            ${{topCompanies.length ? `<div style="margin-top:6px; font-size:11.5px;">${{topCompanies.map(c => "• " + esc(c)).join("<br/>")}}</div>` : ""}}
          `;
        }};

        sortedCities.forEach(([city, items]) => {{
          const pt = SVG_COORDS[city] || SVG_COORDS["Remote/Unknown"];
          if (!pt) return;
          const {{ color }} = groupColorAndStats(items);
          const r = city === "Remote/Unknown" ? 13 : Math.min(20, Math.max(6.5, 5 + Math.sqrt(items.length) * 1.9));
          const circle = document.createElementNS(svgNS, "circle");
          circle.setAttribute("cx", pt[0]);
          circle.setAttribute("cy", pt[1]);
          circle.setAttribute("r", r);
          circle.setAttribute("fill", color);
          circle.setAttribute("fill-opacity", city === "Remote/Unknown" ? "0.28" : "0.82");
          circle.setAttribute("stroke", state.city === city ? "#ffffff" : "rgba(255,255,255,0.85)");
          circle.setAttribute("stroke-width", state.city === city ? "2.5" : "1.2");
          if (city !== "Remote/Unknown") circle.setAttribute("filter", "url(#hub-glow)");
          circle.style.cursor = "pointer";

          circle.addEventListener("mouseenter", () => showCityTip(city, items));
          circle.addEventListener("click", () => {{
            state.city = state.city === city ? "" : city;
            document.getElementById("f-city").value = state.city;
            state.page = 1;
            showCityTip(city, items);
            render();
          }});
          g.appendChild(circle);

          const countTxt = document.createElementNS(svgNS, "text");
          countTxt.setAttribute("x", pt[0]);
          countTxt.setAttribute("y", pt[1] + 3);
          countTxt.setAttribute("text-anchor", "middle");
          countTxt.setAttribute("fill", "#ffffff");
          countTxt.setAttribute("font-size", "8.5");
          countTxt.setAttribute("font-weight", "700");
          countTxt.style.pointerEvents = "none";
          countTxt.textContent = items.length;
          g.appendChild(countTxt);

          const off = labelOffsets[city];
          if (off) {{
            const lbl = document.createElementNS(svgNS, "text");
            lbl.setAttribute("x", pt[0] + off[0]);
            lbl.setAttribute("y", pt[1] + off[1]);
            lbl.setAttribute("text-anchor", "middle");
            lbl.setAttribute("fill", "var(--text)");
            lbl.setAttribute("font-size", "8.2");
            lbl.setAttribute("font-weight", "600");
            lbl.setAttribute("opacity", "0.88");
            lbl.style.pointerEvents = "none";
            lbl.textContent = city;
            labelsG.appendChild(lbl);
          }}
        }});

        // Right-hand city ranking sidebar
        const rankingEl = document.getElementById("city-ranking");
        rankingEl.innerHTML =
          `<div style="font-size:11.5px; font-weight:700; text-transform:uppercase; letter-spacing:0.05em; color:var(--muted); margin-bottom:6px;">City Ranking (${{sortedCities.length}})</div>` +
          sortedCities.map(([city, items]) => {{
            const {{ applied, color }} = groupColorAndStats(items);
            const pct = city === "Remote/Unknown" ? 100 : Math.max(6, Math.round((items.length / maxCount) * 100));
            return `
              <div class="rank-row ${{state.city === city ? "active" : ""}}" data-rank-city="${{esc(city)}}">
                <div class="rank-top">
                  <span>${{esc(city)}}</span>
                  <span class="muted">${{applied ? applied + " applied • " : ""}}<strong>${{items.length}}</strong></span>
                </div>
                <div class="rank-bar-bg"><div class="rank-bar-fill" style="width:${{pct}}%; background:${{color}};"></div></div>
              </div>
            `;
          }}).join("");

        rankingEl.querySelectorAll(".rank-row").forEach(row => {{
          row.addEventListener("click", () => {{
            const c = row.dataset.rankCity || "";
            state.city = state.city === c ? "" : c;
            document.getElementById("f-city").value = state.city;
            state.page = 1;
            render();
          }});
        }});

        if (state.city && groups[state.city]) showCityTip(state.city, groups[state.city]);
        else if (sortedCities.length) {{
          document.getElementById("svg-tooltip").innerHTML = `
            <strong>India Analytics Map</strong>
            <div class="muted" style="font-size:11.5px; margin-top:4px;">Hover a hub or click any city row below to filter the tracker.</div>
          `;
        }}
      }}

      function getFiltered() {{
        const q = state.search.trim().toLowerCase();
        const out = JOBS.filter(j => {{
          if (state.origin && j.origin !== state.origin) return false;
          if (state.platform && j.platform !== state.platform) return false;
          if (state.status && j.status !== state.status) return false;
          if (state.tier && String(j.priority_tier) !== state.tier) return false;
          if (state.city && j.city !== state.city) return false;
          if (state.dateFrom && j.date_key && j.date_key < state.dateFrom) return false;
          if (state.dateTo && j.date_key && j.date_key > state.dateTo) return false;
          if (state.hideBad && (j.is_bounced || j.status === "BOUNCED" || j.status === "SKIPPED")) return false;
          if (q) {{
            const hay = `${{j.company}} ${{j.role}} ${{j.hr_email}} ${{j.url}} ${{j.city}} ${{j.platform}} ${{j.follow_up_due}} ${{j.reason}} ${{j.origin}}`.toLowerCase();
            if (!hay.includes(q)) return false;
          }}
          return true;
        }});

        const dir = state.sortDir === "asc" ? 1 : -1;
        out.sort((a, b) => {{
          if (state.sortKey === "priority_tier") {{
            const td = (a.priority_tier - b.priority_tier) * dir;
            if (td !== 0) return td;
            const ad = a.date_key || "";
            const bd = b.date_key || "";
            if (ad !== bd) return ad < bd ? 1 : -1; // secondary date_ist DESC
            return b.id - a.id;
          }}
          const av = String(a[state.sortKey] ?? "").toLowerCase();
          const bv = String(b[state.sortKey] ?? "").toLowerCase();
          if (av < bv) return -1 * dir;
          if (av > bv) return 1 * dir;
          return a.priority_tier - b.priority_tier;
        }});
        return out;
      }}

      function openProofModal(src, title) {{
        document.getElementById("proof-modal-title").textContent = title || "Proof Screenshot";
        document.getElementById("proof-modal-img").src = src;
        document.getElementById("proof-modal-link").href = src;
        document.getElementById("proof-modal").classList.add("open");
      }}
      function closeProofModal() {{
        document.getElementById("proof-modal").classList.remove("open");
        document.getElementById("proof-modal-img").src = "";
      }}
      document.getElementById("proof-modal-close").addEventListener("click", closeProofModal);
      document.getElementById("proof-modal").addEventListener("click", (e) => {{
        if (e.target.id === "proof-modal") closeProofModal();
      }});
      document.addEventListener("keydown", (e) => {{ if (e.key === "Escape") closeProofModal(); }});

      function renderTable(filtered) {{
        const total = filtered.length;
        const totalPages = Math.max(1, Math.ceil(total / state.pageSize));
        if (state.page > totalPages) state.page = totalPages;
        const start = (state.page - 1) * state.pageSize;
        const slice = filtered.slice(start, start + state.pageSize);

        document.getElementById("table-count").textContent = `Showing ${{slice.length}} of ${{total}} filtered jobs (total ${{JOBS.length}})`;
        document.getElementById("page-info").textContent = `Page ${{state.page}} / ${{totalPages}}`;
        document.getElementById("btn-prev").disabled = state.page <= 1;
        document.getElementById("btn-next").disabled = state.page >= totalPages;

        const tbody = document.getElementById("jobs-tbody");
        if (!slice.length) {{
          tbody.innerHTML = '<tr><td colspan="13" style="text-align:center; padding:22px; color:var(--muted);">No matching jobs found.</td></tr>';
          return;
        }}
        const todayIso = new Date().toISOString().slice(0, 10);
        tbody.innerHTML = slice.map(j => {{
          const contact = [];
          if (j.hr_email) {{
            let flag = "";
            if (j.email_flag === "PLACEHOLDER") flag = ' <span class="tag tag-placeholder">PLACEHOLDER</span>';
            else if (j.email_flag === "GENERIC") flag = ' <span class="tag tag-generic">GENERIC</span>';
            contact.push(`<a href="mailto:${{esc(j.hr_email)}}">${{esc(j.hr_email)}}</a>${{flag}}`);
          }}
          if (j.url) {{
            const shortUrl = j.url.length > 40 ? j.url.slice(0, 40) + "…" : j.url;
            contact.push(`<a href="${{esc(j.url)}}" target="_blank" rel="noopener noreferrer">${{esc(shortUrl)}}</a>`);
          }}
          const proofHtml = j.proof
            ? `<button type="button" class="btn btn-sm" data-proof="${{esc(j.proof)}}" data-title="${{esc((j.company || 'Job #' + j.id) + ' — Proof')}}">View</button>`
            : "—";
          const isApplied = j.status === "APPLIED_EMAIL" || j.status === "APPLIED_FORM" || j.status === "APPLIED_LEGACY";
          const actionBtns = (j.origin === "state_db")
            ? [
                !isApplied ? `<button type="button" class="btn btn-sm btn-apply" data-mark-applied="${{j.id}}" title="Mark manually applied in state.db">Applied</button>` : "",
                j.status !== "SKIPPED" ? `<button type="button" class="btn btn-sm btn-skip" data-skip-id="${{j.id}}" title="Mark SKIPPED (no Flutter opening) in DB & dashboard">No Flutter</button>` : "",
              ].filter(Boolean).join("")
            : "";
          const actionHtml = actionBtns ? `<div class="cell-actions">${{actionBtns}}</div>` : "—";
          const fu = j.follow_up_due || "";
          const fuDue = fu && /^\\d{{4}}-\\d{{2}}-\\d{{2}}$/.test(fu) && fu <= todayIso;
          const fuHtml = fu
            ? `<span style="${{fuDue ? 'color:var(--red); font-weight:600;' : ''}}">${{esc(fu)}}</span>`
            : "—";
          return `
            <tr>
              <td data-label="Tier" style="white-space:nowrap;"><strong>T${{j.priority_tier}}</strong></td>
              <td data-label="Date" style="white-space:nowrap;">${{esc(j.date_ist)}}</td>
              <td data-label="Follow-up" style="white-space:nowrap;">${{fuHtml}}</td>
              <td data-label="Company">
                <strong>${{esc(j.company || "—")}}</strong>
                <div>
                  ${{j.origin.startsWith("legacy:") ? '<span class="tag tag-legacy">LEGACY</span>' : ""}}
                  <span class="tag tag-origin">${{esc(j.origin)}}</span>
                </div>
              </td>
              <td data-label="Role">${{esc(j.role || "—")}}</td>
              <td data-label="City" style="white-space:nowrap;">${{esc(j.city)}}</td>
              <td data-label="Platform" style="white-space:nowrap;">${{esc(j.platform || "—")}}</td>
              <td data-label="Status">
                <span>
                  <span class="badge st-${{esc(j.status)}}">${{esc(j.status)}}</span>
                  ${{j.is_bounced ? '<div><span class="tag tag-bounced">BOUNCED</span></div>' : ""}}
                </span>
              </td>
              <td data-label="Method">${{esc(j.method)}}</td>
              <td data-label="Contact"><div class="cell-contact">${{contact.join("<br/>") || "—"}}</div></td>
              <td data-label="Notes" class="muted">${{esc(j.reason || "—")}}</td>
              <td data-label="Proof">${{proofHtml}}</td>
              <td data-label="Action">${{actionHtml}}</td>
            </tr>
          `;
        }}).join("");

        tbody.querySelectorAll("button[data-proof]").forEach(btn => {{
          btn.addEventListener("click", () => openProofModal(btn.dataset.proof, btn.dataset.title));
        }});

        tbody.querySelectorAll("button[data-mark-applied]").forEach(btn => {{
          btn.addEventListener("click", async () => {{
            const jobId = Number(btn.dataset.markApplied);
            if (!window.location.protocol.startsWith("http")) {{
              alert("To save changes to state.db and auto-update dashboard.html, run:\\npython serve_dashboard.py\\nand open http://127.0.0.1:8765/");
              return;
            }}
            btn.disabled = true;
            btn.textContent = "Saving…";
            try {{
              const resp = await fetch("/api/update_job", {{
                method: "POST",
                headers: {{ "Content-Type": "application/json" }},
                body: JSON.stringify({{ id: jobId, status: "APPLIED_FORM", note: "Marked applied manually via dashboard" }}),
              }});
              const data = await resp.json();
              if (!resp.ok || !data.ok) throw new Error(data.error || "Request failed");
              const rec = JOBS.find(x => Number(x.id) === jobId && x.origin === "state_db");
              if (rec) {{
                rec.status = "APPLIED_FORM";
                rec.reason = data.note;
              }}
              if (window.__p46Sync) window.__p46Sync.updateJobStatus(jobId, "APPLIED_FORM");
              renderKPIs();
              if (typeof renderStatusDist === "function") renderStatusDist();
              render();
              if (window.__showToast) window.__showToast(`Marked #${{jobId}} as APPLIED_FORM`);
            }} catch (err) {{
              btn.disabled = false;
              btn.textContent = "Applied";
              alert("Failed to update state.db: " + err.message);
            }}
          }});
        }});

        tbody.querySelectorAll("button[data-skip-id]").forEach(btn => {{
          btn.addEventListener("click", async () => {{
            const jobId = Number(btn.dataset.skipId);
            if (!window.location.protocol.startsWith("http")) {{
              alert("To save changes to state.db and auto-update dashboard.html, run:\\npython auto_apply/serve_dashboard.py\\nand open http://127.0.0.1:8765/");
              return;
            }}
            btn.disabled = true;
            btn.textContent = "Saving…";
            try {{
              const resp = await fetch("/api/skip", {{
                method: "POST",
                headers: {{ "Content-Type": "application/json" }},
                body: JSON.stringify({{ id: jobId, reason: "No Flutter opening (removed via dashboard)" }}),
              }});
              const data = await resp.json();
              if (!resp.ok || !data.ok) throw new Error(data.error || "Request failed");
              const rec = JOBS.find(x => Number(x.id) === jobId && x.origin === "state_db");
              if (rec) {{
                rec.status = "SKIPPED";
                rec.reason = data.reason;
              }}
              if (window.__p46Sync) window.__p46Sync.updateJobStatus(jobId, "SKIPPED");
              renderKPIs();
              if (typeof renderStatusDist === "function") renderStatusDist();
              render();
              if (window.__showToast) window.__showToast(`Skipped #${{jobId}}`);
            }} catch (err) {{
              btn.disabled = false;
              btn.textContent = "No Flutter";
              alert("Failed to update state.db: " + err.message);
            }}
          }});
        }});
      }}

      window.__showToast = (message, isError = false) => {{
        const el = document.getElementById("ui-toast");
        if (!el) return;
        el.textContent = message;
        el.classList.toggle("err", Boolean(isError));
        el.classList.add("show");
        clearTimeout(window.__toastTimer);
        window.__toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
      }};
      window.__mainDashSync = {{
        updateJobStatus(jobId, newStatus, note) {{
          const rec = JOBS.find(x => Number(x.id) === Number(jobId) && x.origin === "state_db");
          if (rec) {{
            rec.status = newStatus;
            if (note) rec.reason = note;
          }}
          renderKPIs();
          if (typeof renderStatusDist === "function") renderStatusDist();
          render();
        }},
        addJob(jobObj) {{
          JOBS.unshift(jobObj);
          renderKPIs();
          if (typeof renderStatusDist === "function") renderStatusDist();
          render();
        }},
      }};

      const addBtn = document.getElementById("btn-add-job");
      if (addBtn) {{
        addBtn.addEventListener("click", async () => {{
          const msg = document.getElementById("add-job-msg");
          if (!window.location.protocol.startsWith("http")) {{
            alert("To add/save companies to state.db, run:\\npython serve_dashboard.py\\nand open http://127.0.0.1:8765/");
            return;
          }}
          const company = (document.getElementById("add-company").value || "").trim();
          const url = (document.getElementById("add-url").value || "").trim();
          const hr_email = (document.getElementById("add-email").value || "").trim();
          const priority_tier = Number(document.getElementById("add-tier").value || 1);
          const status = document.getElementById("add-status").value || "APPLIED_FORM";
          const note = (document.getElementById("add-note").value || "").trim();
          if (!company) {{
            msg.textContent = "Company name required!";
            msg.style.color = "#ef4444";
            return;
          }}
          addBtn.disabled = true;
          msg.textContent = "Saving…";
          msg.style.color = "";
          try {{
            const resp = await fetch("/api/add_job", {{
              method: "POST",
              headers: {{ "Content-Type": "application/json" }},
              body: JSON.stringify({{ company, url, hr_email, priority_tier, status, note }}),
            }});
            const data = await resp.json();
            if (!resp.ok || !data.ok) throw new Error(data.error || "Request failed");
            addBtn.disabled = false;
            const today = new Date().toISOString().slice(0, 10);
            const newRec = {{
              id: data.id,
              origin: "state_db",
              company: data.company || company,
              role: data.role || "Flutter Developer",
              url: data.url || url,
              hr_email: data.hr_email || hr_email,
              priority_tier: data.priority_tier || priority_tier,
              status: data.status || status,
              reason: data.note || note,
              source: "manual_dashboard",
              city: "",
              run_date: today,
            }};
            window.__mainDashSync.addJob(newRec);
            if (window.__p46Sync) window.__p46Sync.addJob(newRec);
            ["add-company", "add-url", "add-email", "add-note"].forEach(id => {{
              const el = document.getElementById(id);
              if (el) el.value = "";
            }});
            msg.textContent = `Saved #${{data.id}} (${{data.status}})!`;
            msg.style.color = "#22c55e";
            window.__showToast(`Saved #${{data.id}} (${{data.status}})`);
          }} catch (err) {{
            addBtn.disabled = false;
            msg.textContent = "Error: " + err.message;
            msg.style.color = "#ef4444";
            window.__showToast("Error: " + err.message, true);
          }}
        }});
      }}

      function renderStaticTables() {{
        const pRows = TRACKER_SHEETS.platforms || [];
        document.getElementById("platforms-summary").textContent = `Platforms Overview (${{Math.max(0, pRows.length - 1)}} platforms from Excel)`;
        if (pRows.length > 0) {{
          document.getElementById("platforms-thead").innerHTML = "<tr>" + pRows[0].map(h => `<th>${{esc(h)}}</th>`).join("") + "</tr>";
          document.getElementById("platforms-tbody").innerHTML = pRows.slice(1).map(r => "<tr>" + r.map(c => `<td>${{esc(c || "—")}}</td>`).join("") + "</tr>").join("");
        }} else {{
          document.getElementById("platforms-thead").innerHTML = "";
          document.getElementById("platforms-tbody").innerHTML = '<tr><td class="muted">No Platforms sheet found.</td></tr>';
        }}

        const rLines = TRACKER_SHEETS.daily_routine || [];
        document.getElementById("routine-summary").textContent = `Daily & Weekly Routine (${{rLines.length}} items from Excel)`;
        document.getElementById("routine-list").innerHTML = rLines.map(line => {{
          const isHead = /^(Daily|Weekly)\b/i.test(line);
          return isHead
            ? `<li style="list-style:none; margin-left:-16px; margin-top:8px; font-weight:700; color:var(--accent);">${{esc(line)}}</li>`
            : `<li>${{esc(line)}}</li>`;
        }}).join("") || '<li class="muted">No Daily routine sheet found.</li>';

        const sRows = TRACKER_SHEETS.search_log || [];
        const sName = TRACKER_SHEETS.search_log_name || "Search log";
        document.getElementById("searchlog-summary").textContent = `${{sName}} (${{sRows.length}} rows from Excel)`;
        if (sRows.length > 0) {{
          const maxCols = Math.max(...sRows.map(r => r.length));
          document.getElementById("searchlog-thead").innerHTML = "";
          document.getElementById("searchlog-tbody").innerHTML = sRows.map(r => {{
            const nonEmpty = r.filter(Boolean).length;
            if (nonEmpty === 1 && r[0]) {{
              return `<tr><td colspan="${{maxCols}}" style="font-weight:700; background:var(--surface-alt); color:var(--accent);">${{esc(r[0])}}</td></tr>`;
            }}
            const cells = Array.from({{ length: maxCols }}, (_, i) => `<td>${{esc(r[i] || "")}}</td>`).join("");
            return `<tr>${{cells}}</tr>`;
          }}).join("");
        }} else {{
          document.getElementById("searchlog-thead").innerHTML = "";
          document.getElementById("searchlog-tbody").innerHTML = '<tr><td class="muted">No Search log sheet found.</td></tr>';
        }}

        document.getElementById("runs-summary").textContent = `Recent Pipeline Runs (${{RUNS.length}})`;
        document.getElementById("runs-tbody").innerHTML = RUNS.map(r => `
          <tr>
            <td>${{esc(r.id)}}</td><td>${{esc(r.run_date)}}</td><td>${{esc(r.found)}}</td>
            <td>${{esc(r.qa_approved)}}</td><td>${{esc(r.qa_rejected)}}</td>
            <td>${{esc(r.applied_email)}}</td><td>${{esc(r.applied_form)}}</td>
            <td>${{esc(r.manual_review ?? 0)}}</td><td>${{esc(r.needs_captcha)}}</td><td>${{esc(r.errors)}}</td>
          </tr>
        `).join("") || '<tr><td colspan="10" class="muted">No runs recorded.</td></tr>';

        document.getElementById("invalid-summary").textContent = `Bounced / Invalid Emails (${{INVALID.length}})`;
        document.getElementById("invalid-tbody").innerHTML = INVALID.map(i => `
          <tr><td>${{esc(i.email)}}</td><td>${{esc(i.company_domain)}}</td><td>${{esc(i.reason)}}</td><td>${{esc(i.detected_at_ist)}}</td></tr>
        `).join("") || '<tr><td colspan="4" class="muted">No invalid/bounced emails recorded.</td></tr>';
      }}

      function syncChips() {{
        document.querySelectorAll(".chip").forEach(btn => {{
          btn.classList.toggle("active", (btn.dataset.chip || "") === state.status);
        }});
      }}

      function render() {{
        syncChips();
        const filtered = getFiltered();
        updateMap(filtered);
        renderTable(filtered);
      }}

      function exportCsv() {{
        const filtered = getFiltered();
        const headers = ["id", "origin", "priority_tier", "date_ist", "follow_up_due", "company", "role", "city", "platform", "status", "method", "hr_email", "email_flag", "url", "reason", "is_bounced", "proof"];
        const csvCell = (v) => `"${{String(v ?? "").replace(/"/g, '""')}}"`;
        const rows = [headers.join(",")].concat(filtered.map(j => headers.map(h => csvCell(j[h])).join(",")));
        const blob = new Blob([rows.join("\\n")], {{ type: "text/csv;charset=utf-8;" }});
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = `auto_apply_filtered_${{new Date().toISOString().slice(0, 10)}}.csv`;
        a.click();
        URL.revokeObjectURL(a.href);
      }}

      // Wire controls
      document.getElementById("f-search").addEventListener("input", (e) => {{ state.search = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-origin").addEventListener("change", (e) => {{ state.origin = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-platform").addEventListener("change", (e) => {{ state.platform = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-status").addEventListener("change", (e) => {{ state.status = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-tier").addEventListener("change", (e) => {{ state.tier = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-city").addEventListener("change", (e) => {{ state.city = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-from").addEventListener("change", (e) => {{ state.dateFrom = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-to").addEventListener("change", (e) => {{ state.dateTo = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-hide-bad").addEventListener("change", (e) => {{ state.hideBad = e.target.checked; state.page = 1; render(); }});
      document.getElementById("f-pagesize").addEventListener("change", (e) => {{ state.pageSize = Number(e.target.value) || 50; state.page = 1; render(); }});
      document.getElementById("btn-prev").addEventListener("click", () => {{ if (state.page > 1) {{ state.page -= 1; renderTable(getFiltered()); }} }});
      document.getElementById("btn-next").addEventListener("click", () => {{ state.page += 1; renderTable(getFiltered()); }});
      document.getElementById("btn-export").addEventListener("click", exportCsv);
      document.getElementById("btn-map-mode").addEventListener("click", () => {{
        if (typeof L === "undefined") return;
        state.useSvgMap = !state.useSvgMap;
        syncMapModeUI();
      }});
      document.getElementById("btn-reset").addEventListener("click", () => {{
        state.search = ""; state.origin = ""; state.platform = ""; state.status = ""; state.tier = ""; state.city = "";
        state.dateFrom = ""; state.dateTo = ""; state.hideBad = true; state.page = 1;
        state.sortKey = "priority_tier"; state.sortDir = "asc";
        document.getElementById("f-search").value = "";
        document.getElementById("f-origin").value = "";
        document.getElementById("f-platform").value = "";
        document.getElementById("f-status").value = "";
        document.getElementById("f-tier").value = "";
        document.getElementById("f-city").value = "";
        document.getElementById("f-from").value = "";
        document.getElementById("f-to").value = "";
        document.getElementById("f-hide-bad").checked = true;
        render();
      }});

      document.querySelectorAll("thead th[data-sort]").forEach(th => {{
        th.addEventListener("click", () => {{
          const key = th.dataset.sort;
          if (state.sortKey === key) state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
          else {{ state.sortKey = key; state.sortDir = key === "date_ist" ? "desc" : "asc"; }}
          renderTable(getFiltered());
        }});
      }});

      renderKPIs();
      populateDropdowns();
      initMap();
      renderStaticTables();
      render();
    }})();
  </script>

  <section id="p46-section" style="max-width:1440px;margin:24px auto 48px;padding:0 20px;">
    <div style="background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:20px;">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:14px;">
        <h2 style="margin:0;font-size:18px;">Urgent Sprint Queue, Discovery Verification &amp; Approval Hub</h2>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button type="button" id="p46-tab-urgent" class="btn btn-primary">Urgent Sprint Queue</button>
          <button type="button" id="p46-tab-jobs" class="btn">Discovery Jobs</button>
          <button type="button" id="p46-tab-companies" class="btn">Company Registry</button>
          <button type="button" id="p46-tab-approvals" class="btn">Pending Approvals</button>
          <button type="button" id="p46-tab-gmail" class="btn">Gmail Events</button>
          <button type="button" id="p46-tab-health" class="btn">Discovery Health</button>
        </div>
      </div>
      <div id="p46-cov-kpis" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:16px;"></div>

      <div id="p46-urgent-panel">
        <div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px;align-items:center;">
          <select id="f-urg-scope">
            <option value="all">All Active Sprint Opportunities (0-2 yrs)</option>
            <option value="direct">Direct Employer / Verified HR / Queued Only</option>
            <option value="ahm">Ahmedabad &amp; Gandhinagar Priority</option>
            <option value="guj">All Gujarat</option>
            <option value="remote">India-Remote Eligible</option>
          </select>
          <span class="muted" id="urg-summary" style="font-size:12px;">Sorted highest application value first (direct link + verified + 0-2 yrs + Ahmedabad/Remote + score)</span>
        </div>
        <div style="overflow-x:auto;">
          <table class="jobs-table" style="width:100%;">
            <thead>
              <tr>
                <th>Company</th>
                <th>Job Title</th>
                <th>Location</th>
                <th>Exp Req</th>
                <th>Source</th>
                <th>Original URL</th>
                <th>Direct App / Manual Link</th>
                <th>Match</th>
                <th>Vacancy Verification</th>
                <th>Resume Status</th>
                <th>Cover Letter</th>
                <th>Approval Status</th>
              </tr>
            </thead>
            <tbody id="p46-urgent-tbody"></tbody>
          </table>
        </div>
      </div>

      <div id="p46-jobs-panel" style="display:none;">
        <div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px;">
          <input type="text" id="f-p46-search" placeholder="Search company / title / location..." style="min-width:220px;" />
          <select id="f-p46-size">
            <option value="">All Sizes</option>
            <option value="MNC_ENTERPRISE">MNC / Enterprise</option>
            <option value="LARGE">Large</option>
            <option value="MEDIUM">Medium</option>
            <option value="SMALL">Small</option>
            <option value="STARTUP">Startup</option>
            <option value="UNKNOWN">Unknown</option>
          </select>
          <select id="f-p46-ats">
            <option value="">All ATS</option>
            <option value="greenhouse">Greenhouse</option>
            <option value="lever">Lever</option>
            <option value="ashby">Ashby</option>
            <option value="smartrecruiters">SmartRecruiters</option>
            <option value="keka">Keka</option>
            <option value="workday">Workday</option>
            <option value="oracle">Oracle</option>
          </select>
          <select id="f-p46-remote">
            <option value="">India Remote: All</option>
            <option value="YES">Eligible (YES)</option>
            <option value="NO">Not Eligible (NO)</option>
            <option value="UNKNOWN">Unknown</option>
          </select>
          <select id="f-p46-exp">
            <option value="">All Experience</option>
            <option value="FRESHER">Fresher</option>
            <option value="ENTRY_LEVEL">Entry Level</option>
            <option value="JUNIOR">Junior</option>
            <option value="INTERNSHIP">Internship</option>
            <option value="0_1_YEARS">0-1 yrs</option>
            <option value="0_2_YEARS">0-2 yrs</option>
            <option value="1_2_YEARS">1-2 yrs</option>
            <option value="2_PLUS_YEARS">2+ yrs</option>
            <option value="SENIOR">Senior</option>
            <option value="UNKNOWN">Unknown</option>
          </select>
          <select id="f-p46-match">
            <option value="">All Match Categories</option>
            <option value="HIGH_MATCH">HIGH_MATCH</option>
            <option value="GOOD_MATCH">GOOD_MATCH</option>
            <option value="POSSIBLE_MATCH">POSSIBLE_MATCH</option>
            <option value="NEEDS_MANUAL_REVIEW">NEEDS_MANUAL_REVIEW</option>
            <option value="NOT_RELEVANT">NOT_RELEVANT</option>
          </select>
          <select id="f-p46-vstatus">
            <option value="">All Verification</option>
            <option value="VERIFIED_ACTIVE">VERIFIED_ACTIVE</option>
            <option value="VERIFIED_CLOSED">VERIFIED_CLOSED</option>
            <option value="NEEDS_REVIEW">NEEDS_REVIEW</option>
            <option value="UNVERIFIED">UNVERIFIED</option>
            <option value="INVALID_LISTING">INVALID_LISTING</option>
            <option value="DUPLICATE">DUPLICATE</option>
          </select>
        </div>
        <div style="overflow-x:auto;">
          <table class="jobs-table" style="width:100%;">
            <thead>
              <tr>
                <th>Company</th>
                <th>Role</th>
                <th>Location / Remote</th>
                <th>ATS</th>
                <th>Exp</th>
                <th>Verification</th>
                <th>Match</th>
                <th>Details</th>
              </tr>
            </thead>
            <tbody id="p46-jobs-tbody"></tbody>
          </table>
        </div>
      </div>

      <div id="p46-companies-panel" style="display:none;">
        <div style="overflow-x:auto;">
          <table class="jobs-table" style="width:100%;">
            <thead>
              <tr>
                <th>Company</th>
                <th>Website</th>
                <th>Career Page</th>
                <th>Location</th>
                <th>ATS / Slug</th>
                <th>Confidence / Size</th>
                <th>Verification</th>
                <th>Source / Active</th>
                <th>Last Checked</th>
              </tr>
            </thead>
            <tbody id="p46-companies-tbody"></tbody>
          </table>
        </div>
      </div>

      <div id="p46-approvals-panel" style="display:none;">
        <div class="muted" style="font-size:12px;margin-bottom:8px;">Approve / Reject / Cancel actions work when served via <code>python serve_dashboard.py</code>. Approvals are version-hashed and QA cannot be bypassed.</div>
        <div id="p46-approval-msg" class="muted" style="font-size:12px;margin-bottom:8px;"></div>
        <div style="overflow-x:auto;">
          <table class="jobs-table" style="width:100%;">
            <thead>
              <tr>
                <th>Req #</th>
                <th>Company / Role / Loc</th>
                <th>Channel &amp; Target</th>
                <th>Preview, Cover Letter &amp; Answers</th>
                <th>Match &amp; Verification</th>
                <th>Status</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody id="p46-approvals-tbody"></tbody>
          </table>
        </div>
        <div style="margin-top:14px;">
          <h4 style="margin:6px 0;">Follow-up Drafts (Read-Only — Never Auto-Sent)</h4>
          <div style="overflow-x:auto;">
            <table class="jobs-table" style="width:100%;">
              <thead>
                <tr><th>ID</th><th>Job / Company</th><th>Channel &amp; Target</th><th>Due At (IST)</th><th>State</th><th>Provenance Event</th></tr>
              </thead>
              <tbody id="p46-followups-tbody"></tbody>
            </table>
          </div>
        </div>
        <div style="margin-top:14px;">
          <h4 style="margin:6px 0;">Stale / Interrupted EXECUTING Approvals (Read-Only — Manual Reconciliation Required)</h4>
          <div style="overflow-x:auto;">
            <table class="jobs-table" style="width:100%;">
              <thead>
                <tr><th>Req #</th><th>Job #</th><th>Company / Role</th><th>Channel &amp; Target</th><th>Claimed At</th><th>Age (min)</th></tr>
              </thead>
              <tbody id="p46-stale-exec-tbody"></tbody>
            </table>
          </div>
        </div>
      </div>

      <div id="p46-gmail-panel" style="display:none;">
        <div style="overflow-x:auto;">
          <table class="jobs-table" style="width:100%;">
            <thead>
              <tr>
                <th>Event</th>
                <th>Sender</th>
                <th>Subject</th>
                <th>Matched By / Job</th>
                <th>Received</th>
                <th>Synced</th>
              </tr>
            </thead>
            <tbody id="p46-gmail-tbody"></tbody>
          </table>
        </div>
      </div>

      <div id="p46-health-panel" style="display:none;">
        <div id="p46-health-missing" class="muted" style="font-size:12px;margin-bottom:10px;"></div>
        <div style="overflow-x:auto;">
          <table class="jobs-table" style="width:100%;">
            <thead>
              <tr>
                <th>Provider</th>
                <th>Runs</th>
                <th>Scanned</th>
                <th>Listings / Details</th>
                <th>Active / Flutter / Fresher / IN-Remote</th>
                <th>Duplicates / Filtered</th>
                <th>Errors</th>
                <th>Avg Duration</th>
                <th>Last Scan</th>
              </tr>
            </thead>
            <tbody id="p46-health-tbody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </section>

  <div id="p46-detail-modal" style="display:none;position:fixed;inset:0;background:rgba(2,6,23,0.72);z-index:9999;align-items:center;justify-content:center;padding:20px;">
    <div style="background:var(--surface);border:1px solid var(--border);border-radius:14px;max-width:780px;width:100%;max-height:85vh;overflow:auto;padding:22px;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
        <h3 id="p46-modal-title" style="margin:0;">Vacancy Details</h3>
        <button type="button" id="p46-modal-close" class="btn">Close</button>
      </div>
      <div id="p46-modal-body" style="font-size:13px;line-height:1.55;"></div>
    </div>
  </div>

  <script>
    (() => {{
      const P46_DATA = {safe_json};
      const esc46 = (v) => String(v ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
      const cov = P46_DATA.coverage_stats || {{}};
      const companies = P46_DATA.companies || [];
      const jobs = P46_DATA.jobs || [];

      const kpiWrap = document.getElementById("p46-cov-kpis");
      if (kpiWrap) {{
        const cards = [
          ["Registered Companies", cov.total_companies ?? companies.length],
          ["Verified Companies", cov.verified_companies ?? 0],
          ["Companies Review", cov.review_companies ?? 0],
          ["Scanned OK", cov.scanned_companies ?? 0],
          ["Failed Probes", cov.failed_companies ?? 0],
          ["Last Scan", (cov.last_successful_scan || "—").slice(0,16)],
        ];
        kpiWrap.innerHTML = cards.map(([l, v]) => `<div style="background:var(--surface-alt);border:1px solid var(--border);border-radius:10px;padding:10px 12px;"><div class="muted" style="font-size:11px;">${{esc46(l)}}</div><div style="font-size:18px;font-weight:700;margin-top:2px;">${{esc46(v)}}</div></div>`).join("");
      }}

      const btnUrgent = document.getElementById("p46-tab-urgent");
      const btnJobs = document.getElementById("p46-tab-jobs");
      const btnComps = document.getElementById("p46-tab-companies");
      const btnApprovals = document.getElementById("p46-tab-approvals");
      const btnGmail = document.getElementById("p46-tab-gmail");
      const btnHealth = document.getElementById("p46-tab-health");
      const pnlUrgent = document.getElementById("p46-urgent-panel");
      const pnlJobs = document.getElementById("p46-jobs-panel");
      const pnlComps = document.getElementById("p46-companies-panel");
      const pnlApprovals = document.getElementById("p46-approvals-panel");
      const pnlGmail = document.getElementById("p46-gmail-panel");
      const pnlHealth = document.getElementById("p46-health-panel");
      const tabPairs = [
        [btnUrgent, pnlUrgent],
        [btnJobs, pnlJobs],
        [btnComps, pnlComps],
        [btnApprovals, pnlApprovals],
        [btnGmail, pnlGmail],
        [btnHealth, pnlHealth],
      ];
      tabPairs.forEach(([b, p]) => b && b.addEventListener("click", () => {{
        tabPairs.forEach(([ob, op]) => {{
          if (!ob || !op) return;
          op.style.display = ob === b ? "block" : "none";
          ob.classList.toggle("btn-primary", ob === b);
        }});
      }}));

      const approvals = P46_DATA.approval_requests || [];
      const latestAppByJob = new Map();
      approvals.forEach(a => {{
        const k = String(a.job_id);
        if (!latestAppByJob.has(k)) latestAppByJob.set(k, a);
      }});

      const isDirectAppUrl = (u) => Boolean(u && !/simplyhired\\.|indeed\\.|naukri\\./i.test(u));
      const renderUrgentQueue = () => {{
        const tbodyU = document.getElementById("p46-urgent-tbody");
        if (!tbodyU) return;
        const scope = (document.getElementById("f-urg-scope") || {{ value: "all" }}).value;
        const eligibleStatuses = new Set(["DISCOVERED", "AWAITING_APPROVAL", "QA_APPROVED", "MANUAL_REVIEW"]);
        const eligibleCats = new Set(["HIGH_MATCH", "GOOD_MATCH", "NEEDS_MANUAL_REVIEW", "POSSIBLE_MATCH"]);
        let list = jobs.filter(j => {{
          if (j.origin !== "state_db") return false;
          if (!eligibleStatuses.has(j.status)) return false;
          if (j.match_category && !eligibleCats.has(j.match_category)) return false;
          if (!j.match_category && !j.prepared_at) return false;
          const loc = `${{j.job_location || ""}} ${{j.city || ""}}`.toLowerCase();
          const hasDirect = isDirectAppUrl(j.application_url) || isDirectAppUrl(j.career_page_url) || Boolean(j.email_send_allowed && j.hr_email);
          if (scope === "direct" && !hasDirect) return false;
          if (scope === "ahm" && !/(ahmedabad|gandhinagar|gift)/i.test(loc)) return false;
          if (scope === "guj" && !/(ahmedabad|gandhinagar|gujarat|surat|vadodara|rajkot|gift)/i.test(loc)) return false;
          if (scope === "remote" && j.india_remote_eligible !== "YES") return false;
          return true;
        }});
        list.sort((a, b) => {{
          const appA = latestAppByJob.get(String(a.id));
          const appB = latestAppByJob.get(String(b.id));
          const dirA = isDirectAppUrl(a.application_url) ? 3 : (a.email_send_allowed && a.hr_email ? 2 : (isDirectAppUrl(a.career_page_url) ? 1 : 0));
          const dirB = isDirectAppUrl(b.application_url) ? 3 : (b.email_send_allowed && b.hr_email ? 2 : (isDirectAppUrl(b.career_page_url) ? 1 : 0));
          if (dirB !== dirA) return dirB - dirA;
          const qA = appA ? 1 : 0;
          const qB = appB ? 1 : 0;
          if (qB !== qA) return qB - qA;
          if ((a.priority_tier || 3) !== (b.priority_tier || 3)) return (a.priority_tier || 3) - (b.priority_tier || 3);
          return (b.discovery_score ?? b.match_score ?? 0) - (a.discovery_score ?? a.match_score ?? 0) || (b.id - a.id);
        }});
        const sumEl = document.getElementById("urg-summary");
        if (sumEl) sumEl.textContent = `Showing ${{list.length}} urgent opportunities (0-2 yrs prioritized; review before approving)`;
        tbodyU.innerHTML = list.map(j => {{
          const req = latestAppByJob.get(String(j.id));
          const origLink = j.url ? `<a href="${{esc46(j.url)}}" target="_blank" rel="noopener">Original</a>` : "—";
          let directHtml = "";
          if (isDirectAppUrl(j.application_url)) {{
            directHtml = `<a href="${{esc46(j.application_url)}}" target="_blank" rel="noopener"><strong>Direct Apply</strong></a>`;
          }} else if (isDirectAppUrl(j.career_page_url)) {{
            directHtml = `<a href="${{esc46(j.career_page_url)}}" target="_blank" rel="noopener">Career Page (Manual)</a>`;
          }} else if (j.url) {{
            directHtml = `<a href="${{esc46(j.url)}}" target="_blank" rel="noopener">Manual Board Link</a>`;
          }}
          if (j.hr_email && j.email_send_allowed) {{
            directHtml += `<div style="font-size:11px;"><a href="mailto:${{esc46(j.hr_email)}}">${{esc46(j.hr_email)}}</a></div>`;
          }}
          const resStat = j.resume_path ? `Ready (${{esc46(j.resume_path)}})` : "Pending";
          const clStat = j.cover_letter_pdf ? `PDF + Text (${{esc46(j.cover_letter_pdf)}})` : (j.cover_letter_text ? "Text Ready" : "Pending");
          const appStat = req ? `${{esc46(req.status)}} (#${{esc46(req.id)}})` : esc46(j.status || "DISCOVERED");
          return `<tr>
            <td><strong>${{esc46(j.company || "—")}}</strong><div class="muted" style="font-size:11px;">Tier ${{esc46(j.priority_tier)}}</div></td>
            <td>${{esc46(j.role || "—")}}</td>
            <td>${{esc46(j.job_location || j.city || "—")}}<div class="muted" style="font-size:11px;">IN-Remote: ${{esc46(j.india_remote_eligible || "UNKNOWN")}}</div></td>
            <td>${{esc46(j.experience_req || "UNKNOWN")}}</td>
            <td>${{esc46(j.source || "—")}}</td>
            <td>${{origLink}}</td>
            <td>${{directHtml || "—"}}</td>
            <td><strong>${{esc46(j.tailor_score != null ? `${{j.tailor_score}}/10` : (j.discovery_score != null ? `${{j.discovery_score}}/100` : (j.match_score ?? "—")))}}</strong><div class="muted" style="font-size:11px;">${{esc46(j.match_category || "—")}}${{j.discovery_score != null && j.tailor_score != null ? ` · Disc:${{j.discovery_score}}` : ""}}</div></td>
            <td><span class="tag">${{esc46(j.verification_status || "—")}}</span><div class="muted" style="font-size:11px;">${{esc46((j.verification_reason || "").slice(0, 55))}}</div></td>
            <td style="font-size:11px;">${{resStat}}</td>
            <td style="font-size:11px;">${{clStat}}</td>
            <td>
              <span class="tag">${{appStat}}</span>
              <div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:6px;">
                <button type="button" class="btn p46-urg-detail" data-id="${{j.id}}" style="padding:3px 7px;font-size:11px;">JD</button>
                <button type="button" class="btn btn-primary p46-urg-applied" data-id="${{j.id}}" style="padding:3px 7px;font-size:11px;">Applied</button>
                <button type="button" class="btn p46-urg-skip" data-id="${{j.id}}" style="padding:3px 7px;font-size:11px;">Skip</button>
              </div>
            </td>
          </tr>`;
        }}).join("") || `<tr><td colspan="12" class="muted">No urgent sprint opportunities in this filter.</td></tr>`;
        tbodyU.querySelectorAll(".p46-urg-detail").forEach(btn => btn.addEventListener("click", () => openP46DetailModal(btn.dataset.id)));
        tbodyU.querySelectorAll(".p46-urg-applied").forEach(btn => btn.addEventListener("click", async () => {{
          if (!window.location.protocol.startsWith("http")) {{
            alert("Run serve_dashboard.py and open http://127.0.0.1:8765/ to save changes.");
            return;
          }}
          const jid = Number(btn.dataset.id);
          btn.disabled = true; btn.textContent = "Saving…";
          try {{
            const r = await fetch("/api/update_job", {{ method: "POST", headers: {{ "Content-Type": "application/json" }}, body: JSON.stringify({{ id: jid, status: "APPLIED_FORM", note: "Marked applied manually via Urgent Sprint Queue" }}) }});
            const data = await r.json();
            if (!r.ok || !data.ok) throw new Error(data.error || "Request failed");
            const jObj = jobById.get(String(jid));
            if (jObj) jObj.status = "APPLIED_FORM";
            if (window.__mainDashSync) window.__mainDashSync.updateJobStatus(jid, "APPLIED_FORM", data.note);
            renderUrgentQueue();
            if (window.__showToast) window.__showToast(`Marked #${{jid}} as APPLIED_FORM`);
          }} catch (err) {{
            btn.disabled = false; btn.textContent = "Applied";
            if (window.__showToast) window.__showToast(`Failed: ${{err.message}}`, true);
          }}
        }}));
        tbodyU.querySelectorAll(".p46-urg-skip").forEach(btn => btn.addEventListener("click", async () => {{
          if (!window.location.protocol.startsWith("http")) {{
            alert("Run serve_dashboard.py and open http://127.0.0.1:8765/ to save changes.");
            return;
          }}
          const jid = Number(btn.dataset.id);
          btn.disabled = true; btn.textContent = "Saving…";
          try {{
            const r = await fetch("/api/skip", {{ method: "POST", headers: {{ "Content-Type": "application/json" }}, body: JSON.stringify({{ id: jid, reason: "Skipped via Urgent Sprint Queue" }}) }});
            const data = await r.json();
            if (!r.ok || !data.ok) throw new Error(data.error || "Request failed");
            const jObj = jobById.get(String(jid));
            if (jObj) jObj.status = "SKIPPED";
            if (window.__mainDashSync) window.__mainDashSync.updateJobStatus(jid, "SKIPPED", data.reason);
            renderUrgentQueue();
            if (window.__showToast) window.__showToast(`Skipped #${{jid}}`);
          }} catch (err) {{
            btn.disabled = false; btn.textContent = "Skip";
            if (window.__showToast) window.__showToast(`Failed: ${{err.message}}`, true);
          }}
        }}));
      }};
      const fUrg = document.getElementById("f-urg-scope");
      if (fUrg) fUrg.addEventListener("change", renderUrgentQueue);
      renderUrgentQueue();
      const gmailEvents = P46_DATA.gmail_events || [];
      const jobById = new Map(jobs.map(j => [String(j.id), j]));
      const appBody = document.getElementById("p46-approvals-tbody");
      const appMsg = document.getElementById("p46-approval-msg");
      const rebuildLatestAppMap = () => {{
        latestAppByJob.clear();
        approvals.forEach(a => {{
          const k = String(a.job_id);
          if (!latestAppByJob.has(k)) latestAppByJob.set(k, a);
        }});
      }};
      const renderApprovals = (flashReqId = null) => {{
        appBody.innerHTML = approvals.map(a => {{
          const job = jobById.get(String(a.job_id)) || {{}};
          const isPending = a.status === "PENDING";
          const btns = isPending
            ? `<button type="button" class="btn btn-primary p46-app-act" data-ep="/api/approve_request" data-id="${{a.id}}" data-hash="${{esc46(a.content_hash || "")}}">Approve</button>
               <button type="button" class="btn p46-app-act" data-ep="/api/reject_request" data-id="${{a.id}}" data-hash="${{esc46(a.content_hash || "")}}">Reject</button>
               <button type="button" class="btn p46-app-act" data-ep="/api/cancel_approval" data-id="${{a.id}}" data-hash="${{esc46(a.content_hash || "")}}">Cancel</button>`
            : `<span class="muted">${{esc46(a.decided_at || "Decided")}}</span>`;
          const clSnippet = (a.cover_letter || job.cover_letter_text || "").slice(0, 140);
          const resName = (a.resume_path || job.resume_path || "Resume PDF").split(/[\\/]/).pop();
          const rowCls = Number(a.id) === Number(flashReqId) ? ' class="row-flash"' : "";
          return `<tr${{rowCls}}>
            <td>#${{esc46(a.id)}}<div class="muted" style="font-size:11px;">Job #${{esc46(a.job_id)}}</div><div class="muted" style="font-size:10px;">v:${{esc46((a.content_hash || "").slice(0,8) || "legacy")}}</div></td>
            <td><strong>${{esc46(job.company || "—")}}</strong><div class="muted" style="font-size:11px;">${{esc46(job.role || "—")}}</div><div class="muted" style="font-size:11px;">${{esc46(job.job_location || job.city || "—")}}</div></td>
            <td><span class="tag">${{esc46(a.channel)}}</span><div style="font-size:11px;word-break:break-all;">${{esc46(a.target)}}</div>${{job.url ? `<a href="${{esc46(job.url)}}" target="_blank" rel="noopener" style="font-size:11px;">Job URL</a>` : ""}}</td>
            <td style="max-width:340px;"><div style="font-weight:600;font-size:12px;">${{esc46(a.subject || "(Form Pitch)")}}</div><div class="muted" style="font-size:11px;white-space:pre-wrap;">${{esc46((a.preview_text || "").slice(0, 180))}}</div>${{clSnippet ? `<div class="muted" style="font-size:11px;margin-top:4px;"><strong>Cover Letter:</strong> ${{esc46(clSnippet)}}...</div>` : ""}}<div class="muted" style="font-size:11px;"><strong>Resume:</strong> ${{esc46(resName)}}</div></td>
            <td><div>Tailor: ${{esc46(job.tailor_score != null ? `${{job.tailor_score}}/10` : "—")}} | Disc: ${{esc46(job.discovery_score != null ? `${{job.discovery_score}}/100` : "—")}} | Exp: ${{esc46(job.experience_req || "UNKNOWN")}}</div><div class="muted" style="font-size:11px;">${{esc46(job.verification_status || "—")}}: ${{esc46((job.verification_reason || "").slice(0, 60))}}</div></td>
            <td><span class="tag">${{esc46(a.status)}}</span><div class="muted" style="font-size:10px;">${{esc46((a.created_at || "").slice(0,16))}}</div></td>
            <td style="display:flex;gap:4px;flex-wrap:wrap;">${{btns}}</td>
          </tr>`;
        }}).join("") || `<tr><td colspan="7" class="muted">No approval requests queued yet.</td></tr>`;
        appBody.querySelectorAll(".p46-app-act").forEach(btn => btn.addEventListener("click", () => postApprovalAction(btn.dataset.ep, Number(btn.dataset.id), btn.dataset.hash, btn)));
      }};
      const fuBody = document.getElementById("p46-followups-tbody");
      if (fuBody) {{
        const fuList = P46_DATA.follow_ups || [];
        fuBody.innerHTML = fuList.map(f => `<tr>
          <td>#${{esc46(f.id)}}</td>
          <td><strong>${{esc46(f.company || "—")}}</strong><div class="muted" style="font-size:11px;">Job #${{esc46(f.job_id)}} · ${{esc46(f.role || "—")}}</div></td>
          <td><span class="tag">${{esc46(f.channel)}}</span> <span style="font-size:11px;">${{esc46(f.target)}}</span></td>
          <td style="font-size:11px;">${{esc46(f.due_at)}}</td>
          <td><span class="tag">${{esc46(f.status)}}</span>${{f.cancel_reason ? `<div class="muted" style="font-size:10px;">${{esc46(f.cancel_reason)}}</div>` : ""}}</td>
          <td>#${{esc46(f.provenance_event_id)}}</td>
        </tr>`).join("") || `<tr><td colspan="6" class="muted">No follow-up drafts scheduled.</td></tr>`;
      }}
      const staleBody = document.getElementById("p46-stale-exec-tbody");
      if (staleBody) {{
        const staleList = P46_DATA.stale_executing || [];
        staleBody.innerHTML = staleList.map(s => `<tr>
          <td>#${{esc46(s.request_id)}}</td>
          <td>#${{esc46(s.job_id)}}</td>
          <td><strong>${{esc46(s.company || "—")}}</strong><div class="muted" style="font-size:11px;">${{esc46(s.role || "—")}}</div></td>
          <td><span class="tag">${{esc46(s.channel)}}</span> <span style="font-size:11px;">${{esc46(s.target)}}</span></td>
          <td style="font-size:11px;">${{esc46(s.claimed_at || "—")}}</td>
          <td>${{esc46(s.age_minutes != null ? s.age_minutes : "—")}}</td>
        </tr>`).join("") || `<tr><td colspan="6" class="muted">No stale/interrupted EXECUTING approvals.</td></tr>`;
      }}
      const postApprovalAction = async (endpoint, reqId, contentHash, btnEl) => {{
        const rowEl = btnEl ? btnEl.closest("tr") : null;
        const rowBtns = rowEl ? Array.from(rowEl.querySelectorAll(".p46-app-act")) : [];
        const origLabel = btnEl ? btnEl.textContent : "";
        rowBtns.forEach(b => {{ b.disabled = true; }});
        if (btnEl) btnEl.textContent = "Saving…";
        appMsg.textContent = `Saving decision for #${{reqId}}...`;
        try {{
          const r = await fetch(endpoint, {{ method: "POST", headers: {{ "Content-Type": "application/json" }}, body: JSON.stringify({{ request_id: reqId, content_hash: contentHash || "" }}) }});
          const data = await r.json();
          if (!r.ok || !data.ok) throw new Error(data.error || "Request failed");
          const reqObj = approvals.find(x => Number(x.id) === reqId);
          const nowStamp = new Date().toISOString().slice(0, 16).replace("T", " ");
          if (reqObj) {{
            reqObj.status = data.status;
            reqObj.decided_at = nowStamp;
          }}
          if (data.status === "REJECTED" || data.status === "CANCELLED") {{
            const jObj = jobById.get(String(data.job_id));
            if (jObj) jObj.status = data.status;
            if (window.__mainDashSync) window.__mainDashSync.updateJobStatus(data.job_id, data.status);
          }}
          rebuildLatestAppMap();
          renderApprovals(reqId);
          renderUrgentQueue();
          appMsg.textContent = `Updated request #${{reqId}} -> ${{data.status}}`;
          if (window.__showToast) window.__showToast(`Request #${{reqId}} -> ${{data.status}}`);
        }} catch (err) {{
          rowBtns.forEach(b => {{ b.disabled = false; }});
          if (btnEl) btnEl.textContent = origLabel;
          appMsg.textContent = `Action failed (run via serve_dashboard.py): ${{err.message}}`;
          if (window.__showToast) window.__showToast(`Failed: ${{err.message}}`, true);
        }}
      }};
      window.__p46Sync = {{
        updateJobStatus(jobId, newStatus) {{
          const jObj = jobById.get(String(jobId));
          if (jObj) {{
            jObj.status = newStatus;
            renderUrgentQueue();
          }}
        }},
        addJob(jobObj) {{
          jobs.unshift(jobObj);
          jobById.set(String(jobObj.id), jobObj);
          renderUrgentQueue();
        }},
      }};
      renderApprovals();

      const gmBody = document.getElementById("p46-gmail-tbody");
      gmBody.innerHTML = gmailEvents.map(ev => `<tr>
        <td><span class="tag">${{esc46(ev.event_type)}}</span></td>
        <td style="font-size:12px;">${{esc46(ev.sender)}}</td>
        <td style="font-size:12px;">${{esc46(ev.subject)}}</td>
        <td style="font-size:11px;">${{esc46(ev.matched_by || "—")}} ${{ev.job_id ? `(Job #${{esc46(ev.job_id)}})` : ""}}</td>
        <td style="font-size:11px;">${{esc46((ev.received_at || "").slice(0,22))}}</td>
        <td style="font-size:11px;">${{esc46((ev.synced_at || "").slice(0,16))}}</td>
      </tr>`).join("") || `<tr><td colspan="6" class="muted">No Gmail tracking events synced yet.</td></tr>`;

      const compBody = document.getElementById("p46-companies-tbody");
      compBody.innerHTML = companies.map(c => `<tr>
        <td><strong>${{esc46(c.name || c.company_domain)}}</strong><div class="muted" style="font-size:11px;">${{esc46(c.company_domain)}}</div></td>
        <td>${{c.official_url ? `<a href="${{esc46(c.official_url)}}" target="_blank" rel="noopener">Site</a>` : "—"}}</td>
        <td>${{c.career_url ? `<a href="${{esc46(c.career_url)}}" target="_blank" rel="noopener">Careers</a>` : "—"}}</td>
        <td>${{esc46(c.location || c.city || "—")}}</td>
        <td>${{esc46(c.ats_provider || "—")}}${{c.ats_slug ? ` / ${{esc46(c.ats_slug)}}` : ""}}</td>
        <td>${{esc46(c.confidence ?? 0)}}% <div class="muted" style="font-size:11px;">${{esc46(c.company_size || "UNKNOWN")}}</div></td>
        <td><span class="tag">${{esc46(c.verification_status || "UNVERIFIED")}}</span><div class="muted" style="font-size:11px;">${{esc46(c.verification_reason || "")}}</div></td>
        <td>${{esc46(c.source || "—")}} <div class="muted" style="font-size:11px;">Active: ${{esc46(c.active_jobs_count || 0)}}</div></td>
        <td style="font-size:11px;">${{esc46((c.last_checked_at || "").slice(0,16))}}</td>
      </tr>`).join("") || `<tr><td colspan="9" class="muted">No companies registered yet.</td></tr>`;

      const dh = P46_DATA.discovery_health || {{}};
      const mf = dh.missing_fields || {{}};
      const dhMissing = document.getElementById("p46-health-missing");
      if (dhMissing) {{
        dhMissing.textContent = `DB Quality Snapshot (jobs=${{mf.total ?? jobs.length}}): missing_company=${{mf.missing_company ?? 0}}, missing_jd=${{mf.missing_jd ?? 0}}, missing_apply_url=${{mf.missing_apply_url ?? 0}}, missing_verification=${{mf.missing_verification ?? 0}}`;
      }}
      const dhBody = document.getElementById("p46-health-tbody");
      if (dhBody) {{
        const provRows = dh.providers || [];
        dhBody.innerHTML = provRows.map(r => `<tr>
          <td><strong>${{esc46(r.provider)}}</strong></td>
          <td>${{esc46(r.runs_count || 0)}}</td>
          <td>${{esc46(r.companies_scanned || 0)}}</td>
          <td>${{esc46(r.listings_discovered || 0)}} / ${{esc46(r.details_fetched || 0)}}</td>
          <td>${{esc46(r.active_verified || 0)}} / ${{esc46(r.flutter_verified || 0)}} / ${{esc46(r.fresher_count || 0)}} / ${{esc46(r.india_remote_count || 0)}}</td>
          <td>${{esc46(r.duplicates || 0)}} / ${{esc46(r.filtered_irrelevant || 0)}}</td>
          <td>${{esc46(r.errors_count || 0)}}</td>
          <td>${{esc46(r.avg_duration_sec ?? 0)}}s</td>
          <td style="font-size:11px;">${{esc46((r.last_run_at || "").slice(0,16))}}</td>
        </tr>`).join("") || `<tr><td colspan="9" class="muted">No discovery_runs telemetry recorded yet.</td></tr>`;
      }}

      const openP46DetailModal = (jobId) => {{
        const item = jobs.find(x => String(x.id) === String(jobId));
        if (!item) return;
        document.getElementById("p46-modal-title").textContent = `${{item.company || "Unknown"}} — ${{item.role || "Vacancy"}}`;
        const links = [
          item.official_company_url ? `<a href="${{esc46(item.official_company_url)}}" target="_blank" rel="noopener">Official Site</a>` : "",
          item.career_page_url ? `<a href="${{esc46(item.career_page_url)}}" target="_blank" rel="noopener">Career Page</a>` : "",
          item.official_listing_url ? `<a href="${{esc46(item.official_listing_url)}}" target="_blank" rel="noopener">Official Listing</a>` : "",
          (item.application_url || item.url) ? `<a href="${{esc46(item.application_url || item.url)}}" target="_blank" rel="noopener">View Source URL</a>` : "",
        ].filter(Boolean).join(" | ");
        document.getElementById("p46-modal-body").innerHTML = `
          <p><strong>Location:</strong> ${{esc46(item.job_location || item.city || "—")}} | <strong>India Remote:</strong> ${{esc46(item.india_remote_eligible || "UNKNOWN")}} | <strong>Experience:</strong> ${{esc46(item.experience_req || "UNKNOWN")}}</p>
          <p><strong>Verification:</strong> ${{esc46(item.verification_status || "—")}} — ${{esc46(item.verification_reason || "")}}</p>
          <p><strong>Match:</strong> ${{esc46(item.match_category || "—")}} (Disc: ${{esc46(item.discovery_score ?? "—")}}/100, Tailor: ${{esc46(item.tailor_score ?? "—")}}/10) — ${{esc46(item.match_explanation || "")}}</p>
          <p><strong>Links (read-only):</strong> ${{links || "—"}}</p>
          <p><strong>Discovery Sources:</strong> ${{esc46((item.discovery_sources || []).join("; ") || item.source || "—")}}</p>
          <p><strong>Last Checked:</strong> ${{esc46(item.last_checked_at || item.date_ist || "—")}}</p>
          <hr style="border-color:var(--border);" />
          <pre style="white-space:pre-wrap;font-family:inherit;font-size:12px;">${{esc46(item.jd_text || "No full job description stored yet.")}}</pre>
        `;
        document.getElementById("p46-detail-modal").style.display = "flex";
      }};
      const filterIds = ["f-p46-search", "f-p46-size", "f-p46-ats", "f-p46-remote", "f-p46-exp", "f-p46-match", "f-p46-vstatus"];
      const renderP46Jobs = () => {{
        const q = (document.getElementById("f-p46-search").value || "").toLowerCase();
        const sz = document.getElementById("f-p46-size").value;
        const ats = document.getElementById("f-p46-ats").value;
        const rem = document.getElementById("f-p46-remote").value;
        const exp = document.getElementById("f-p46-exp").value;
        const mc = document.getElementById("f-p46-match").value;
        const vs = document.getElementById("f-p46-vstatus").value;
        const list = jobs.filter(j => {{
          if (j.status === "SKIPPED" || j.status === "REJECTED" || j.status === "CANCELLED") return false;
          if (sz && (j.company_size || "UNKNOWN") !== sz) return false;
          if (ats && (j.ats_provider || "") !== ats) return false;
          if (rem && (j.india_remote_eligible || "UNKNOWN") !== rem) return false;
          if (exp && (j.experience_req || "UNKNOWN") !== exp) return false;
          if (mc && (j.match_category || "") !== mc) return false;
          if (vs && (j.verification_status || "") !== vs) return false;
          if (q && !`${{j.company}} ${{j.role}} ${{j.job_location}} ${{j.city}}`.toLowerCase().includes(q)) return false;
          return true;
        }}).slice(0, 150);
        const tbody = document.getElementById("p46-jobs-tbody");
        tbody.innerHTML = list.map(j => `<tr>
          <td>${{esc46(j.company || "—")}}</td>
          <td>${{esc46(j.role || "—")}}</td>
          <td>${{esc46(j.job_location || j.city || "—")}} <span class="muted" style="font-size:11px;">(Remote: ${{esc46(j.india_remote_eligible || "UNKNOWN")}})</span></td>
          <td>${{esc46(j.ats_provider || "—")}}</td>
          <td>${{esc46(j.experience_req || "UNKNOWN")}}</td>
          <td>${{esc46(j.verification_status || "—")}}</td>
          <td>${{esc46(j.match_category || "—")}} ${{j.discovery_score != null ? `(D:${{j.discovery_score}})` : (j.match_score != null ? `(${{j.match_score}})` : "")}}</td>
          <td><button type="button" class="btn p46-open-detail" data-id="${{j.id}}">View Details</button></td>
        </tr>`).join("") || `<tr><td colspan="8" class="muted">No matching jobs.</td></tr>`;
        tbody.querySelectorAll(".p46-open-detail").forEach(btn => btn.addEventListener("click", () => openP46DetailModal(btn.dataset.id)));
      }};
      filterIds.forEach(id => document.getElementById(id).addEventListener("input", renderP46Jobs));
      filterIds.forEach(id => document.getElementById(id).addEventListener("change", renderP46Jobs));
      document.getElementById("p46-modal-close").addEventListener("click", () => {{ document.getElementById("p46-detail-modal").style.display = "none"; }});
      renderP46Jobs();
    }})();
  </script>
</body>
</html>
"""


def generate_dashboard(
    db_path: Path | None = None,
    output_path: Path | None = None,
    proofs_dir: Path | None = None,
    resume_root: Path | None = None,
) -> Path:
    base_dir = Path(__file__).resolve().parent
    resolved_db = db_path or (base_dir / "state.db")
    resolved_proofs = proofs_dir or (base_dir / "proofs")
    resolved_out = output_path or (base_dir / "exports" / "dashboard.html")
    resolved_root = resume_root or base_dir.parent

    payload = _load_db_data(resolved_db, resolved_proofs, resume_root=resolved_root)
    html_text = _render_html(payload)

    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_text(html_text, encoding="utf-8")
    return resolved_out


if __name__ == "__main__":
    out = generate_dashboard()
    print(f"Dashboard generated: {out}")
