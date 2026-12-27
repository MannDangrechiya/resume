from __future__ import annotations

import argparse
import json
import logging
import re
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from db import IST, get_companies_for_enrichment, get_conn, upsert_company
from discovery_providers import USER_AGENT, detect_ats_from_url, fetch_with_retry
from job_verifier import extract_domain, is_job_board_url, normalize_company_name

logger = logging.getLogger(__name__)

ASSET_EXT_RE = re.compile(r"\.(css|js|png|jpg|jpeg|gif|svg|webp|ico|woff|woff2|pdf|zip)(\?|$)", re.IGNORECASE)
GARBAGE_COMPANY_NAMES = frozenset({"home", "index", "careers", "jobs", "website", "unknown", "none", "null"})
KNOWN_MNC_DOMAINS = frozenset(
    {
        "accenture.com",
        "tcs.com",
        "infosys.com",
        "wipro.com",
        "hcltech.com",
        "cognizant.com",
        "capgemini.com",
        "ibm.com",
        "deloitte.com",
        "pwc.com",
        "ey.com",
        "kpmg.com",
        "nttdata.com",
        "techmahindra.com",
        "ltm.com",
        "ltimindtree.com",
        "mphasis.com",
        "hexaware.com",
        "oracle.com",
        "fujitsu.com",
        "dxc.com",
        "atos.net",
        "globallogic.com",
    }
)


def is_valid_official_url(url: str) -> bool:
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return False
    if ASSET_EXT_RE.search(raw):
        return False
    if is_job_board_url(raw):
        return False
    dom = extract_domain(raw)
    return bool(dom and "." in dom)


def clean_registry_company_name(raw_name: str, domain: str = "") -> tuple[str, bool]:
    """Return (cleaned_name, is_suspect)."""
    s = unicodedata.normalize("NFKC", raw_name or "").strip()
    s = re.sub(r"'s\s+website\s*$", "", s, flags=re.IGNORECASE).strip()
    low = s.lower()
    if not s or s.isdigit() or low in GARBAGE_COMPANY_NAMES or len(s) < 2:
        if domain:
            fallback = domain.split(".")[0].replace("-", " ").title()
            return fallback, True
        return s, True
    return s, False


def _origin_from_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def seed_registry_from_existing_jobs(db_path: Path) -> dict[str, int]:
    """Idempotently populate the `companies` registry from existing non-job-board `jobs` rows.

    Never invents ATS slugs, never modifies `jobs.status`, and marks questionable entries NEEDS_REVIEW.
    """
    stats = {"scanned": 0, "registered": 0, "skipped_invalid": 0, "needs_review": 0}
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, company, url, source, priority_tier
            FROM jobs
            WHERE url LIKE 'http%'
            ORDER BY id ASC
            """
        ).fetchall()

    seen_domains: set[str] = set()
    for r in rows:
        stats["scanned"] += 1
        url = str(r["url"] or "").strip()
        if not is_valid_official_url(url):
            stats["skipped_invalid"] += 1
            continue
        dom = extract_domain(url)
        if not dom or dom in seen_domains:
            continue
        seen_domains.add(dom)

        raw_name = str(r["company"] or "").strip()
        clean_name, is_suspect = clean_registry_company_name(raw_name, dom)
        ats_provider, ats_slug = detect_ats_from_url(url)
        official_url = _origin_from_url(url)
        path_low = (urllib.parse.urlparse(url).path or "").lower()
        career_url = url if any(k in path_low for k in ("career", "job", "join", "openings")) else ""
        is_mnc = any(dom == m or dom.endswith(f".{m}") for m in KNOWN_MNC_DOMAINS)
        company_size = "MNC_ENTERPRISE" if is_mnc else "UNKNOWN"
        city = "Ahmedabad/Gandhinagar" if int(r["priority_tier"] or 0) == 1 else ""

        vstatus = "NEEDS_REVIEW" if is_suspect else "UNVERIFIED"
        vreason = "Suspicious/generic original name; inferred from domain" if is_suspect else "Seeded from existing DB record; pending live verification"
        if is_suspect:
            stats["needs_review"] += 1

        upsert_company(
            db_path,
            company_domain=dom,
            normalized_name=normalize_company_name(clean_name),
            name=clean_name,
            official_url=official_url,
            career_url=career_url,
            ats_provider=ats_provider,
            ats_slug=ats_slug,
            city=city,
            company_size=company_size,
            is_mnc=is_mnc,
            source=str(r["source"] or "existing_jobs"),
            source_evidence=f"seeded_from_job_id:{r['id']}",
            verified=False,
            verification_status=vstatus,
            verification_reason=vreason,
        )
        stats["registered"] += 1

    return stats


def probe_company_official_site(
    official_url: str,
    *,
    career_url: str = "",
    client: httpx.Client | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Read-only strict-TLS probe of an official company site to find career page & ATS board slug."""
    if not is_valid_official_url(official_url):
        return {
            "ok": False,
            "verified": False,
            "verification_status": "REJECTED",
            "reason": f"Invalid or non-official URL: {official_url}",
            "career_url": "",
            "ats_provider": "",
            "ats_slug": "",
            "has_jsonld_jobposting": False,
            "error": "invalid_url",
        }

    base = _origin_from_url(official_url).rstrip("/")
    candidates = [u for u in (career_url, official_url, f"{base}/careers", f"{base}/jobs") if u]
    seen: set[str] = set()
    ordered = [u for u in candidates if not (u in seen or seen.add(u))]

    found_career = career_url if (career_url and is_valid_official_url(career_url)) else ""
    found_ats = ""
    found_slug = ""
    has_jsonld = False
    last_error = ""
    reachable = False
    domain = extract_domain(official_url)

    owns_client = client is None
    http = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=timeout, follow_redirects=True)
    try:
        for target in ordered:
            try:
                resp = fetch_with_retry(http, target, max_retries=1, base_delay=0.4)
            except Exception as exc:
                last_error = str(exc)
                continue
            if resp.status_code >= 400 or "text/html" not in resp.headers.get("content-type", ""):
                last_error = f"HTTP {resp.status_code} on {target}"
                continue
            reachable = True
            final_url = str(resp.url)
            html = resp.text[:150000]

            ats, slug = detect_ats_from_url(final_url)
            if ats:
                found_ats, found_slug = ats, slug
                found_career = final_url
                break

            soup = BeautifulSoup(html, "html.parser")
            if 'application/ld+json' in html.lower() and '"jobposting"' in html.lower().replace(" ", ""):
                has_jsonld = True
                found_career = found_career or final_url

            for a in soup.select("a[href]"):
                href = (a.get("href") or "").strip()
                if not href or href.startswith(("mailto:", "javascript:", "#")):
                    continue
                full = urllib.parse.urljoin(final_url, href)
                a_ats, a_slug = detect_ats_from_url(full)
                if a_ats:
                    found_ats, found_slug = a_ats, a_slug
                    found_career = full
                    break
                if not found_career:
                    txt = a.get_text(" ", strip=True).lower()
                    if any(k in href.lower() or k in text for k in ("career", "jobs", "openings", "join us")) if False else any(k in href.lower() or k in txt for k in ("career", "jobs", "openings", "join us")):
                        if extract_domain(full) == domain and not ASSET_EXT_RE.search(full):
                            found_career = full
            if not found_ats:
                for raw_u in re.findall(r"https?://[A-Za-z0-9._-]+(?:\.keka\.com/careers|\.freshteam\.com/jobs|boards\.greenhouse\.io/[A-Za-z0-9_-]+|jobs\.lever\.co/[A-Za-z0-9_-]+|jobs\.ashbyhq\.com/[A-Za-z0-9_-]+)", html):
                    a_ats, a_slug = detect_ats_from_url(raw_u)
                    if a_ats and a_slug:
                        found_ats, found_slug = a_ats, a_slug
                        found_career = raw_u
                        break
            if found_ats or has_jsonld:
                break
    finally:
        if owns_client:
            http.close()

    if found_ats and found_slug:
        return {
            "ok": True,
            "verified": True,
            "verification_status": "VERIFIED",
            "confidence": 90,
            "reason": f"Official career page links to {found_ats} board ({found_slug})",
            "career_url": found_career,
            "ats_provider": found_ats,
            "ats_slug": found_slug,
            "has_jsonld_jobposting": has_jsonld,
            "error": "",
        }
    if has_jsonld and found_career:
        return {
            "ok": True,
            "verified": True,
            "verification_status": "VERIFIED",
            "confidence": 85,
            "reason": "Official career page exposes Schema.org JobPosting JSON-LD",
            "career_url": found_career,
            "ats_provider": "",
            "ats_slug": "",
            "has_jsonld_jobposting": True,
            "error": "",
        }
    if found_career:
        return {
            "ok": True,
            "verified": False,
            "verification_status": "NEEDS_REVIEW",
            "confidence": 55,
            "reason": "Career page reachable but no supported ATS board or JSON-LD detected",
            "career_url": found_career,
            "ats_provider": found_ats,
            "ats_slug": found_slug,
            "has_jsonld_jobposting": False,
            "error": "",
        }
    if reachable:
        return {
            "ok": True,
            "verified": False,
            "verification_status": "NEEDS_REVIEW",
            "confidence": 40,
            "reason": "Official site reachable but no career page found",
            "career_url": "",
            "ats_provider": "",
            "ats_slug": "",
            "has_jsonld_jobposting": False,
            "error": "",
        }
    return {
        "ok": False,
        "verified": False,
        "verification_status": "UNVERIFIED",
        "confidence": 0,
        "reason": f"Official site unreachable: {last_error[:120]}",
        "career_url": "",
        "ats_provider": "",
        "ats_slug": "",
        "has_jsonld_jobposting": False,
        "error": last_error[:200],
    }


def enrich_registry_batch(
    db_path: Path,
    *,
    limit: int = 20,
    offset: int = 0,
    retry_after_hours: int = 24,
    include_verified: bool = False,
    workers: int = 1,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Incrementally enrich a paginated batch of companies in the registry (resume-safe)."""
    companies = get_companies_for_enrichment(
        db_path,
        limit=limit,
        offset=offset,
        include_verified=include_verified,
    )
    stats: dict[str, Any] = {
        "attempted": 0,
        "verified": 0,
        "needs_review": 0,
        "failed": 0,
        "ats_detected": {},
    }
    now_ist = datetime.now(IST)
    next_retry = (now_ist + timedelta(hours=max(1, retry_after_hours))).strftime("%Y-%m-%dT%H:%M:%S%z")

    def _run_one(c: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        res = probe_company_official_site(
            str(c.get("official_url") or ""),
            career_url=str(c.get("career_url") or ""),
            client=client,
            timeout=6.0,
        )
        return c, res

    results: list[tuple[dict[str, Any], dict[str, Any]]] = []
    if workers > 1 and client is None and len(companies) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(companies))) as pool:
            futs = [pool.submit(_run_one, c) for c in companies]
            for fut in as_completed(futs):
                results.append(fut.result())
    else:
        for c in companies:
            results.append(_run_one(c))

    for c, res in results:
        stats["attempted"] += 1
        prev_retries = int(c.get("retry_count") or 0)
        if res["verified"]:
            stats["verified"] += 1
        elif res["ok"]:
            stats["needs_review"] += 1
        else:
            stats["failed"] += 1
        if res["ats_provider"]:
            stats["ats_detected"][res["ats_provider"]] = stats["ats_detected"].get(res["ats_provider"], 0) + 1

        upsert_company(
            db_path,
            company_domain=str(c["company_domain"]),
            career_url=res["career_url"],
            ats_provider=res["ats_provider"],
            ats_slug=res["ats_slug"],
            verified=bool(res["verified"]),
            verification_status=res["verification_status"],
            verification_reason=res["reason"],
            last_success_at=now_ist.strftime("%Y-%m-%dT%H:%M:%S%z") if res["ok"] else "",
            last_error=res["error"],
            retry_count=0 if res["ok"] else prev_retries + 1,
            next_retry_at="" if res["verified"] else next_retry,
            confidence=int(res.get("confidence", 0)),
            source_evidence=f"live_probe:{res['verification_status']}",
        )
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Resume-safe incremental company registry enrichment (read-only HTTP).")
    parser.add_argument("--seed", action="store_true", help="Seed registry from existing jobs table first.")
    parser.add_argument("--batch-size", type=int, default=40)
    parser.add_argument("--max-batches", type=int, default=1)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--retry-after-hours", type=int, default=24)
    args = parser.parse_args()

    from config import get_settings
    from db import get_discovery_coverage_stats, init_db

    settings = get_settings()
    init_db(settings.db_path)

    if args.seed:
        from discover import sync_excel_companies_to_registry

        print("SEED_JOBS:", json.dumps(seed_registry_from_existing_jobs(settings.db_path)))
        print("SEED_EXCEL:", json.dumps(sync_excel_companies_to_registry(settings)))

    totals = {"attempted": 0, "verified": 0, "needs_review": 0, "failed": 0, "ats_detected": {}}
    for b in range(max(1, args.max_batches)):
        res = enrich_registry_batch(
            settings.db_path,
            limit=args.batch_size,
            workers=args.workers,
            retry_after_hours=args.retry_after_hours,
        )
        print(f"BATCH {b + 1}:", json.dumps(res))
        for k in ("attempted", "verified", "needs_review", "failed"):
            totals[k] += res[k]
        for ats, cnt in res["ats_detected"].items():
            totals["ats_detected"][ats] = totals["ats_detected"].get(ats, 0) + cnt
        if res["attempted"] == 0:
            break

    print("TOTALS:", json.dumps(totals))
    print("COVERAGE:", json.dumps(get_discovery_coverage_stats(settings.db_path)))


if __name__ == "__main__":
    main()
