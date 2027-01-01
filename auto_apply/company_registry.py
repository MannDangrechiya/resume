from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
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


_ATS_DOMAIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("greenhouse", re.compile(r"(?:^|\.)(?:boards\.|job-boards\.)?greenhouse\.io$", re.IGNORECASE)),
    ("lever", re.compile(r"(?:^|\.)(?:jobs\.)?lever\.co$", re.IGNORECASE)),
    ("ashby", re.compile(r"(?:^|\.)(?:jobs\.)?ashbyhq\.com$", re.IGNORECASE)),
    ("keka", re.compile(r"(?:^|\.)keka\.com$", re.IGNORECASE)),
    ("workday", re.compile(r"(?:^|\.)(?:my)?workday(?:jobs)?\.com$", re.IGNORECASE)),
    ("smartrecruiters", re.compile(r"(?:^|\.)smartrecruiters\.com$", re.IGNORECASE)),
    ("zohorecruit", re.compile(r"(?:zohorecruit\.|jobs\.zoho\.)", re.IGNORECASE)),
    ("freshteam", re.compile(r"(?:^|\.)freshteam\.com$", re.IGNORECASE)),
)

_HTTP_PROBE_ATS_SIGNATURES: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "greenhouse",
        (".gh-job-card", ".gh-job-header", "#grnhse_app", "[data-source='greenhouse']"),
        ("boards.greenhouse.io", "job-boards.greenhouse.io", "greenhouse.io/embed"),
    ),
    (
        "lever",
        (".lever-job-card", ".lever-apply-btn", ".lever-jobs-container", ".posting-apply"),
        ("jobs.lever.co", "api.lever.co/v0/postings"),
    ),
    (
        "keka",
        (".keka-job-card", ".keka-apply-btn", ".keka-career-portal"),
        (".keka.com", "keka.com/careers"),
    ),
    (
        "workday",
        (".workday-job-card", ".workday-apply-btn", "[data-automation-id='jobTitle']"),
        ("myworkdayjobs.com", "workday.com/"),
    ),
    (
        "smartrecruiters",
        (".sr-job-card", ".sr-apply-btn", ".opening-job"),
        ("jobs.smartrecruiters.com", "api.smartrecruiters.com"),
    ),
    (
        "zohorecruit",
        (".zoho-job-card", ".zoho-apply-btn", ".zohorecruit-embed", "#zrecruit_jobs"),
        ("zohorecruit.", "recruit.zoho."),
    ),
    (
        "ashby",
        (".ashby-job-posting-brief-list", "[data-ashby-job-board]"),
        ("jobs.ashbyhq.com", "ashbyhq.com/posting-api"),
    ),
    (
        "freshteam",
        (".freshteam-job-card", ".job-role-list"),
        ("freshteam.com",),
    ),
    (
        "bamboohr",
        (".BambooHR-ATS-board", ".BambooHR-ATS-Jobs-Item"),
        ("bamboohr.com/careers", "bamboohr.com/jobs"),
    ),
    (
        "darwinbox",
        (".darwinbox-jobs", "#db-careers"),
        ("darwinbox.in", "darwinbox.com"),
    ),
    (
        "breezy",
        (".breezy-positions",),
        ("breezy.hr",),
    ),
    (
        "jazzhr",
        ("#resumator-job-list", ".resumator-job"),
        ("applytojob.com", "jazzhr.com"),
    ),
)

_CAREER_FALLBACK_PATHS: tuple[str, ...] = ("/careers", "/jobs", "/open-positions", "/hiring")


def http_probe_ats_provider(
    company_id: int,
    career_url: str,
    *,
    timeout: float = 10.0,
    retries: int = 3,
    client: httpx.Client | None = None,
) -> str:
    """Probe a company's career_url (and common career path fallbacks) via HTTP to detect an ATS.

    Tries `career_url` first with `timeout` (default 10s) and `retries` (default 3). If the initial
    URL returns 404/4xx or is unreachable, falls back to common paths (`/careers`, `/jobs`,
    `/open-positions`, `/hiring`) on the same origin and logs which pattern worked.
    Returns the detected ATS provider name, `'custom'` on 2xx without a known ATS, or `''` on failure.
    """
    target = (career_url or "").strip()
    if not target:
        logger.debug("http_probe_ats_provider(company_id=%d): empty career_url", company_id)
        return ""

    candidate_urls: list[str] = [target]
    origin = _origin_from_url(target)
    if origin.startswith(("http://", "https://")):
        for path in _CAREER_FALLBACK_PATHS:
            alt = f"{origin}{path}"
            if alt.rstrip("/") != target.rstrip("/") and alt not in candidate_urls:
                candidate_urls.append(alt)

    owns_client = client is None
    http = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=timeout, follow_redirects=True)
    resp: httpx.Response | None = None
    matched_url = target
    try:
        for idx, cand_url in enumerate(candidate_urls):
            try:
                cand_resp = fetch_with_retry(http, cand_url, max_retries=max(0, int(retries)), base_delay=0.3, use_cache=False)
            except Exception as exc:
                logger.debug("http_probe_ats_provider(company_id=%d, url=%s) failed: %s", company_id, cand_url, exc)
                continue
            if 200 <= cand_resp.status_code < 300:
                resp = cand_resp
                matched_url = cand_url
                if idx > 0:
                    logger.info(
                        "http_probe_ats_provider(company_id=%d): fallback path %s succeeded (HTTP %d)",
                        company_id,
                        cand_url,
                        cand_resp.status_code,
                    )
                break
            logger.debug(
                "http_probe_ats_provider(company_id=%d, url=%s) HTTP %d",
                company_id,
                cand_url,
                cand_resp.status_code,
            )
    finally:
        if owns_client:
            http.close()

    if resp is None:
        return ""

    final_url = str(resp.url)
    ats_from_final, _ = detect_ats_from_url(final_url)
    if ats_from_final:
        normalized = "zohorecruit" if ats_from_final == "zoho_recruit" else ats_from_final
        logger.debug("http_probe_ats_provider(company_id=%d): redirect matched %s", company_id, normalized)
        return normalized

    html = (resp.text or "")[:200000]
    html_lower = html.lower()

    # Fast URL/iframe/script substring check in HTML before parsing DOM
    for provider, _selectors, url_tokens in _HTTP_PROBE_ATS_SIGNATURES:
        if any(tok in html_lower for tok in url_tokens):
            logger.debug("http_probe_ats_provider(company_id=%d): HTML token matched %s", company_id, provider)
            return provider

    soup = BeautifulSoup(html, "html.parser")
    for provider, selectors, _url_tokens in _HTTP_PROBE_ATS_SIGNATURES:
        for sel in selectors:
            if soup.select_one(sel) is not None:
                logger.debug(
                    "http_probe_ats_provider(company_id=%d): CSS selector %s matched %s",
                    company_id,
                    sel,
                    provider,
                )
                return provider

    for tag in soup.select("a[href], iframe[src], script[src]"):
        raw_ref = (tag.get("href") or tag.get("src") or "").strip()
        if not raw_ref or raw_ref.startswith(("mailto:", "javascript:", "#")):
            continue
        full_ref = urllib.parse.urljoin(final_url, raw_ref)
        a_ats, _ = detect_ats_from_url(full_ref)
        if a_ats:
            normalized = "zohorecruit" if a_ats == "zoho_recruit" else a_ats
            logger.debug("http_probe_ats_provider(company_id=%d): embedded tag matched %s", company_id, normalized)
            return normalized

    logger.debug("http_probe_ats_provider(company_id=%d, url=%s): 2xx with no known ATS -> custom", company_id, target)
    return "custom"


def _detect_ats_from_company_fields(domain: str, official_url: str, career_url: str) -> tuple[str, str]:
    """Detect (ats_provider, ats_slug) from company domain or URLs without network calls."""
    candidates = [u.strip() for u in (career_url, official_url) if u and u.strip()]
    if domain:
        clean_dom = domain.strip().lower().removeprefix("www.")
        candidates.append(f"https://{clean_dom}")

    for cand in candidates:
        ats, slug = detect_ats_from_url(cand)
        if ats:
            return ats, slug
        parsed = urllib.parse.urlparse(cand if "://" in cand else f"https://{cand}")
        host = (parsed.netloc or "").lower().removeprefix("www.")
        if not host:
            continue
        for provider, pattern in _ATS_DOMAIN_PATTERNS:
            if pattern.search(host):
                parts = [p for p in (parsed.path or "").split("/") if p]
                inferred_slug = parts[0] if (parts and provider in {"greenhouse", "lever", "ashby", "smartrecruiters"}) else host.split(".")[0]
                return provider, inferred_slug
    return "", ""


def auto_enrich_companies_without_ats(
    db_path: Path,
    batch_size: int = 500,
    *,
    http_probe: bool = False,
    max_workers: int = 16,
) -> dict[str, int]:
    """Auto-detect ATS providers and infer career URLs for companies missing `ats_provider`.

    Processes rows in bounded batches using keyset pagination to avoid long SQLite locks.
    When `http_probe=True`, concurrently probes career URLs via HTTP to detect embedded ATS
    providers or mark reachable non-ATS pages as `'custom'`.
    Returns a summary dict with `scanned`, `enriched`, `ats_detected`, `career_urls_inferred`,
    `custom`, `failed`, and `errors`.
    """
    summary = {
        "scanned": 0,
        "enriched": 0,
        "ats_detected": 0,
        "career_urls_inferred": 0,
        "custom": 0,
        "failed": 0,
        "errors": 0,
    }
    limit = max(1, int(batch_size))
    workers = max(1, int(max_workers))
    last_id = 0
    now_str = datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S%z")

    while True:
        try:
            with get_conn(db_path) as conn:
                rows = conn.execute(
                    """
                    SELECT id, company_domain, official_url, career_url, ats_provider, ats_slug
                    FROM companies
                    WHERE (ats_provider = '' OR ats_provider IS NULL)
                      AND id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (last_id, limit),
                ).fetchall()
        except sqlite3.Error as exc:
            summary["errors"] += 1
            logger.error("Failed querying companies for auto-enrichment (last_id=%d): %s", last_id, exc)
            break

        if not rows:
            break

        staged: list[dict[str, Any]] = []
        probe_targets: list[tuple[int, str]] = []
        for r in rows:
            summary["scanned"] += 1
            row_id = int(r["id"])
            last_id = row_id
            domain = str(r["company_domain"] or "").strip().lower().removeprefix("www.")
            official_url = str(r["official_url"] or "").strip()
            career_url = str(r["career_url"] or "").strip()
            existing_slug = str(r["ats_slug"] or "").strip()

            detected_ats, detected_slug = _detect_ats_from_company_fields(domain, official_url, career_url)
            new_career_url = career_url
            career_inferred = False
            if not new_career_url and domain:
                new_career_url = f"https://{domain}/careers"
                career_inferred = True

            if detected_ats:
                summary["ats_detected"] += 1
            if career_inferred:
                summary["career_urls_inferred"] += 1

            if http_probe and not detected_ats and new_career_url:
                probe_targets.append((row_id, new_career_url))

            staged.append(
                {
                    "row_id": row_id,
                    "detected_ats": detected_ats,
                    "new_slug": existing_slug or detected_slug,
                    "new_career_url": new_career_url,
                    "career_inferred": career_inferred,
                }
            )

        probed_results: dict[int, str] = {}
        if http_probe and probe_targets:
            limits = httpx.Limits(max_connections=workers, max_keepalive_connections=workers)
            with httpx.Client(
                headers={"User-Agent": USER_AGENT},
                timeout=5.0,
                follow_redirects=True,
                limits=limits,
            ) as client:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    fut_to_id = {
                        pool.submit(http_probe_ats_provider, rid, curl, timeout=5.0, client=client): rid
                        for rid, curl in probe_targets
                    }
                    for fut in as_completed(fut_to_id):
                        rid = fut_to_id[fut]
                        try:
                            probed = fut.result() or ""
                        except Exception as exc:
                            logger.debug("HTTP probe future failed for company_id=%d: %s", rid, exc)
                            probed = ""
                        probed_results[rid] = probed
                        if probed == "custom":
                            summary["custom"] += 1
                        elif probed:
                            summary["ats_detected"] += 1
                        else:
                            summary["failed"] += 1

        updates: list[tuple[str, str, str, str, int]] = []
        for item in staged:
            rid = item["row_id"]
            ats = item["detected_ats"] or probed_results.get(rid, "")
            if not ats and not item["career_inferred"]:
                continue
            updates.append((ats, item["new_slug"], item["new_career_url"], now_str, rid))

        if updates:
            try:
                with get_conn(db_path) as conn:
                    conn.executemany(
                        """
                        UPDATE companies
                        SET ats_provider = CASE WHEN ? != '' THEN ? ELSE ats_provider END,
                            ats_slug = CASE WHEN ats_slug = '' AND ? != '' THEN ? ELSE ats_slug END,
                            career_url = CASE WHEN career_url = '' AND ? != '' THEN ? ELSE career_url END,
                            last_checked_at = ?
                        WHERE id = ?
                        """,
                        [(ats, ats, slug, slug, curl, curl, ts, rid) for ats, slug, curl, ts, rid in updates],
                    )
                summary["enriched"] += len(updates)
            except sqlite3.Error as exc:
                summary["errors"] += 1
                logger.error("Failed updating enriched companies batch (count=%d): %s", len(updates), exc)

        if len(rows) < limit:
            break

    logger.info(
        "auto_enrich_companies_without_ats: scanned=%d enriched=%d ats_detected=%d custom=%d failed=%d career_urls_inferred=%d errors=%d",
        summary["scanned"],
        summary["enriched"],
        summary["ats_detected"],
        summary["custom"],
        summary["failed"],
        summary["career_urls_inferred"],
        summary["errors"],
    )
    return summary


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


SUPPORTED_ATS_PROVIDERS = frozenset({"greenhouse", "lever", "ashby", "smartrecruiters", "keka"})
UNSUPPORTED_MANUAL_ATS = frozenset({"workday", "oracle", "zoho_recruit", "zohorecruit", "freshteam"})


def validate_ats_board_for_company(
    ats_provider: str,
    ats_slug: str,
    *,
    company_name: str = "",
    company_domain: str = "",
) -> tuple[bool, str]:
    """Confirm ATS provider is supported and slug plausibly belongs to the company (never guess slugs)."""
    prov = (ats_provider or "").strip().lower()
    slug = (ats_slug or "").strip().lower()
    if prov in UNSUPPORTED_MANUAL_ATS:
        return False, f"Unsupported ATS ({prov}); manual application only"
    if prov not in SUPPORTED_ATS_PROVIDERS or not slug:
        return False, f"Unsupported or incomplete ATS mapping ({prov}:{slug})"

    slug_norm = re.sub(r"[^a-z0-9]+", "", slug)
    if len(slug_norm) < 2:
        return False, f"ATS slug too short: {slug}"

    if not company_name and not company_domain:
        return True, "Explicitly linked from official career page"

    tokens: set[str] = set()
    if company_name:
        norm_c = normalize_company_name(company_name)
        tokens.update(t for t in norm_c.split() if len(t) >= 3)
        joined_c = re.sub(r"[^a-z0-9]+", "", norm_c)
        if len(joined_c) >= 3:
            tokens.add(joined_c)
    if company_domain:
        dom_root = company_domain.lower().removeprefix("www.").split(".")[0]
        dom_clean = re.sub(r"[^a-z0-9]+", "", dom_root)
        if len(dom_clean) >= 3:
            tokens.add(dom_clean)

    if not tokens:
        return True, "Explicitly linked from official career page"

    if any(tok in slug_norm or slug_norm in tok for tok in tokens):
        return True, f"Validated {prov} board ({slug}) matches company identity"
    return False, f"ATS slug '{slug}' does not plausibly match company '{company_name or company_domain}'"


def probe_company_official_site(
    official_url: str,
    *,
    career_url: str = "",
    company_name: str = "",
    company_domain: str = "",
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
    last_status_code = 0
    reachable = False
    domain = company_domain or extract_domain(official_url)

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
                last_status_code = resp.status_code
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
        ok_ats, ats_reason = validate_ats_board_for_company(
            found_ats,
            found_slug,
            company_name=company_name,
            company_domain=domain,
        )
        if ok_ats:
            return {
                "ok": True,
                "verified": True,
                "verification_status": "VERIFIED",
                "confidence": 90,
                "reason": f"Official career page links to {found_ats} board ({found_slug}); {ats_reason}",
                "career_url": found_career,
                "ats_provider": found_ats,
                "ats_slug": found_slug,
                "has_jsonld_jobposting": has_jsonld,
                "error": "",
                "status_code": 200,
                "retryable": False,
            }
        if found_ats.lower() in UNSUPPORTED_MANUAL_ATS:
            return {
                "ok": True,
                "verified": False,
                "verification_status": "NEEDS_REVIEW",
                "confidence": 45,
                "reason": ats_reason,
                "career_url": found_career,
                "ats_provider": found_ats.lower(),
                "ats_slug": found_slug,
                "has_jsonld_jobposting": has_jsonld,
                "error": "",
                "status_code": 200,
                "retryable": False,
            }
        # Rejected mismatched/unrelated ATS slug -> do not save ATS mapping
        found_ats, found_slug = "", ""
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
            "status_code": 200,
            "retryable": False,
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
            "status_code": 200,
            "retryable": False,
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
            "status_code": 200,
            "retryable": False,
        }
    return {
        "ok": False,
        "verified": False,
        "verification_status": "UNVERIFIED",
        "confidence": 0,
        "reason": f"Official site unreachable (retryable): {last_error[:120]}",
        "career_url": "",
        "ats_provider": "",
        "ats_slug": "",
        "has_jsonld_jobposting": False,
        "error": last_error[:200],
        "status_code": last_status_code,
        "retryable": True,
    }


def enrich_registry_batch(
    db_path: Path,
    *,
    limit: int = 20,
    offset: int = 0,
    retry_after_hours: int = 24,
    include_verified: bool = False,
    workers: int = 1,
    timeout: float = 6.0,
    delay_seconds: float = 0.0,
    min_recheck_hours: int = 0,
    force: bool = False,
    stop_on_block_threshold: int = 3,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Incrementally enrich a paginated, rate-limited batch of companies in the registry (resume-safe)."""
    import time

    companies = get_companies_for_enrichment(
        db_path,
        limit=limit,
        offset=offset,
        include_verified=include_verified,
        min_recheck_hours=min_recheck_hours,
        force=force,
    )
    stats: dict[str, Any] = {
        "attempted": 0,
        "verified": 0,
        "needs_review": 0,
        "failed": 0,
        "reachable_official_sites": 0,
        "plausible_career_pages": 0,
        "validated_ats_boards": 0,
        "unsupported_ats": 0,
        "blocked_count": 0,
        "stopped_early": False,
        "stopped_reason": "",
        "ats_detected": {},
    }
    now_ist = datetime.now(IST)

    def _run_one(c: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        res = probe_company_official_site(
            str(c.get("official_url") or ""),
            career_url=str(c.get("career_url") or ""),
            company_name=str(c.get("name") or ""),
            company_domain=str(c.get("company_domain") or ""),
            client=client,
            timeout=timeout,
        )
        return c, res

    results: list[tuple[dict[str, Any], dict[str, Any]]] = []
    if workers > 1 and client is None and len(companies) > 1 and delay_seconds == 0:
        wave_size = min(workers, len(companies))
        idx = 0
        with ThreadPoolExecutor(max_workers=wave_size) as pool:
            while idx < len(companies):
                if stop_on_block_threshold > 0 and stats["blocked_count"] >= stop_on_block_threshold:
                    stats["stopped_early"] = True
                    stats["stopped_reason"] = f"Stopped early after {stats['blocked_count']} 403/429 responses"
                    break
                wave = companies[idx : idx + wave_size]
                idx += len(wave)
                futs = [pool.submit(_run_one, c) for c in wave]
                for fut in futs:
                    c_row, res = fut.result()
                    results.append((c_row, res))
                    if int(res.get("status_code") or 0) in (403, 429):
                        stats["blocked_count"] += 1
            if not stats["stopped_early"] and stop_on_block_threshold > 0 and stats["blocked_count"] >= stop_on_block_threshold:
                stats["stopped_early"] = True
                stats["stopped_reason"] = f"Stopped early after {stats['blocked_count']} 403/429 responses"
    else:
        for c in companies:
            c_row, res = _run_one(c)
            results.append((c_row, res))
            if int(res.get("status_code") or 0) in (403, 429):
                stats["blocked_count"] += 1
                if stop_on_block_threshold > 0 and stats["blocked_count"] >= stop_on_block_threshold:
                    stats["stopped_early"] = True
                    stats["stopped_reason"] = f"Stopped early after {stats['blocked_count']} 403/429 responses"
                    break

    for c, res in results:
        stats["attempted"] += 1
        prev_retries = int(c.get("retry_count") or 0)
        if res["ok"]:
            stats["reachable_official_sites"] += 1
        if res["career_url"]:
            stats["plausible_career_pages"] += 1
        if res["verified"]:
            stats["verified"] += 1
            if res["ats_provider"] in SUPPORTED_ATS_PROVIDERS:
                stats["validated_ats_boards"] += 1
        elif res["ok"]:
            stats["needs_review"] += 1
            if res["ats_provider"] in UNSUPPORTED_MANUAL_ATS:
                stats["unsupported_ats"] += 1
        else:
            stats["failed"] += 1
        if res["ats_provider"]:
            stats["ats_detected"][res["ats_provider"]] = stats["ats_detected"].get(res["ats_provider"], 0) + 1

        backoff_hours = min(168, max(1, int(retry_after_hours)) * (2 ** min(prev_retries, 4)))
        next_retry = "" if res["verified"] else (now_ist + timedelta(hours=backoff_hours)).strftime("%Y-%m-%dT%H:%M:%S%z")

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
            next_retry_at=next_retry,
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
