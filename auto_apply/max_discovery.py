from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from agents.executor_agent import ExecutorAgent
from agents.qa_agent import QAAgent
from agents.tailor_agent import TailorAgent
from company_discovery import is_rejected_company_url
from config import DISCOVERY_CONFIG, EXCLUDED_COMPANIES, Settings
from db import (
    IST,
    get_conn,
    init_db,
    is_low_value_listing,
    update_job,
)
from discover import (
    _persist_career_site_backoff,
    classify_role_family,
    is_non_application_url,
    is_senior_role,
    record_provider_telemetry,
)
from discovery_providers import (
    AshbyProvider,
    DiscoveredVacancy,
    GreenhouseProvider,
    KekaProvider,
    LeverProvider,
    OfficialCareerPageProvider,
    ProviderStats,
    SmartRecruitersProvider,
    detect_ats_from_url,
)
from email_verifier import (
    CLASS_VERIFIED_RECRUITING,
    is_aggregator_source_url,
    verify_email,
)
from job_verifier import (
    GENERIC_CAREER_PATHS,
    Deduplicator,
    classify_location_and_tier,
    evaluate_location_eligibility,
    extract_domain,
    extract_experience_requirement,
    is_job_board_url,
    normalize_company_name,
    normalize_url,
    score_vacancy,
    verify_vacancy,
)
from tailor import build_verified_application_answers, generate_cover_letter_pdf, generate_cover_letter_text

logger = logging.getLogger(__name__)

_ATS_PROVIDERS: tuple[str, ...] = ("greenhouse", "lever", "ashby", "smartrecruiters", "keka")
_UNSUPPORTED_FORM_ATS = frozenset({"workday", "oracle"})


def _is_ineligible_career_source(company_domain: str, career_url: str, official_url: str) -> bool:
    """Return True if a company record points to a directory, aggregator, listicle, or non-URL."""
    target = (career_url or official_url or "").strip()
    if not target.startswith(("http://", "https://")):
        return True
    if is_rejected_company_url(target) or is_aggregator_source_url(target) or is_job_board_url(target):
        return True
    dom_url = f"https://{company_domain.strip().lower()}" if company_domain and "." in company_domain else ""
    if dom_url and (is_aggregator_source_url(dom_url) or is_job_board_url(dom_url)):
        return True
    return False


def _is_generic_path_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return True
    import urllib.parse

    try:
        path = (urllib.parse.urlparse(url).path or "").rstrip("/").lower()
    except ValueError:
        return True
    return path in GENERIC_CAREER_PATHS


def _evaluate_channel_qualification(
    db_path: Path,
    vac: DiscoveredVacancy,
    *,
    is_official_source: bool,
) -> dict[str, Any]:
    """Determine genuine application channel without inventing emails or relaxing provenance."""
    apply_url = (vac.application_url or vac.listing_url or "").strip()
    ats_p = (vac.ats_provider or "").strip().lower()
    if not ats_p and apply_url:
        ats_p, _ = detect_ats_from_url(apply_url)

    # 1. Check Email Channel (only when visibly published with Phase 1 structured provenance)
    has_qualified_email = False
    if vac.hr_email:
        email_src = (vac.listing_url or vac.career_page_url or vac.official_company_url or "").strip()
        ver = verify_email(
            vac.hr_email,
            source_url=email_src,
            evidence=vac.source_evidence,
            db_path=db_path,
            check_mx=True,
            manual_verified=False,
        )
        if ver.classification == CLASS_VERIFIED_RECRUITING and ver.send_allowed:
            has_qualified_email = True

    # 2. Check Form Channel (official specific vacancy/application URL, not generic/aggregator)
    is_valid_form_url = (
        apply_url.startswith(("http://", "https://"))
        and is_non_application_url(apply_url) is None
        and not is_aggregator_source_url(apply_url)
        and not is_job_board_url(apply_url)
        and not _is_generic_path_url(apply_url)
        and (is_official_source or ats_p in _ATS_PROVIDERS)
    )
    is_unsupported_portal = ats_p in _UNSUPPORTED_FORM_ATS

    if has_qualified_email:
        return {
            "qualified": True,
            "channel": "EMAIL",
            "execution_supported": True,
            "unsupported_reason": "",
        }
    if is_valid_form_url and not is_unsupported_portal:
        return {
            "qualified": True,
            "channel": "FORM",
            "execution_supported": True,
            "unsupported_reason": "",
        }
    if is_valid_form_url and is_unsupported_portal:
        return {
            "qualified": False,
            "channel": "UNSUPPORTED_FORM",
            "execution_supported": False,
            "unsupported_reason": f"Unsupported ATS portal ({ats_p})",
        }
    return {
        "qualified": False,
        "channel": "NONE",
        "execution_supported": False,
        "unsupported_reason": "No verified official form URL or structured published recruiting email",
    }


def _select_next_ats_boards(
    db_path: Path,
    *,
    attempted_boards: set[tuple[str, str]],
    limit: int,
) -> dict[str, list[dict[str, str]]]:
    boards: dict[str, list[dict[str, str]]] = {p: [] for p in _ATS_PROVIDERS}
    if limit <= 0:
        return boards
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM companies
            WHERE LOWER(COALESCE(ats_provider, '')) IN ('greenhouse', 'lever', 'ashby', 'smartrecruiters', 'keka')
              AND TRIM(COALESCE(ats_slug, '')) != ''
            ORDER BY COALESCE(last_checked_at, '') ASC, id ASC
            """
        ).fetchall()
    selected = 0
    for r in rows:
        if selected >= limit:
            break
        comp_low = str(r["name"] or "").lower()
        if any(ex in comp_low for ex in EXCLUDED_COMPANIES):
            continue
        p = str(r["ats_provider"] or "").strip().lower()
        slug = str(r["ats_slug"] or "").strip()
        if (p, slug) in attempted_boards:
            continue
        boards[p].append(
            {
                "slug": slug,
                "company": str(r["name"] or ""),
                "official_url": str(r["official_url"] or ""),
                "career_url": str(r["career_url"] or ""),
                "company_size": str(r["company_size"] or "UNKNOWN"),
                "is_mnc": bool(r["is_mnc"]),
            }
        )
        attempted_boards.add((p, slug))
        selected += 1
    return boards


def _select_next_career_sites(
    db_path: Path,
    *,
    attempted_domains: set[str],
    limit: int,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], int, int]:
    """Select eligible, non-backed-off, non-directory career sites fairly.

    Returns (sites, meta_by_domain, skipped_directory_count, backed_off_count).
    """
    if limit <= 0:
        return [], {}, 0, 0
    now_ist_str = datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S%z")
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM companies
            WHERE LOWER(COALESCE(ats_provider, '')) NOT IN ('greenhouse', 'lever', 'ashby', 'smartrecruiters', 'keka', 'workday', 'oracle')
              AND TRIM(COALESCE(career_url, '')) != ''
            ORDER BY
                CASE WHEN COALESCE(last_success_at, '') != '' THEN 0 ELSE 1 END ASC,
                CASE
                    WHEN LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, ''))
                         LIKE '%ahmedabad%'
                      OR LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, ''))
                         LIKE '%gandhinagar%'
                      OR LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, ''))
                         LIKE '%gift%'
                      OR LOWER(COALESCE(city, '') || ' ' || COALESCE(location, '') || ' ' || COALESCE(name, ''))
                         LIKE '%gujarat%'
                    THEN 0 ELSE 1
                END ASC,
                COALESCE(retry_count, 0) ASC,
                COALESCE(last_checked_at, '') ASC,
                id ASC
            """
        ).fetchall()

    sites: list[dict[str, Any]] = []
    meta: dict[str, dict[str, Any]] = {}
    skipped_dirs = 0
    backed_off = 0

    for r in rows:
        comp_low = str(r["name"] or "").lower()
        if any(ex in comp_low for ex in EXCLUDED_COMPANIES):
            continue
        dom = str(r["company_domain"] or "").strip().lower().removeprefix("www.")
        career_url = str(r["career_url"] or "").strip()
        official_url = str(r["official_url"] or "").strip()
        if _is_ineligible_career_source(dom, career_url, official_url):
            skipped_dirs += 1
            continue
        if dom and dom in attempted_domains:
            continue
        next_retry = str(r["next_retry_at"] or "").strip()
        if next_retry and next_retry > now_ist_str:
            backed_off += 1
            continue
        entry = {
            "id": int(r["id"]),
            "company": str(r["name"] or ""),
            "company_domain": dom,
            "official_url": official_url,
            "career_url": career_url,
            "company_size": str(r["company_size"] or "UNKNOWN"),
            "is_mnc": bool(r["is_mnc"]),
            "retry_count": int(r["retry_count"] or 0),
        }
        sites.append(entry)
        if dom:
            attempted_domains.add(dom)
            meta[dom] = entry
        if len(sites) >= limit:
            break
    return sites, meta, skipped_dirs, backed_off


def _prepare_qualified_batch(
    settings: Settings,
    job_ids: list[int],
    *,
    tailor: TailorAgent,
    qa: QAAgent,
    executor: ExecutorAgent,
) -> dict[str, Any]:
    """Incrementally prepare newly qualified jobs into PENDING approval_requests (never executes)."""
    stats = {"attempted": 0, "prepared": 0, "manual_review": 0, "qa_rejected": 0, "skipped": 0, "errors": 0}
    if not job_ids:
        return stats
    with get_conn(settings.db_path) as conn:
        placeholders = ",".join("?" for _ in job_ids)
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM jobs WHERE id IN ({placeholders}) AND status = 'DISCOVERED' ORDER BY id ASC",
                tuple(job_ids),
            ).fetchall()
        ]
    for job in rows:
        jid = int(job["id"])
        target_url = str(job.get("application_url") or job.get("url") or "")
        hr_email = str(job.get("hr_email") or "")
        stats["attempted"] += 1
        try:
            draft = tailor.draft(
                company=str(job.get("company") or ""),
                role=str(job.get("role") or ""),
                job_url=target_url,
                job_snippet=str(job.get("jd_text") or ""),
                job_id=jid,
            )
            if not draft.should_apply or draft.match_score < 5:
                update_job(
                    settings.db_path,
                    jid,
                    status="SKIPPED",
                    match_score=draft.match_score,
                    tailor_score=draft.match_score,
                    error=draft.skip_reason or "Low match score",
                )
                stats["skipped"] += 1
                continue

            qa_res = qa.review(
                url=target_url,
                company=str(job.get("company") or ""),
                hr_email=hr_email,
                draft=draft,
                resume_text=tailor.resume_text,
                role=str(job.get("role") or ""),
                job_location=str(job.get("job_location") or ""),
                ats_provider=str(job.get("ats_provider") or ""),
                ats_job_id=str(job.get("ats_job_id") or ""),
                email_evidence=str(job.get("email_evidence") or ""),
                email_source_url=str(job.get("email_source_url") or ""),
                manual_verified=(str(job.get("email_confidence") or "") == "MANUAL_VERIFIED"),
            )
            if not qa_res.approved:
                notes = "; ".join(qa_res.errors)
                if qa_res.manual_review:
                    update_job(
                        settings.db_path,
                        jid,
                        status="MANUAL_REVIEW",
                        match_score=draft.match_score,
                        tailor_score=draft.match_score,
                        qa_notes=notes,
                        error=notes,
                    )
                    stats["manual_review"] += 1
                else:
                    update_job(
                        settings.db_path,
                        jid,
                        status="QA_REJECTED",
                        match_score=draft.match_score,
                        tailor_score=draft.match_score,
                        qa_notes=notes,
                    )
                    stats["qa_rejected"] += 1
                continue

            cover_txt = generate_cover_letter_text(
                settings, company=str(job.get("company") or ""), role=str(job.get("role") or ""), draft=draft
            )
            cover_pdf = generate_cover_letter_pdf(
                cover_txt, settings.exports_dir / "cover_letters" / f"job_{jid}.pdf"
            )
            answers_payload = dict(build_verified_application_answers(settings))
            answers_json = json.dumps(answers_payload, sort_keys=True)
            prepared_ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
            update_job(
                settings.db_path,
                jid,
                status="QA_APPROVED",
                match_score=draft.match_score,
                tailor_score=draft.match_score,
                qa_notes="QA passed",
                cover_letter_text=cover_txt,
                cover_letter_pdf_path=str(cover_pdf),
                resume_path=str(settings.resume_pdf_path),
                application_answers_json=answers_json,
                prepared_at=prepared_ts,
            )
            st = executor.execute(
                job_id=jid,
                url=target_url,
                hr_email=hr_email,
                draft=draft,
                dry_run=False,
                prepare_only=True,
                cover_letter=cover_txt,
                answers_json=answers_json,
            )
            if st == "AWAITING_APPROVAL":
                stats["prepared"] += 1
            elif st == "MANUAL_REVIEW":
                stats["manual_review"] += 1
            else:
                stats["skipped"] += 1
        except Exception as exc:
            logger.warning("Incremental preparation failed for job_id=%s: %s", jid, exc)
            stats["errors"] += 1
    return stats


def run_max_discovery(
    settings: Settings,
    *,
    target_new_qualified: int,
    max_cycles: int = 5,
    max_runtime_minutes: float = 10.0,
    max_total_requests: int = 80,
    ats_boards_per_cycle: int = 10,
    career_sites_per_cycle: int = 8,
    max_total_career_sites: int = 40,
    workers: int = 2,
    stop_on_block_threshold: int = 3,
    prepare_incremental: bool = False,
    prepare_batch_size: int = 5,
    providers_override: list | None = None,
) -> dict[str, Any]:
    """Bounded target-oriented discovery controller.

    Searches eligible healthy ATS feeds and official career pages within explicit budgets
    until `target_new_qualified` new unique qualified vacancies are found or a truthful
    stopping condition is reached. Never lowers filters, invents emails, or sends outreach.
    """
    target_n = int(target_new_qualified)
    if target_n <= 0:
        raise ValueError("target_new_qualified must be a positive integer (>= 1).")

    init_db(settings.db_path)
    t0 = time.monotonic()
    run_id = datetime.now(IST).strftime("max_%Y%m%dT%H%M%S")
    max_sec = max(1.0, float(max_runtime_minutes) * 60.0)
    max_reqs = max(1, int(max_total_requests))
    max_cyc = max(1, int(max_cycles))

    dedup = Deduplicator(settings.db_path)
    qa_checker = QAAgent(settings)
    tailor_agent = TailorAgent(settings) if prepare_incremental else None
    executor_agent = ExecutorAgent(settings) if prepare_incremental else None

    attempted_boards: set[tuple[str, str]] = set()
    attempted_domains: set[str] = set()
    seen_run_canonical_ids: set[int] = set()
    career_sites_scanned_total = 0
    requests_attempted = 0
    cycles_completed = 0
    blocked_sources = 0
    error_sources = 0
    skipped_directory_sources = 0
    backed_off_sources = 0
    stop_reason = ""

    totals: dict[str, Any] = {
        "raw_listings_fetched": 0,
        "canonical_unique_before_filters": 0,
        "canonical_unique_listings": 0,
        "relevant_active_unique": 0,
        "channel_qualified_unique": 0,
        "new_qualified_count": 0,
        "newly_inserted_jobs": 0,
        "updated_jobs": 0,
        "official_form_vacancies": 0,
        "published_email_vacancies": 0,
        "execution_supported_vacancies": 0,
        "manual_review_unsupported_channel": 0,
        "existing_duplicates": 0,
        "cross_provider_duplicates": 0,
        "applied_duplicates_excluded": 0,
        "filtered_irrelevant_or_closed": 0,
        "preparation_ready_vacancies": 0,
        "prepared_approval_requested": 0,
        "preparation_manual_review": 0,
        "preparation_errors": 0,
    }
    per_provider: dict[str, dict[str, int]] = {}
    newly_qualified_job_ids: list[int] = []
    pending_prep_ids: list[int] = []
    override_consumed = False

    def _prov_bucket(name: str) -> dict[str, int]:
        return per_provider.setdefault(
            name,
            {
                "attempts": 0,
                "raw": 0,
                "unique": 0,
                "relevant_active": 0,
                "channel_qualified": 0,
                "inserted": 0,
                "duplicates": 0,
                "errors": 0,
            },
        )

    try:
        while True:
            if totals["new_qualified_count"] >= target_n:
                stop_reason = "TARGET_REACHED"
                break
            if cycles_completed >= max_cyc:
                stop_reason = "MAX_CYCLES_REACHED"
                break
            if (time.monotonic() - t0) >= max_sec:
                stop_reason = "TIME_BUDGET_EXHAUSTED"
                break
            if requests_attempted >= max_reqs:
                stop_reason = "REQUEST_BUDGET_EXHAUSTED"
                break
            if stop_on_block_threshold > 0 and blocked_sources >= stop_on_block_threshold:
                stop_reason = "BLOCK_THRESHOLD_REACHED"
                break

            cycle_providers: list[tuple[Any, dict[str, dict[str, Any]]]] = []
            if providers_override is not None:
                if override_consumed:
                    stop_reason = "SOURCE_EXHAUSTED"
                    break
                override_consumed = True
                for prov in providers_override:
                    cycle_providers.append((prov, {}))
            else:
                rem_reqs = max_reqs - requests_attempted
                ats_boards = _select_next_ats_boards(
                    settings.db_path,
                    attempted_boards=attempted_boards,
                    limit=min(ats_boards_per_cycle, rem_reqs),
                )
                ats_count = sum(len(v) for v in ats_boards.values())
                if ats_boards["greenhouse"]:
                    cycle_providers.append((GreenhouseProvider(ats_boards["greenhouse"]), {}))
                if ats_boards["lever"]:
                    cycle_providers.append((LeverProvider(ats_boards["lever"]), {}))
                if ats_boards["ashby"]:
                    cycle_providers.append((AshbyProvider(ats_boards["ashby"]), {}))
                if ats_boards["smartrecruiters"]:
                    cycle_providers.append((SmartRecruitersProvider(ats_boards["smartrecruiters"]), {}))
                if ats_boards["keka"]:
                    cycle_providers.append((KekaProvider(ats_boards["keka"]), {}))
                if cycles_completed == 0 and rem_reqs - ats_count >= 2:
                    try:
                        from remoteok_provider import RemoteOKProvider
                        from remotive_provider import RemotiveProvider

                        cycle_providers.append((RemotiveProvider(), {}))
                        cycle_providers.append((RemoteOKProvider(), {}))
                    except Exception as exc:
                        logger.debug("Remote expansion providers unavailable in max_discovery: %s", exc)

                rem_career_budget = max(0, min(career_sites_per_cycle, max_total_career_sites - career_sites_scanned_total, rem_reqs - ats_count))
                c_sites, c_meta, sk_dirs, b_off = _select_next_career_sites(
                    settings.db_path,
                    attempted_domains=attempted_domains,
                    limit=rem_career_budget,
                )
                skipped_directory_sources += sk_dirs
                backed_off_sources += b_off
                if c_sites:
                    cycle_providers.append(
                        (
                            OfficialCareerPageProvider(
                                c_sites,
                                max_workers=max(1, min(workers, len(c_sites))),
                                stop_on_block_threshold=max(1, stop_on_block_threshold - blocked_sources)
                                if stop_on_block_threshold > 0
                                else 0,
                            ),
                            c_meta,
                        )
                    )

            if not cycle_providers:
                stop_reason = "SOURCE_EXHAUSTED"
                break

            cycles_completed += 1
            for prov, c_meta in cycle_providers:
                if totals["new_qualified_count"] >= target_n:
                    break
                if (time.monotonic() - t0) >= max_sec:
                    stop_reason = "TIME_BUDGET_EXHAUSTED"
                    break
                if requests_attempted >= max_reqs:
                    stop_reason = "REQUEST_BUDGET_EXHAUSTED"
                    break

                pt0 = time.monotonic()
                pb = _prov_bucket(prov.name)
                try:
                    p_vacs, p_stats = prov.discover()
                except Exception as exc:
                    logger.warning("MAX discovery provider %s failed (isolated): %s", prov.name, exc)
                    p_vacs = []
                    p_stats = ProviderStats(
                        provider=prov.name,
                        errors=[str(exc)],
                        outcome="ERROR",
                        error_category=type(exc).__name__,
                    )

                scanned_n = max(1 if p_vacs or p_stats.errors else 0, int(p_stats.companies_scanned or 0))
                requests_attempted += scanned_n
                pb["attempts"] += scanned_n
                pb["raw"] += len(p_vacs)
                pb["errors"] += len(p_stats.errors)
                totals["raw_listings_fetched"] += len(p_vacs)

                if prov.name == "official_career_page":
                    career_sites_scanned_total += int(p_stats.companies_scanned or 0)
                    if getattr(p_stats, "site_outcomes", None):
                        _persist_career_site_backoff(settings.db_path, p_stats.site_outcomes, c_meta)
                        for so in p_stats.site_outcomes:
                            if not so.get("ok"):
                                cat = str(so.get("error_category") or "")
                                if "BLOCK" in cat or "RATE_LIMITED" in cat or "CAPTCHA" in cat:
                                    blocked_sources += 1
                                else:
                                    error_sources += 1
                elif p_stats.outcome in ("BLOCKED", "RATE_LIMITED"):
                    blocked_sources += 1
                elif p_stats.errors and not p_vacs:
                    error_sources += 1

                from db import upsert_company, upsert_verified_vacancy

                prov_summary = {
                    "processed": 0,
                    "inserted": 0,
                    "updated": 0,
                    "existing_active": 0,
                    "duplicates": 0,
                    "verified_active": 0,
                    "verified_closed": 0,
                    "needs_review": 0,
                    "high_match": 0,
                    "flutter_verified": 0,
                    "fresher_count": 0,
                    "india_remote_count": 0,
                    "filtered_irrelevant": 0,
                    "new_companies": 0,
                    "filtered_reasons": {},
                }

                for vac in p_vacs:
                    prov_summary["processed"] += 1
                    dup_id = dedup.find_duplicate(vac)
                    is_dup = dup_id is not None
                    verification = verify_vacancy(vac, is_duplicate=is_dup)
                    match = score_vacancy(vac, verification=verification, config=DISCOVERY_CONFIG)

                    if is_dup:
                        pb["duplicates"] += 1
                        prov_summary["duplicates"] += 1
                        if dup_id in seen_run_canonical_ids:
                            totals["cross_provider_duplicates"] += 1
                        else:
                            totals["existing_duplicates"] += 1
                        # Record cross-source reference without overwriting job status or counting as new
                        upsert_verified_vacancy(
                            settings.db_path,
                            url=vac.listing_url,
                            company=vac.company,
                            role=vac.title,
                            source=vac.source,
                            hr_email=vac.hr_email,
                            verification_status="DUPLICATE",
                            verification_reason=verification.reason,
                            verification_evidence=verification.evidence,
                            verification_confidence=verification.confidence,
                            duplicate_of_id=dup_id,
                        )
                        totals["updated_jobs"] += 1
                        prov_summary["updated"] += 1
                        continue

                    # New canonical listing (counted BEFORE relevance/closed/channel filters)
                    pb["unique"] += 1
                    totals["canonical_unique_before_filters"] += 1
                    totals["canonical_unique_listings"] += 1

                    comp_low = (vac.company or "").lower()
                    if any(ex in comp_low for ex in EXCLUDED_COMPANIES):
                        totals["filtered_irrelevant_or_closed"] += 1
                        prov_summary["filtered_irrelevant"] += 1
                        continue

                    if (
                        match.category == "NOT_RELEVANT"
                        or verification.verification_status in ("VERIFIED_CLOSED", "INVALID_LISTING")
                        or is_senior_role(vac.title)
                    ):
                        totals["filtered_irrelevant_or_closed"] += 1
                        prov_summary["filtered_irrelevant"] += 1
                        continue

                    # Check confirmed applied duplicate before qualifying
                    dup_kind, _dup_reason = qa_checker._check_duplicate_applied(
                        url=vac.application_url or vac.listing_url,
                        company=vac.company,
                        role=vac.title,
                        job_location=vac.location,
                        ats_provider=vac.ats_provider,
                        ats_job_id=vac.ats_job_id,
                    )
                    if dup_kind == "EXACT_DUPLICATE":
                        totals["applied_duplicates_excluded"] += 1
                        continue

                    dom = vac.company_domain or extract_domain(vac.official_company_url or vac.career_page_url or vac.listing_url)
                    if dom and vac.company:
                        upsert_company(
                            settings.db_path,
                            company_domain=dom,
                            normalized_name=normalize_company_name(vac.company),
                            name=vac.company,
                            official_url=vac.official_company_url,
                            career_url=vac.career_page_url,
                            ats_provider=vac.ats_provider,
                            location=vac.location,
                            company_size=vac.company_size,
                            is_mnc=vac.is_mnc,
                            source=vac.source,
                            source_evidence=vac.source_evidence,
                            verified=bool(vac.ats_provider in _ATS_PROVIDERS or vac.source == "official_career_jsonld"),
                        )

                    _loc_ok, _loc_class, india_remote, _dist = evaluate_location_eligibility(
                        vac.location, vac.workplace_type, vac.description, config=DISCOVERY_CONFIG
                    )
                    exp_label, _exp_elig = extract_experience_requirement(vac.title, vac.description)
                    _city, tier, _ir = classify_location_and_tier(
                        job_location=vac.location,
                        workplace_type=vac.workplace_type,
                        india_remote_eligible=india_remote,
                        description=vac.description,
                        company=vac.company,
                        role=vac.title,
                        url=vac.listing_url,
                        source=vac.source,
                        hr_email=vac.hr_email,
                        config=DISCOVERY_CONFIG,
                    )

                    job_id, is_new = upsert_verified_vacancy(
                        settings.db_path,
                        url=vac.listing_url,
                        company=vac.company,
                        role=vac.title,
                        source=vac.source,
                        hr_email=vac.hr_email,
                        priority_tier=tier,
                        role_family=classify_role_family(vac.title),
                        company_domain=dom,
                        ats_provider=vac.ats_provider,
                        ats_job_id=vac.ats_job_id,
                        official_company_url=vac.official_company_url,
                        career_page_url=vac.career_page_url,
                        official_listing_url=vac.listing_url if verification.is_official else "",
                        application_url=vac.application_url or vac.listing_url,
                        job_location=vac.location,
                        workplace_type=vac.workplace_type,
                        india_remote_eligible=india_remote,
                        experience_req=exp_label,
                        jd_text=vac.description[:15000],
                        company_size=vac.company_size,
                        verification_status=verification.verification_status,
                        verification_reason=verification.reason,
                        verification_evidence=verification.evidence,
                        verification_confidence=verification.confidence,
                        match_score=match.score,
                        discovery_score=(match.rank_score if match.rank_score is not None else match.score),
                        match_category=match.category,
                        match_breakdown_json=match.breakdown_json(),
                        match_explanation=match.explanation_text(),
                        published_at=vac.published_at,
                        salary_text=getattr(vac, "salary_text", ""),
                        employment_type=getattr(vac, "employment_type", ""),
                        email_source_url=vac.listing_url if vac.hr_email else "",
                        email_evidence=vac.source_evidence if vac.hr_email else "",
                    )
                    dedup.register(job_id, vac)
                    seen_run_canonical_ids.add(job_id)

                    if not is_new:
                        totals["updated_jobs"] += 1
                        prov_summary["updated"] += 1
                        continue

                    totals["newly_inserted_jobs"] += 1
                    pb["inserted"] += 1
                    prov_summary["inserted"] += 1

                    # Strict qualification gate for counting toward target N
                    is_active_specific = verification.verification_status == "VERIFIED_ACTIVE" or (
                        verification.is_official and not _is_generic_path_url(vac.listing_url)
                    )
                    is_relevant_match = match.category in ("HIGH_MATCH", "GOOD_MATCH", "POSSIBLE_MATCH")
                    if not (is_active_specific and is_relevant_match):
                        totals["filtered_irrelevant_or_closed"] += 1
                        continue

                    pb["relevant_active"] += 1
                    totals["relevant_active_unique"] += 1
                    chan_info = _evaluate_channel_qualification(
                        settings.db_path,
                        vac,
                        is_official_source=verification.is_official,
                    )
                    if chan_info["channel"] == "EMAIL":
                        totals["published_email_vacancies"] += 1
                    elif chan_info["channel"] == "FORM":
                        totals["official_form_vacancies"] += 1
                    elif chan_info["channel"] == "UNSUPPORTED_FORM":
                        totals["manual_review_unsupported_channel"] += 1
                        update_job(
                            settings.db_path,
                            job_id,
                            status="MANUAL_REVIEW",
                            error=chan_info["unsupported_reason"],
                        )
                        continue
                    else:
                        totals["manual_review_unsupported_channel"] += 1
                        update_job(
                            settings.db_path,
                            job_id,
                            status="MANUAL_REVIEW",
                            error=chan_info["unsupported_reason"],
                        )
                        continue

                    # Qualified new unique vacancy!
                    pb["channel_qualified"] += 1
                    totals["channel_qualified_unique"] += 1
                    totals["new_qualified_count"] += 1
                    totals["preparation_ready_vacancies"] += 1
                    if chan_info["execution_supported"]:
                        totals["execution_supported_vacancies"] += 1
                    newly_qualified_job_ids.append(job_id)
                    pending_prep_ids.append(job_id)

                record_provider_telemetry(
                    settings.db_path,
                    run_id=run_id,
                    stats=p_stats,
                    summary=prov_summary,
                    duration_sec=time.monotonic() - pt0,
                )

                if prepare_incremental and len(pending_prep_ids) >= max(1, prepare_batch_size):
                    assert tailor_agent is not None and executor_agent is not None
                    prep_res = _prepare_qualified_batch(
                        settings,
                        pending_prep_ids,
                        tailor=tailor_agent,
                        qa=qa_checker,
                        executor=executor_agent,
                    )
                    pending_prep_ids.clear()
                    totals["prepared_approval_requested"] += prep_res["prepared"]
                    totals["preparation_manual_review"] += prep_res["manual_review"]
                    totals["preparation_errors"] += prep_res["errors"]

            if stop_reason:
                break
            if totals["new_qualified_count"] >= target_n:
                stop_reason = "TARGET_REACHED"
                break
            if stop_on_block_threshold > 0 and blocked_sources >= stop_on_block_threshold:
                stop_reason = "BLOCK_THRESHOLD_REACHED"
                break

        if prepare_incremental and pending_prep_ids:
            assert tailor_agent is not None and executor_agent is not None
            prep_res = _prepare_qualified_batch(
                settings,
                pending_prep_ids,
                tailor=tailor_agent,
                qa=qa_checker,
                executor=executor_agent,
            )
            pending_prep_ids.clear()
            totals["prepared_approval_requested"] += prep_res["prepared"]
            totals["preparation_manual_review"] += prep_res["manual_review"]
            totals["preparation_errors"] += prep_res["errors"]

    except Exception as exc:
        logger.error("MAX discovery aborted with fatal error: %s", exc)
        stop_reason = "FATAL_ERROR"

    elapsed = round(time.monotonic() - t0, 2)
    target_reached = totals["new_qualified_count"] >= target_n
    if not stop_reason:
        stop_reason = "TARGET_REACHED" if target_reached else "SOURCE_EXHAUSTED"

    return {
        "run_id": run_id,
        "target_new_qualified": target_n,
        "new_qualified_count": totals["new_qualified_count"],
        "target_reached": target_reached,
        "stop_reason": stop_reason,
        "cycles_completed": cycles_completed,
        "elapsed_sec": elapsed,
        "source_attempts": requests_attempted,
        "requests_attempted": requests_attempted,
        "budget_semantics": (
            "source_attempts counts provider/board/site attempts; Keka multi-step portal resolution "
            "and HTTP redirects may issue multiple HTTP requests per source attempt."
        ),
        "newly_qualified_job_ids": newly_qualified_job_ids,
        "metrics": totals,
        "source_health": {
            "blocked_sources": blocked_sources,
            "error_sources": error_sources,
            "skipped_directory_sources": skipped_directory_sources,
            "backed_off_sources": backed_off_sources,
        },
        "per_provider": per_provider,
    }
