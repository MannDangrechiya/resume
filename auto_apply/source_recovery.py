from __future__ import annotations

import logging
import re
import urllib.parse
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from company_discovery import is_rejected_company_url
from db import IST, get_conn, upsert_company, upsert_staged_source
from discovery_providers import (
    AshbyProvider,
    DiscoveredVacancy,
    GreenhouseProvider,
    KekaProvider,
    LeverProvider,
    SmartRecruitersProvider,
    build_http_client,
    classify_fetch_error,
    detect_ats_from_url,
    fetch_with_retry,
)
from email_verifier import is_aggregator_source_url
from job_verifier import is_job_board_url, normalize_company_name

logger = logging.getLogger(__name__)

_CAREER_LINK_RE = re.compile(
    r"\b(career|careers|job|jobs|opening|openings|hiring|join\s*us|join-us|vacanc|talent|work\s*with\s*us)\b",
    re.IGNORECASE,
)
_AUTH_PATH_RE = re.compile(r"/(?:login|signin|sign-in|auth|sso)(?:/|$|\?)", re.IGNORECASE)
_SUPPORTED_ATS = frozenset({"greenhouse", "lever", "ashby", "smartrecruiters", "keka"})


def _same_registrable_domain(host_a: str, host_b: str) -> bool:
    a = (host_a or "").lower().removeprefix("www.").strip(".")
    b = (host_b or "").lower().removeprefix("www.").strip(".")
    if not a or not b:
        return False
    return a == b or a.endswith(f".{b}") or b.endswith(f".{a}")


def _extract_official_links(
    html: str,
    *,
    base_url: str,
    official_domain: str,
    company_name: str,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Extract clearly labelled careers/jobs links and hosted ATS links from an official root page.

    Never guesses URLs, never probes permutations, and never invents vacancies or emails.
    Returns (ats_candidates, career_page_candidates).
    """
    soup = BeautifulSoup(html or "", "html.parser")
    ats_out: list[dict[str, str]] = []
    career_out: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for a in soup.select("a[href]"):
        href = str(a.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "javascript:", "tel:", "#")):
            continue
        full_url = urllib.parse.urljoin(base_url, href).split("#")[0].strip()
        if not full_url.startswith(("http://", "https://")) or full_url in seen_urls:
            continue
        if is_rejected_company_url(full_url) or is_aggregator_source_url(full_url):
            continue

        text = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        parsed = urllib.parse.urlparse(full_url)
        host = (parsed.netloc or "").lower().split(":")[0].removeprefix("www.")
        path = (parsed.path or "").strip()

        ats_p, ats_slug = detect_ats_from_url(full_url)
        if ats_p in _SUPPORTED_ATS and ats_slug:
            seen_urls.add(full_url)
            ats_out.append(
                {
                    "candidate_url": full_url,
                    "ats_provider": ats_p,
                    "ats_slug": ats_slug,
                    "evidence_detail": f"Official root page anchor ({text[:60] or ats_p})",
                }
            )
            continue

        if is_job_board_url(full_url):
            continue
        if not (_CAREER_LINK_RE.search(path) or _CAREER_LINK_RE.search(text)):
            continue
        if not path or path == "/":
            continue

        seen_urls.add(full_url)
        same_dom = _same_registrable_domain(host, official_domain)
        career_out.append(
            {
                "candidate_url": full_url,
                "same_domain": "1" if same_dom else "0",
                "evidence_detail": f"Official root page career link ({text[:60] or path[:60]})",
            }
        )
    return ats_out, career_out


def recover_official_career_source(
    db_path: Path,
    company_row: dict[str, Any],
    *,
    client: httpx.Client | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Safely inspect a single company's official root URL once and stage any explicit career/ATS links.

    Respects next_retry_at backoff, never guesses URLs/slugs, never overwrites company history,
    and never auto-activates staged candidates.
    """
    cid = int(company_row["id"]) if company_row.get("id") is not None else None
    comp_domain = str(company_row.get("company_domain") or "").strip().lower().removeprefix("www.")
    comp_name = str(company_row.get("name") or "").strip()
    official_url = str(company_row.get("official_url") or "").strip()

    now_ist_str = datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S%z")
    next_retry = str(company_row.get("next_retry_at") or "").strip()
    if next_retry and next_retry > now_ist_str:
        return {"status": "SKIPPED_BACKOFF", "company_domain": comp_domain, "staged_ids": []}

    if not official_url.startswith(("http://", "https://")):
        if comp_domain and "." in comp_domain:
            official_url = f"https://{comp_domain}/"
        else:
            return {"status": "REJECTED", "reason": "Missing official_url", "company_domain": comp_domain, "staged_ids": []}

    if is_rejected_company_url(official_url) or is_aggregator_source_url(official_url) or is_job_board_url(official_url):
        return {"status": "REJECTED", "reason": "Directory/aggregator domain", "company_domain": comp_domain, "staged_ids": []}

    owns_client = client is None
    http = client or build_http_client(timeout=timeout)
    staged_ids: list[int] = []
    try:
        try:
            resp = fetch_with_retry(http, official_url, max_retries=0, use_cache=False)
        except Exception as exc:
            cat, _ = classify_fetch_error(exc=exc)
            return {"status": "SOURCE_UNAVAILABLE", "error_category": cat, "company_domain": comp_domain, "staged_ids": []}

        if resp.status_code in (403, 406, 429):
            cat, _ = classify_fetch_error(status_code=resp.status_code)
            sid = upsert_staged_source(
                db_path,
                company_id=cid,
                company_domain=comp_domain,
                company_name=comp_name,
                source_kind="CAREER_PAGE",
                candidate_url=official_url,
                state="BLOCKED",
                evidence_source_url=official_url,
                evidence_detail=f"HTTP {resp.status_code} during official root check",
                error_category=cat,
            )
            return {"status": "BLOCKED", "error_category": cat, "company_domain": comp_domain, "staged_ids": [sid]}

        if resp.status_code in (404, 410):
            cat, _ = classify_fetch_error(status_code=resp.status_code)
            return {"status": "STALE", "error_category": cat, "company_domain": comp_domain, "staged_ids": []}

        if resp.status_code != 200:
            cat, _ = classify_fetch_error(status_code=resp.status_code)
            return {"status": "SOURCE_UNAVAILABLE", "error_category": cat, "company_domain": comp_domain, "staged_ids": []}

        final_url = str(resp.url or official_url)
        final_host = urllib.parse.urlparse(final_url).netloc.lower().split(":")[0].removeprefix("www.")
        if _AUTH_PATH_RE.search(final_url):
            return {"status": "BLOCKED", "error_category": "AUTH_WALL", "company_domain": comp_domain, "staged_ids": []}
        if is_rejected_company_url(final_url) or is_aggregator_source_url(final_url) or is_job_board_url(final_url):
            sid = upsert_staged_source(
                db_path,
                company_id=cid,
                company_domain=comp_domain,
                company_name=comp_name,
                source_kind="CAREER_PAGE",
                candidate_url=final_url,
                state="REJECTED",
                evidence_source_url=official_url,
                evidence_detail="Cross-domain redirect to directory/aggregator",
                error_category="REDIRECT_DIRECTORY",
            )
            return {"status": "REJECTED", "error_category": "REDIRECT_DIRECTORY", "company_domain": comp_domain, "staged_ids": [sid]}

        html = resp.text or ""
        cat_body, _ = classify_fetch_error(status_code=0, body=html)
        if cat_body == "CAPTCHA_OR_BOT_BLOCKED":
            return {"status": "BLOCKED", "error_category": cat_body, "company_domain": comp_domain, "staged_ids": []}

        if not _same_registrable_domain(final_host, comp_domain):
            # Cross-domain redirect requires explicit company identity match; otherwise stage for manual review
            title_txt = BeautifulSoup(html, "html.parser").title.get_text(" ", strip=True) if BeautifulSoup(html, "html.parser").title else ""
            norm_comp = normalize_company_name(comp_name)
            if not norm_comp or norm_comp not in normalize_company_name(title_txt):
                sid = upsert_staged_source(
                    db_path,
                    company_id=cid,
                    company_domain=comp_domain,
                    company_name=comp_name,
                    source_kind="CAREER_PAGE",
                    candidate_url=final_url,
                    state="NEEDS_MANUAL_REVIEW",
                    evidence_source_url=official_url,
                    evidence_detail=f"Cross-domain redirect ({comp_domain} -> {final_host}) without identity confirmation",
                    error_category="CROSS_DOMAIN_REDIRECT",
                )
                return {"status": "NEEDS_MANUAL_REVIEW", "error_category": "CROSS_DOMAIN_REDIRECT", "company_domain": comp_domain, "staged_ids": [sid]}

        ats_cands, career_cands = _extract_official_links(
            html,
            base_url=final_url,
            official_domain=final_host or comp_domain,
            company_name=comp_name,
        )
        for ac in ats_cands[:3]:
            sid = upsert_staged_source(
                db_path,
                company_id=cid,
                company_domain=comp_domain,
                company_name=comp_name,
                source_kind="ATS_BOARD",
                candidate_url=ac["candidate_url"],
                ats_provider=ac["ats_provider"],
                ats_slug=ac["ats_slug"],
                state="CANDIDATE",
                evidence_source_url=final_url,
                evidence_detail=ac["evidence_detail"],
            )
            staged_ids.append(sid)

        for cc in career_cands[:3]:
            st = "CANDIDATE" if cc["same_domain"] == "1" else "NEEDS_MANUAL_REVIEW"
            sid = upsert_staged_source(
                db_path,
                company_id=cid,
                company_domain=comp_domain,
                company_name=comp_name,
                source_kind="CAREER_PAGE",
                candidate_url=cc["candidate_url"],
                state=st,
                evidence_source_url=final_url,
                evidence_detail=cc["evidence_detail"],
            )
            staged_ids.append(sid)

        return {
            "status": "STAGED" if staged_ids else "NO_LINKS_FOUND",
            "company_domain": comp_domain,
            "staged_ids": staged_ids,
        }
    finally:
        if owns_client:
            http.close()


def validate_staged_ats_board(
    db_path: Path,
    staged_row: dict[str, Any],
    *,
    client: httpx.Client | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Validate a staged ATS_BOARD candidate using ownership evidence and live/mocked public ATS feed.

    A board with 0 current Flutter jobs is still VALIDATED_OFFICIAL as a source (0 opportunities).
    Never guesses slugs and never validates a tenant belonging to an unrelated company.
    """
    sid = int(staged_row["id"])
    comp_domain = str(staged_row.get("company_domain") or "").strip().lower().removeprefix("www.")
    comp_name = str(staged_row.get("company_name") or "").strip()
    ats_p = str(staged_row.get("ats_provider") or "").strip().lower()
    slug = str(staged_row.get("ats_slug") or "").strip()
    ev_url = str(staged_row.get("evidence_source_url") or "").strip()
    cand_url = str(staged_row.get("candidate_url") or "").strip()
    now_str = datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S%z")

    def _update(state: str, detail: str, err_cat: str = "") -> dict[str, Any]:
        upsert_staged_source(
            db_path,
            company_id=staged_row.get("company_id"),
            company_domain=comp_domain,
            company_name=comp_name,
            source_kind="ATS_BOARD",
            candidate_url=cand_url,
            ats_provider=ats_p,
            ats_slug=slug,
            state=state,
            evidence_source_url=ev_url,
            evidence_detail=detail,
            error_category=err_cat,
            validated_at=now_str if state == "VALIDATED_OFFICIAL" else "",
        )
        return {"id": sid, "state": state, "detail": detail, "error_category": err_cat}

    if ats_p not in _SUPPORTED_ATS or not slug:
        return _update("REJECTED", "Unsupported ATS provider or missing slug", "UNSUPPORTED_ATS")
    if not ev_url.startswith(("http://", "https://")) or is_aggregator_source_url(ev_url) or is_rejected_company_url(ev_url):
        return _update("REJECTED", "Missing official ownership evidence URL", "MISSING_EVIDENCE")
    if is_aggregator_source_url(cand_url) or is_job_board_url(cand_url):
        return _update("REJECTED", "Candidate URL is a generic job board/directory", "AGGREGATOR_URL")

    owns_client = client is None
    http = client or build_http_client(timeout=timeout)
    try:
        vacs: list[DiscoveredVacancy] = []
        if ats_p in ("greenhouse", "lever", "ashby", "smartrecruiters"):
            url_map = {
                "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
                "lever": f"https://api.lever.co/v0/postings/{slug}?mode=json",
                "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                "smartrecruiters": f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100",
            }
            try:
                resp = fetch_with_retry(http, url_map[ats_p], max_retries=0, use_cache=False)
            except Exception as exc:
                cat, _ = classify_fetch_error(exc=exc)
                return _update("STALE", f"ATS fetch failed: {exc}", cat)
            if resp.status_code in (403, 406, 429):
                cat, _ = classify_fetch_error(status_code=resp.status_code)
                return _update("BLOCKED", f"ATS returned HTTP {resp.status_code}", cat)
            if resp.status_code in (404, 410):
                return _update("STALE", f"ATS board not found (HTTP {resp.status_code})", f"HTTP_{resp.status_code}")
            if resp.status_code != 200:
                return _update("STALE", f"ATS returned HTTP {resp.status_code}", f"HTTP_{resp.status_code}")
            payload = resp.json()
            if ats_p == "greenhouse":
                vacs = GreenhouseProvider.parse_response(payload, slug=slug, company="")
            elif ats_p == "lever":
                vacs = LeverProvider.parse_response(payload, slug=slug, company="")
            elif ats_p == "ashby":
                vacs = AshbyProvider.parse_response(payload, slug=slug, company="")
            else:
                vacs = SmartRecruitersProvider.parse_response(payload, slug=slug, company="")
        else:
            k_prov = KekaProvider([{"slug": slug, "company": ""}])
            vacs, st = k_prov.discover(client=http)
            if st.errors and not vacs:
                return _update("STALE", st.errors[0], st.error_category or "KEKA_FETCH_ERROR")

        # Verify tenant/company ownership: slug or returned listings must match registry company
        norm_comp = normalize_company_name(comp_name)
        norm_slug = normalize_company_name(slug)
        dom_root = comp_domain.split(".")[0] if comp_domain else ""
        slug_matches_company = bool(
            (norm_comp and norm_slug and (norm_comp in norm_slug or norm_slug in norm_comp or SequenceMatcher(None, norm_comp, norm_slug).ratio() >= 0.80))
            or (dom_root and dom_root in slug.lower())
        )
        if not slug_matches_company:
            # Check returned listings for company/domain ownership
            listing_match = any(
                (norm_comp and norm_comp in normalize_company_name(v.company))
                or (comp_domain and comp_domain in (v.listing_url + " " + v.application_url).lower())
                for v in vacs
            )
            if not listing_match:
                return _update(
                    "REJECTED",
                    f"ATS board slug '{slug}' does not match registry company '{comp_name}'",
                    "TENANT_MISMATCH",
                )

        return _update(
            "VALIDATED_OFFICIAL",
            f"Validated {ats_p}:{slug} from official source {ev_url} (current_listings={len(vacs)})",
        )
    except Exception as exc:
        return _update("NEEDS_MANUAL_REVIEW", f"ATS validation error: {exc}", type(exc).__name__)
    finally:
        if owns_client:
            http.close()


def _record_company_recovery_cooldown(
    db_path: Path,
    company_domain: str,
    *,
    status: str,
    error_category: str,
    prev_retry_count: int = 0,
) -> None:
    """Persist bounded recovery cooldown on `companies` without erasing history or success timestamps."""
    from datetime import timedelta

    dom = (company_domain or "").strip().lower().removeprefix("www.")
    if not dom:
        return
    now_ist = datetime.now(IST)
    if status == "BLOCKED":
        hours = min(336, 48 * (2 ** min(prev_retry_count, 3)))
    elif status in ("STALE", "REJECTED"):
        hours = min(720, 168 * (2 ** min(prev_retry_count, 2)))
    elif status == "SOURCE_UNAVAILABLE":
        hours = min(168, 6 * (2 ** min(prev_retry_count, 4)))
    else:
        hours = 24
    next_retry = (now_ist + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S%z")
    upsert_company(
        db_path,
        company_domain=dom,
        last_error=f"source_recovery:{error_category or status}" if status != "STAGED" else "",
        last_error_category=error_category if status != "STAGED" else "",
        retry_count=(prev_retry_count + 1) if status in ("BLOCKED", "STALE", "SOURCE_UNAVAILABLE") else prev_retry_count,
        next_retry_at=next_retry,
    )


def activate_validated_source(
    db_path: Path,
    staged_id: int,
) -> dict[str, Any]:
    """Idempotently activate ONLY a VALIDATED_OFFICIAL staged source into `companies`.

    CANDIDATE, BLOCKED, REJECTED, STALE, and NEEDS_MANUAL_REVIEW are strictly refused.
    Preserves previous company URLs/history and never creates a vacancy.
    """
    with get_conn(db_path) as conn:
        srow = conn.execute("SELECT * FROM staged_sources WHERE id = ?", (int(staged_id),)).fetchone()
        if srow is None:
            return {"activated": False, "reason": f"staged_source #{staged_id} not found"}
        s = dict(srow)

    state = str(s.get("state") or "")
    if state != "VALIDATED_OFFICIAL":
        return {"activated": False, "reason": f"Refused: state is {state}, expected VALIDATED_OFFICIAL"}

    ev_url = str(s.get("evidence_source_url") or "").strip()
    cand_url = str(s.get("candidate_url") or "").strip()
    dom = str(s.get("company_domain") or "").strip().lower().removeprefix("www.")
    kind = str(s.get("source_kind") or "").strip().upper()
    ats_p = str(s.get("ats_provider") or "").strip().lower()
    ats_slug = str(s.get("ats_slug") or "").strip()

    if not dom or not ev_url.startswith(("http://", "https://")) or is_aggregator_source_url(ev_url) or is_rejected_company_url(ev_url):
        return {"activated": False, "reason": "Missing or invalid official ownership evidence_source_url"}
    if not cand_url.startswith(("http://", "https://")) or is_aggregator_source_url(cand_url) or is_job_board_url(cand_url):
        return {"activated": False, "reason": "Invalid or aggregator candidate_url"}
    if kind == "ATS_BOARD" and (ats_p not in _SUPPORTED_ATS or not ats_slug):
        return {"activated": False, "reason": "ATS_BOARD missing supported ats_provider or ats_slug"}

    with get_conn(db_path) as conn:
        crow = conn.execute("SELECT id, career_url, ats_provider, ats_slug FROM companies WHERE LOWER(company_domain) = ?", (dom,)).fetchone()
        prev_desc = (
            f"prev_career={crow['career_url']}; prev_ats={crow['ats_provider']}:{crow['ats_slug']}"
            if crow is not None
            else "new_company"
        )
        now_str = datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S%z")
        if kind == "ATS_BOARD":
            upsert_company(
                db_path,
                company_domain=dom,
                name=str(s.get("company_name") or ""),
                ats_provider=ats_p,
                ats_slug=ats_slug,
                career_url=cand_url,
                verified=True,
                verification_status="VERIFIED",
                verification_reason=f"Activated from staged_source #{staged_id} ({ev_url})",
                source_evidence=f"staged_source:{staged_id}|{prev_desc}",
                last_success_at=now_str,
                last_error="",
                last_error_category="",
                retry_count=0,
                next_retry_at="",
            )
        else:
            upsert_company(
                db_path,
                company_domain=dom,
                name=str(s.get("company_name") or ""),
                career_url=cand_url,
                verified=True,
                verification_status="VERIFIED",
                verification_reason=f"Activated from staged_source #{staged_id} ({ev_url})",
                source_evidence=f"staged_source:{staged_id}|{prev_desc}",
                last_success_at=now_str,
                last_error="",
                last_error_category="",
                retry_count=0,
                next_retry_at="",
            )
    return {"activated": True, "staged_id": int(staged_id), "company_domain": dom, "source_kind": kind, "ats_provider": ats_p, "ats_slug": ats_slug}


def run_staged_source_recovery(
    db_path: Path,
    *,
    max_companies: int = 8,
    max_ats_validations: int = 6,
    stop_on_block_threshold: int = 3,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Bounded, fairly ordered recovery pass over eligible existing companies.

    Includes unknown_unscanned companies (even with inferred career_url), 404 rows, and blank
    career_url rows; orders non-MNC/mid-sized companies fairly; excludes previously staged
    BLOCKED/REJECTED domains; and tracks source_attempts separately from actual HTTP requests.
    """
    now_ist_str = datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S%z")
    with get_conn(db_path) as conn:
        tbl = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='staged_sources'").fetchone()
        staged_filter = (
            """
            AND NOT EXISTS (
                SELECT 1 FROM staged_sources s
                WHERE LOWER(s.company_domain) = LOWER(companies.company_domain)
                  AND s.state IN ('BLOCKED', 'REJECTED')
            )
            """
            if tbl is not None
            else ""
        )
        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT * FROM companies
                WHERE (
                    COALESCE(last_error_category, '') LIKE '%404%'
                    OR COALESCE(career_url, '') = ''
                    OR (
                        COALESCE(ats_provider, '') IN ('', 'custom')
                        AND COALESCE(last_error_category, '') = ''
                        AND COALESCE(last_success_at, '') = ''
                        AND COALESCE(verification_status, 'UNVERIFIED') IN ('UNVERIFIED', 'NEEDS_REVIEW')
                    )
                )
                  AND (COALESCE(next_retry_at, '') = '' OR next_retry_at <= ?)
                  {staged_filter}
                ORDER BY COALESCE(is_mnc, 0) ASC, COALESCE(last_checked_at, '') ASC, COALESCE(retry_count, 0) ASC, id ASC
                LIMIT ?
                """,
                (now_ist_str, max(20, int(max_companies) * 4)),
            ).fetchall()
        ]

    http_requests_count = 0
    owns_client = client is None
    if owns_client:
        def _count_req(_req: httpx.Request) -> None:
            nonlocal http_requests_count
            http_requests_count += 1

        http = httpx.Client(
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"},
            timeout=10.0,
            follow_redirects=True,
            event_hooks={"request": [_count_req]},
        )
    else:
        http = client

    summary: dict[str, Any] = {
        "source_attempts": 0,
        "attempted": 0,
        "actual_http_requests": None if not owns_client else 0,
        "staged": 0,
        "ats_validated": 0,
        "ats_validation_attempts": 0,
        "blocked": 0,
        "rejected": 0,
        "stale": 0,
        "needs_manual_review": 0,
        "stopped_early": False,
        "stop_reason": "",
    }
    try:
        for row in rows:
            if summary["source_attempts"] >= max_companies:
                break
            if stop_on_block_threshold > 0 and summary["blocked"] >= stop_on_block_threshold:
                summary["stopped_early"] = True
                summary["stop_reason"] = "BLOCK_THRESHOLD_REACHED"
                break
            dom = str(row.get("company_domain") or "").strip().lower()
            off = str(row.get("official_url") or "").strip()
            if not off.startswith(("http://", "https://")) and (not dom or "." not in dom):
                continue
            if is_rejected_company_url(off or f"https://{dom}") or is_aggregator_source_url(off or f"https://{dom}") or is_job_board_url(off or f"https://{dom}"):
                continue

            res = recover_official_career_source(db_path, row, client=http)
            if res["status"] == "SKIPPED_BACKOFF":
                continue

            summary["source_attempts"] += 1
            summary["attempted"] += 1
            _record_company_recovery_cooldown(
                db_path,
                dom,
                status=res["status"],
                error_category=str(res.get("error_category") or ""),
                prev_retry_count=int(row.get("retry_count") or 0),
            )
            if res["status"] == "STAGED":
                summary["staged"] += len(res.get("staged_ids") or [])
            elif res["status"] == "BLOCKED":
                summary["blocked"] += 1
                if res.get("error_category") == "CAPTCHA_OR_BOT_BLOCKED":
                    summary["stopped_early"] = True
                    summary["stop_reason"] = "CAPTCHA_DETECTED"
                    break
            elif res["status"] == "REJECTED":
                summary["rejected"] += 1
            elif res["status"] == "STALE":
                summary["stale"] += 1
            elif res["status"] == "NEEDS_MANUAL_REVIEW":
                summary["needs_manual_review"] += 1

        if not summary["stopped_early"] and max_ats_validations > 0:
            with get_conn(db_path) as conn:
                ats_cands = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM staged_sources WHERE source_kind = 'ATS_BOARD' AND state = 'CANDIDATE' ORDER BY id ASC LIMIT ?",
                        (int(max_ats_validations),),
                    ).fetchall()
                ]
            for ac in ats_cands:
                summary["ats_validation_attempts"] += 1
                vres = validate_staged_ats_board(db_path, ac, client=http)
                if vres["state"] == "VALIDATED_OFFICIAL":
                    summary["ats_validated"] += 1
    finally:
        if owns_client:
            http.close()
            summary["actual_http_requests"] = http_requests_count
    return summary
