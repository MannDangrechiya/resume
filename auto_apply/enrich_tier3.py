from __future__ import annotations

import argparse
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from config import get_settings
from dashboard import generate_dashboard
from db import get_conn, is_blocked_email_domain, is_email_invalid, update_job

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
CAREER_HINTS = ("career", "careers", "job", "jobs", "join-us", "work-with-us", "hiring")
BAD_EMAIL_PREFIXES = (
    "name@",
    "example@",
    "john@",
    "johndoe@",
    "jane@",
    "noreply@",
    "no-reply@",
    "donotreply@",
    "privacy@",
    "legal@",
    "dpo@",
    "security@",
    "abuse@",
    "press@",
    "media@",
    "ir@",
    "investor",
    "sales@",
    "analystrelations@",
    "customercare@",
    "customer@",
    "report2",
    "whistle",
    "ethics@",
    "compliance@",
    "biz@",
    "business@",
    "services@",
    "inquiries",
    "inquiry",
    "enquiries",
    "enquiry",
    "marketing@",
    "billing@",
    "accounts@",
    "finance@",
    "helpdesk@",
    "grievance@",
    "info.de@",
    "support@",
    "webmaster@",
    "sentry@",
    "test@",
    "user@",
    "email@",
    "yourname@",
)
BAD_EMAIL_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".woff")
PREFERRED_PREFIXES = ("career", "careers", "hr", "hiring", "talent", "recruit", "jobs", "people")


def _clean_company_from_url(url: str) -> str:
    host = (urlparse(url).netloc or "").lower()
    host = re.sub(r"^www\.", "", host)
    base = host.split(".")[0] if host else ""
    return base.replace("-", " ").title()


def _pick_best_email(emails: list[str], site_host: str, invalid_set: set[str]) -> str:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in emails:
        e = raw.strip().lower().strip(".,;:")
        if e in seen:
            continue
        seen.add(e)
        if any(e.endswith(ext) for ext in BAD_EMAIL_EXTS):
            continue
        if any(e.startswith(pref) for pref in BAD_EMAIL_PREFIXES):
            continue
        if any(sub in e for sub in ("-sales@", "customercare", "report2", "whistleblower")):
            continue
        if is_blocked_email_domain(e) or e in invalid_set:
            continue
        if "sentry" in e or "wixpress" in e or "schema.org" in e or "example." in e:
            continue
        cleaned.append(e)

    if not cleaned:
        return ""

    # Prefer HR/careers emails on same domain first
    root = site_host.lower().removeprefix("www.")
    def score(e: str) -> tuple[int, int]:
        dom = e.split("@", 1)[1]
        same_dom = 1 if (root in dom or dom in root) else 0
        good_pref = 1 if any(e.startswith(p) for p in PREFERRED_PREFIXES) else 0
        return (same_dom, good_pref)

    cleaned.sort(key=score, reverse=True)
    # Require either same domain OR explicit career/hr prefix
    best = cleaned[0]
    s_dom, s_pref = score(best)
    if s_dom == 0 and s_pref == 0:
        return ""
    return best


def _probe_company(item: dict, invalid_set: set[str]) -> dict:
    url = (item.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return {**item, "action": "SKIP", "reason": "Invalid or empty URL", "found_email": "", "career_url": ""}

    host = (urlparse(url).netloc or "").lower()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
    }
    found_emails: list[str] = []
    career_url = ""
    reachable = False

    candidates = [url, urljoin(url.rstrip("/") + "/", "careers"), urljoin(url.rstrip("/") + "/", "jobs"), urljoin(url.rstrip("/") + "/", "contact")]
    try:
        with httpx.Client(headers=headers, timeout=8.0, follow_redirects=True) as client:
            for idx, target in enumerate(candidates):
                try:
                    resp = client.get(target)
                except Exception:
                    continue
                if resp.status_code >= 400:
                    continue
                reachable = True
                text = resp.text[:120000]
                if idx in (1, 2) and not career_url:
                    career_url = str(resp.url)
                found_emails.extend(EMAIL_RE.findall(text))
                if not career_url and idx == 0:
                    # Look for href containing career/jobs
                    for m in re.finditer(r'href=["\']([^"\']+)["\']', text, re.IGNORECASE):
                        href = m.group(1)
                        low = href.lower()
                        if any(h in low for h in CAREER_HINTS) and not low.startswith(("mailto:", "javascript:", "#")):
                            full = urljoin(str(resp.url), href)
                            if full.startswith(("http://", "https://")):
                                career_url = full
                                break
                if _pick_best_email(found_emails, host, invalid_set):
                    break
    except Exception:
        pass

    best_email = _pick_best_email(found_emails, host, invalid_set)
    comp = (item.get("company") or "").strip()
    if not comp or comp.isdigit():
        comp = _clean_company_from_url(url)

    if best_email:
        return {**item, "company_fixed": comp, "action": "EMAIL_READY", "found_email": best_email, "career_url": career_url or url, "reason": "Enriched HR/career email"}
    if career_url:
        return {**item, "company_fixed": comp, "action": "MANUAL_CAREERS", "found_email": "", "career_url": career_url, "reason": "Career page found (no public email)"}
    if not reachable:
        return {**item, "company_fixed": comp, "action": "SKIP", "found_email": "", "career_url": "", "reason": "Website unreachable / blocked (403/timeout)"}
    return {**item, "company_fixed": comp, "action": "SKIP", "found_email": "", "career_url": "", "reason": "No career page or HR email found"}


def main() -> None:
    parser = argparse.ArgumentParser(description="Enrich & classify remaining Tier 3 DISCOVERED bare-homepage rows.")
    parser.add_argument("--apply", action="store_true", help="Write updates to state.db and regenerate dashboard.html.")
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()

    settings = get_settings()
    with get_conn(settings.db_path) as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, company, role, source, hr_email, url FROM jobs WHERE status = 'DISCOVERED' ORDER BY id ASC"
            ).fetchall()
        ]
        invalid_set = {
            r["email"].strip().lower()
            for r in conn.execute("SELECT email FROM invalid_emails").fetchall()
        }

    print(f"Probing {len(rows)} DISCOVERED row(s) with {args.workers} workers...")
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(_probe_company, r, invalid_set) for r in rows]
        for fut in as_completed(futs):
            results.append(fut.result())

    counts: dict[str, int] = {}
    for res in results:
        counts[res["action"]] = counts.get(res["action"], 0) + 1
    print("Results:", counts)

    email_ready = [r for r in results if r["action"] == "EMAIL_READY"]
    print(f"\nEMAIL_READY ({len(email_ready)}):")
    for r in email_ready[:20]:
        print(f"  id={r['id']} | {r['company_fixed']} -> {r['found_email']}")

    if not args.apply:
        print("\nDry-run only. Re-run with --apply to update state.db and dashboard.html.")
        return

    with get_conn(settings.db_path) as conn:
        for res in results:
            jid = int(res["id"])
            comp = res["company_fixed"]
            if res["action"] == "EMAIL_READY":
                conn.execute(
                    "UPDATE jobs SET company = ?, hr_email = ?, priority_tier = 2, qa_notes = ? WHERE id = ?",
                    (comp, res["found_email"], res["reason"], jid),
                )
            elif res["action"] == "MANUAL_CAREERS":
                existing = conn.execute(
                    "SELECT id FROM jobs WHERE url = ? AND id != ?",
                    (res["career_url"], jid),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE jobs SET company = ?, status = 'SKIPPED', error = ? WHERE id = ?",
                        (comp, f"Duplicate of job #{existing['id']} ({res['career_url']})", jid),
                    )
                else:
                    conn.execute(
                        "UPDATE jobs SET company = ?, url = ?, status = 'MANUAL_REVIEW', qa_notes = ? WHERE id = ?",
                        (comp, res["career_url"], res["reason"], jid),
                    )
            else:
                conn.execute(
                    "UPDATE jobs SET company = ?, status = 'SKIPPED', error = ? WHERE id = ?",
                    (comp, res["reason"], jid),
                )

    dashboard_path = settings.exports_dir / "dashboard.html"
    generate_dashboard(settings.db_path, dashboard_path, settings.proofs_dir)
    print(f"\nUpdated {len(results)} row(s) in state.db and regenerated {dashboard_path}")


if __name__ == "__main__":
    main()
