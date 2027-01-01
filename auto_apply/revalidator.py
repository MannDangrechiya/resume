from __future__ import annotations

import logging
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any

import httpx
from bs4 import BeautifulSoup

from config import DISCOVERY_CONFIG, Settings
from db import IST
from discover import is_non_application_url, is_senior_role
from discovery_providers import (
    AshbyProvider,
    DiscoveredVacancy,
    GreenhouseProvider,
    KekaProvider,
    LeverProvider,
    OfficialCareerPageProvider,
    SmartRecruitersProvider,
    build_http_client,
    classify_fetch_error,
    detect_ats_from_url,
    fetch_with_retry,
)
from email_verifier import (
    CLASS_VERIFIED_RECRUITING,
    extract_emails_from_html,
    is_aggregator_source_url,
    normalize_email,
    verify_email,
)
from job_verifier import (
    CLOSED_LISTING_RE,
    GENERIC_CAREER_PATHS,
    classify_flutter_relevance,
    extract_experience_requirement,
    is_job_board_url,
    normalize_company_name,
    normalize_job_title,
    normalize_url,
    score_vacancy,
    verify_vacancy,
)

logger = logging.getLogger(__name__)

DEFAULT_REVALIDATION_TTL_SECONDS = 180

REVALIDATION_OUTCOMES = frozenset(
    {
        "FRESH_VALID",
        "CLOSED_OR_INACTIVE",
        "VACANCY_NOT_FOUND",
        "IDENTITY_MISMATCH",
        "TARGET_MISMATCH",
        "CHANNEL_CHANGED",
        "GENERIC_OR_INSUFFICIENT_EVIDENCE",
        "UNSUPPORTED_SOURCE",
        "SOURCE_UNAVAILABLE",
        "BLOCKED_OR_RATE_LIMITED",
        "REVALIDATION_ERROR",
    }
)

_AUTH_PATH_RE = re.compile(r"/(?:login|signin|sign-in|auth|sso)(?:/|$|\?)", re.IGNORECASE)
_FORM_INPUT_RE = re.compile(r"<(?:form|textarea)\b|type=[\"'](?:file|email)[\"']", re.IGNORECASE)
_SUPPORTED_ATS = frozenset({"greenhouse", "lever", "ashby", "smartrecruiters", "keka"})
_UNSUPPORTED_ATS = frozenset({"workday", "oracle"})


@dataclass(frozen=True)
class RevalidationResult:
    outcome: str
    reason: str
    checked_at: str
    source_checked: str
    channel_checked: str
    canonical_vacancy_id: str = ""
    canonical_destination: str = ""
    active_evidence: str = ""
    error_category: str = ""
    is_fresh: bool = True
    request_id: int = 0
    job_id: int = 0
    content_hash: str = ""
    expires_at: str = ""

    def is_valid_for(
        self,
        *,
        request_id: int,
        job_id: int,
        destination: str,
        content_hash: str,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        if self.outcome != "FRESH_VALID":
            return False, f"{self.outcome}: {self.reason}"
        if not self.is_fresh:
            return False, "REVALIDATION_ERROR: result is not fresh"
        if int(self.request_id) != int(request_id) or int(self.job_id) != int(job_id):
            return False, "IDENTITY_MISMATCH: revalidation bound to a different request/job"
        if not content_hash or self.content_hash != content_hash:
            return False, "IDENTITY_MISMATCH: revalidation content_hash mismatch"
        exp_dest = destination.strip().lower() if self.channel_checked == "EMAIL" else normalize_url(destination)
        obs_dest = (
            self.canonical_destination.strip().lower()
            if self.channel_checked == "EMAIL"
            else normalize_url(self.canonical_destination)
        )
        if not obs_dest or exp_dest != obs_dest:
            return False, "TARGET_MISMATCH: approved destination does not match revalidated destination"
        if not self.expires_at:
            return False, "REVALIDATION_ERROR: missing expiration timestamp"
        try:
            exp_dt = datetime.fromisoformat(self.expires_at)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=IST)
            cur_dt = (now or datetime.now(IST)).astimezone(IST)
            if cur_dt > exp_dt.astimezone(IST):
                return False, "SOURCE_UNAVAILABLE: revalidation validity window expired"
        except ValueError:
            return False, "REVALIDATION_ERROR: invalid expires_at timestamp"
        return True, "FRESH_VALID"


def _extract_ats_slug(ats_provider: str, *urls: str) -> str:
    for u in urls:
        p, slug = detect_ats_from_url(u or "")
        if p == ats_provider and slug:
            return slug
    return ""


def _identity_matches(job: dict[str, Any], vac: DiscoveredVacancy) -> tuple[bool, str]:
    exp_comp = normalize_company_name(str(job.get("company") or ""))
    obs_comp = normalize_company_name(vac.company)
    if exp_comp and obs_comp and exp_comp != obs_comp:
        if SequenceMatcher(None, exp_comp, obs_comp).ratio() < 0.80:
            return False, f"Company mismatch (expected={job.get('company')}, observed={vac.company})"

    exp_title = normalize_job_title(str(job.get("role") or ""))
    obs_title = normalize_job_title(vac.title)
    if exp_title and obs_title and exp_title != obs_title:
        if SequenceMatcher(None, exp_title, obs_title).ratio() < 0.75:
            return False, f"Role/title mismatch (expected={job.get('role')}, observed={vac.title})"

    exp_ats_id = str(job.get("ats_job_id") or "").strip()
    obs_ats_id = str(vac.ats_job_id or "").strip()
    if exp_ats_id and obs_ats_id and exp_ats_id != obs_ats_id:
        return False, f"ATS job ID mismatch (expected={exp_ats_id}, observed={obs_ats_id})"
    return True, ""


def _vacancy_is_still_eligible(vac: DiscoveredVacancy) -> tuple[bool, str]:
    if vac.is_open is False:
        return False, "Listing reported closed/unlisted by source"
    if vac.description and CLOSED_LISTING_RE.search(vac.description):
        return False, "Listing description indicates vacancy is closed/expired"
    if is_senior_role(vac.title):
        return False, f"Role became senior/excluded: {vac.title}"
    _exp_lbl, exp_elig = extract_experience_requirement(vac.title, vac.description)
    if exp_elig == "SENIOR_EXCLUDED":
        return False, f"Experience requirement became senior/excluded ({_exp_lbl})"
    fl_tag, fl_reason = classify_flutter_relevance(vac.title, vac.description)
    if fl_tag == "NON_FLUTTER":
        match = score_vacancy(vac, verification=verify_vacancy(vac), config=DISCOVERY_CONFIG)
        if match.category == "NOT_RELEVANT":
            return False, f"Listing no longer relevant: {fl_reason}"
    return True, ""


def _fetch_ats_vacancy(
    client: httpx.Client,
    ats_provider: str,
    slug: str,
    job: dict[str, Any],
) -> tuple[str, DiscoveredVacancy | None, str, str]:
    """Fetch public ATS feed and find the matching vacancy.

    Returns (outcome, vacancy_or_none, reason, error_category).
    """
    api_url = ""
    if ats_provider == "greenhouse":
        api_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    elif ats_provider == "lever":
        api_url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    elif ats_provider == "ashby":
        api_url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    elif ats_provider == "smartrecruiters":
        api_url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100"
    elif ats_provider == "keka":
        prov = KekaProvider([{"slug": slug, "company": str(job.get("company") or "")}])
        vacs, st = prov.discover(client=client)
        if st.errors and not vacs:
            return "SOURCE_UNAVAILABLE", None, st.errors[0], st.error_category or "ATS_FETCH_ERROR"
    else:
        return "UNSUPPORTED_SOURCE", None, f"Unsupported ATS provider: {ats_provider}", "UNSUPPORTED_ATS"

    if ats_provider != "keka":
        try:
            resp = fetch_with_retry(client, api_url, max_retries=0, use_cache=False)
        except Exception as exc:
            cat, _ = classify_fetch_error(exc=exc)
            return "SOURCE_UNAVAILABLE", None, f"ATS request failed: {exc}", cat

        if resp.status_code in (403, 406, 429):
            cat, _ = classify_fetch_error(status_code=resp.status_code)
            return "BLOCKED_OR_RATE_LIMITED", None, f"ATS returned HTTP {resp.status_code}", cat
        if resp.status_code in (404, 410):
            return "VACANCY_NOT_FOUND", None, f"ATS board returned HTTP {resp.status_code}", f"HTTP_{resp.status_code}"
        if resp.status_code != 200:
            return "SOURCE_UNAVAILABLE", None, f"ATS returned HTTP {resp.status_code}", f"HTTP_{resp.status_code}"

        try:
            payload = resp.json()
        except Exception as exc:
            return "REVALIDATION_ERROR", None, f"Invalid JSON from {ats_provider}: {exc}", "PARSE_ERROR"

        comp = str(job.get("company") or "")
        off = str(job.get("official_company_url") or "")
        if ats_provider == "greenhouse":
            vacs = GreenhouseProvider.parse_response(payload, slug=slug, company=comp, official_url=off)
        elif ats_provider == "lever":
            vacs = LeverProvider.parse_response(payload, slug=slug, company=comp, official_url=off)
        elif ats_provider == "ashby":
            vacs = AshbyProvider.parse_response(payload, slug=slug, company=comp, official_url=off)
        else:
            vacs = SmartRecruitersProvider.parse_response(payload, slug=slug, company=comp, official_url=off)

    target_ats_id = str(job.get("ats_job_id") or "").strip()
    target_urls = {
        normalize_url(str(job.get("official_listing_url") or "")),
        normalize_url(str(job.get("application_url") or "")),
        normalize_url(str(job.get("url") or "")),
    } - {""}

    for v in vacs:
        if target_ats_id and str(v.ats_job_id or "").strip() == target_ats_id:
            return "FRESH_VALID", v, "Matched ATS job ID", ""
        if normalize_url(v.listing_url) in target_urls or normalize_url(v.application_url) in target_urls:
            return "FRESH_VALID", v, "Matched ATS listing URL", ""

    return "VACANCY_NOT_FOUND", None, f"Vacancy no longer listed in {ats_provider} public feed", "NOT_IN_FEED"


def _is_generic_or_homepage_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return True
    path = (parsed.path or "").rstrip("/").lower()
    return path in GENERIC_CAREER_PATHS


def revalidate_approved_request(
    settings: Settings,
    req: dict[str, Any],
    job: dict[str, Any],
    *,
    client: httpx.Client | None = None,
    ttl_seconds: int = DEFAULT_REVALIDATION_TTL_SECONDS,
) -> RevalidationResult:
    """Perform genuine, read-only fresh vacancy and channel revalidation before live execution.

    Never clicks Apply, uploads files, prefills forms, invents emails, or mutates job statuses.
    Any error, ambiguity, redirect to generic/login page, or unsupported source fails closed.
    """
    now_ist = datetime.now(IST)
    checked_at = now_ist.strftime("%Y-%m-%dT%H:%M:%S%z")
    expires_at = (now_ist + timedelta(seconds=max(10, int(ttl_seconds)))).strftime("%Y-%m-%dT%H:%M:%S%z")

    req_id = int(req.get("id") or 0)
    job_id = int(job.get("id") or 0)
    channel = str(req.get("channel") or "").strip().upper()
    target = str(req.get("target") or "").strip()
    chash = str(req.get("content_hash") or "").strip()

    def _fail(
        outcome: str,
        reason: str,
        *,
        source_checked: str = "",
        error_category: str = "",
        canonical_vacancy_id: str = "",
        canonical_destination: str = "",
    ) -> RevalidationResult:
        return RevalidationResult(
            outcome=outcome,
            reason=reason,
            checked_at=checked_at,
            source_checked=source_checked,
            channel_checked=channel,
            canonical_vacancy_id=canonical_vacancy_id,
            canonical_destination=canonical_destination,
            active_evidence="",
            error_category=error_category or outcome,
            is_fresh=True,
            request_id=req_id,
            job_id=job_id,
            content_hash=chash,
            expires_at=expires_at,
        )

    if channel not in ("EMAIL", "FORM") or not target:
        return _fail("REVALIDATION_ERROR", f"Invalid channel/target ({channel})")

    listing_url = str(
        job.get("official_listing_url") or job.get("application_url") or job.get("url") or ""
    ).strip()
    ats_provider = str(job.get("ats_provider") or "").strip().lower()
    if not ats_provider:
        ats_provider, _ = detect_ats_from_url(target if channel == "FORM" else listing_url)
    if ats_provider in _UNSUPPORTED_ATS:
        return _fail("UNSUPPORTED_SOURCE", f"Unsupported ATS portal: {ats_provider}", source_checked=listing_url)

    owns_client = client is None
    http = client or build_http_client(timeout=10.0)
    try:
        # Path 1: Supported public ATS API revalidation
        if ats_provider in _SUPPORTED_ATS:
            slug = _extract_ats_slug(
                ats_provider,
                str(job.get("career_page_url") or ""),
                str(job.get("official_listing_url") or ""),
                str(job.get("application_url") or ""),
                str(job.get("url") or ""),
                target if channel == "FORM" else "",
            )
            if not slug:
                return _fail("GENERIC_OR_INSUFFICIENT_EVIDENCE", f"Missing {ats_provider} board slug", source_checked=listing_url)

            ats_out, vac, ats_reason, err_cat = _fetch_ats_vacancy(http, ats_provider, slug, job)
            if ats_out != "FRESH_VALID" or vac is None:
                return _fail(ats_out, ats_reason, source_checked=f"{ats_provider}:{slug}", error_category=err_cat)

            id_ok, id_reason = _identity_matches(job, vac)
            if not id_ok:
                return _fail("IDENTITY_MISMATCH", id_reason, source_checked=vac.listing_url, canonical_vacancy_id=vac.ats_job_id)

            elig_ok, elig_reason = _vacancy_is_still_eligible(vac)
            if not elig_ok:
                return _fail("CLOSED_OR_INACTIVE", elig_reason, source_checked=vac.listing_url, canonical_vacancy_id=vac.ats_job_id)

            if channel == "FORM":
                obs_dest = (vac.application_url or vac.listing_url).strip()
                if is_non_application_url(obs_dest) or _is_generic_or_homepage_url(obs_dest):
                    return _fail("GENERIC_OR_INSUFFICIENT_EVIDENCE", "ATS destination is generic/non-application", source_checked=vac.listing_url, canonical_destination=obs_dest)
                if normalize_url(obs_dest) != normalize_url(target) and normalize_url(vac.listing_url) != normalize_url(target):
                    return _fail("TARGET_MISMATCH", f"Approved form target changed (observed={obs_dest})", source_checked=vac.listing_url, canonical_destination=obs_dest)
                return RevalidationResult(
                    outcome="FRESH_VALID",
                    reason="Active ATS vacancy and form destination verified",
                    checked_at=checked_at,
                    source_checked=vac.listing_url,
                    channel_checked="FORM",
                    canonical_vacancy_id=f"{ats_provider}:{vac.ats_job_id or vac.listing_url}",
                    canonical_destination=target,
                    active_evidence=vac.source_evidence or f"{ats_provider}:{vac.ats_job_id}",
                    error_category="",
                    is_fresh=True,
                    request_id=req_id,
                    job_id=job_id,
                    content_hash=chash,
                    expires_at=expires_at,
                )

            # EMAIL channel on ATS job: must verify published email from email_source_url
            email_src = str(job.get("email_source_url") or "").strip()
            if not email_src.startswith(("http://", "https://")) or is_aggregator_source_url(email_src):
                return _fail("GENERIC_OR_INSUFFICIENT_EVIDENCE", "EMAIL channel lacks non-aggregator email_source_url", source_checked=vac.listing_url)
            # Fall through to official email source re-fetch below with vac verified

        # Path 2: Official Career Page / Specific Vacancy HTTP revalidation
        source_url = (
            str(job.get("email_source_url") or "").strip()
            if channel == "EMAIL"
            else (target if target.startswith(("http://", "https://")) else listing_url)
        )
        if not source_url.startswith(("http://", "https://")):
            return _fail("UNSUPPORTED_SOURCE", "Missing HTTP(S) source URL for revalidation", source_checked=source_url)
        if is_aggregator_source_url(source_url) or is_job_board_url(source_url):
            return _fail("UNSUPPORTED_SOURCE", f"Aggregator/job-board source cannot be freshly revalidated: {source_url}", source_checked=source_url)
        if _is_generic_or_homepage_url(source_url):
            return _fail("GENERIC_OR_INSUFFICIENT_EVIDENCE", f"Generic career/homepage URL is insufficient: {source_url}", source_checked=source_url)

        try:
            resp = fetch_with_retry(http, source_url, max_retries=0, use_cache=False)
        except Exception as exc:
            cat, _ = classify_fetch_error(exc=exc)
            return _fail("SOURCE_UNAVAILABLE", f"Source fetch failed: {exc}", source_checked=source_url, error_category=cat)

        if resp.status_code in (403, 406, 429):
            cat, _ = classify_fetch_error(status_code=resp.status_code)
            return _fail("BLOCKED_OR_RATE_LIMITED", f"Source returned HTTP {resp.status_code}", source_checked=source_url, error_category=cat)
        if resp.status_code in (404, 410):
            return _fail("VACANCY_NOT_FOUND", f"Source returned HTTP {resp.status_code}", source_checked=source_url, error_category=f"HTTP_{resp.status_code}")
        if resp.status_code != 200:
            return _fail("SOURCE_UNAVAILABLE", f"Source returned HTTP {resp.status_code}", source_checked=source_url, error_category=f"HTTP_{resp.status_code}")

        final_url = str(resp.url or source_url)
        if _AUTH_PATH_RE.search(final_url):
            return _fail("BLOCKED_OR_RATE_LIMITED", f"Redirected to login/auth wall: {final_url}", source_checked=final_url, error_category="AUTH_WALL")
        if _is_generic_or_homepage_url(final_url):
            return _fail("TARGET_MISMATCH", f"Redirected to homepage/generic career page: {final_url}", source_checked=final_url)
        if urllib.parse.urlparse(final_url).netloc.lower().removeprefix("www.") != urllib.parse.urlparse(source_url).netloc.lower().removeprefix("www."):
            return _fail("TARGET_MISMATCH", f"Redirected to different domain: {final_url}", source_checked=final_url)

        html_body = resp.text or ""
        cat_body, _ = classify_fetch_error(status_code=0, body=html_body)
        if cat_body == "CAPTCHA_OR_BOT_BLOCKED":
            return _fail("BLOCKED_OR_RATE_LIMITED", "CAPTCHA/bot protection detected on page", source_checked=final_url, error_category=cat_body)

        soup = BeautifulSoup(html_body, "html.parser")
        visible_text = soup.get_text(" ", strip=True)
        if CLOSED_LISTING_RE.search(visible_text):
            return _fail("CLOSED_OR_INACTIVE", "Page text indicates vacancy is closed/expired", source_checked=final_url)

        # Parse structured JobPosting if present on official page
        if ats_provider not in _SUPPORTED_ATS:
            parsed = OfficialCareerPageProvider.parse_html(
                html_body,
                career_url=final_url,
                company=str(job.get("company") or ""),
                official_url=str(job.get("official_company_url") or ""),
            )
            matched_vac: DiscoveredVacancy | None = None
            for pv in parsed:
                if normalize_url(pv.listing_url) == normalize_url(final_url) or normalize_url(pv.application_url) == normalize_url(final_url):
                    matched_vac = pv
                    break
            if matched_vac is None and len(parsed) == 1 and parsed[0].source == "official_career_jsonld":
                matched_vac = parsed[0]

            if matched_vac is not None:
                id_ok, id_reason = _identity_matches(job, matched_vac)
                if not id_ok:
                    return _fail("IDENTITY_MISMATCH", id_reason, source_checked=final_url)
                elig_ok, elig_reason = _vacancy_is_still_eligible(matched_vac)
                if not elig_ok:
                    return _fail("CLOSED_OR_INACTIVE", elig_reason, source_checked=final_url)
            else:
                # Specific non-JSON-LD vacancy page must still match role/company and not be senior/irrelevant
                exp_role = str(job.get("role") or "").strip()
                if exp_role:
                    role_tokens = [t for t in re.findall(r"[a-z0-9]+", exp_role.lower()) if len(t) >= 3]
                    low_vis = visible_text.lower()
                    if role_tokens and not any(t in low_vis for t in role_tokens):
                        return _fail("IDENTITY_MISMATCH", "Expected role keywords missing from revalidated page", source_checked=final_url)
                if is_senior_role(visible_text[:600]):
                    return _fail("CLOSED_OR_INACTIVE", "Page now describes a senior/excluded role", source_checked=final_url)

        if channel == "FORM":
            if is_non_application_url(final_url):
                return _fail("TARGET_MISMATCH", "Final URL is not an application destination", source_checked=final_url)
            if not _FORM_INPUT_RE.search(html_body):
                return _fail("GENERIC_OR_INSUFFICIENT_EVIDENCE", "No application form inputs present on revalidated page", source_checked=final_url)
            return RevalidationResult(
                outcome="FRESH_VALID",
                reason="Official vacancy page and application form verified",
                checked_at=checked_at,
                source_checked=final_url,
                channel_checked="FORM",
                canonical_vacancy_id=normalize_url(final_url),
                canonical_destination=final_url,
                active_evidence=f"official_form_page:{final_url}",
                error_category="",
                is_fresh=True,
                request_id=req_id,
                job_id=job_id,
                content_hash=chash,
                expires_at=expires_at,
            )

        # EMAIL channel: exact approved recipient must be visibly published in current HTML
        approved_email = normalize_email(target)
        extracted = extract_emails_from_html(html_body, source_url=final_url)
        matched_ev = next((ev for em, ev in extracted if em == approved_email), "")
        if not matched_ev:
            return _fail(
                "CHANNEL_CHANGED",
                f"Approved recipient {approved_email} is no longer visibly published on {final_url}",
                source_checked=final_url,
            )
        ver = verify_email(
            approved_email,
            source_url=final_url,
            evidence=matched_ev,
            db_path=settings.db_path,
            check_mx=True,
            use_cache=False,
            manual_verified=False,
            context_text=visible_text[:2000],
        )
        if ver.classification != CLASS_VERIFIED_RECRUITING or not ver.send_allowed:
            return _fail(
                "GENERIC_OR_INSUFFICIENT_EVIDENCE",
                f"Fresh email verification failed ({ver.classification}): {ver.error}",
                source_checked=final_url,
            )
        return RevalidationResult(
            outcome="FRESH_VALID",
            reason="Official vacancy source and published application email verified",
            checked_at=checked_at,
            source_checked=final_url,
            channel_checked="EMAIL",
            canonical_vacancy_id=normalize_url(final_url),
            canonical_destination=approved_email,
            active_evidence=matched_ev,
            error_category="",
            is_fresh=True,
            request_id=req_id,
            job_id=job_id,
            content_hash=chash,
            expires_at=expires_at,
        )
    except Exception as exc:
        logger.warning("Revalidation failed closed for req=%s job=%s: %s", req_id, job_id, exc)
        return _fail("REVALIDATION_ERROR", f"Unexpected revalidation error: {exc}", source_checked=listing_url, error_category=type(exc).__name__)
    finally:
        if owns_client:
            http.close()
