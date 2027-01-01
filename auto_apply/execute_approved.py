from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from agents.executor_agent import ExecutorAgent
from agents.qa_agent import QAAgent
from config import EXCLUDED_COMPANIES, Settings, get_settings
from db import (
    claim_approval_for_execution,
    compute_application_hash,
    get_conn,
    is_domain_in_cooldown,
    list_approval_requests,
    list_stale_executing_approvals,
    mark_approval_manual_review,
)
from discover import is_non_application_url, is_senior_role
from discovery_providers import detect_ats_from_url
from email_verifier import CLASS_VERIFIED_RECRUITING, verify_email
from revalidator import revalidate_approved_request
from tailor import TailoredApplication

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreflightResult:
    request_id: int
    job_id: int
    channel: str
    target: str
    eligible: bool
    reason: str
    computed_hash: str
    company: str = ""
    role: str = ""


def _build_draft_from_approval(req: dict, job: dict) -> TailoredApplication:
    channel = str(req.get("channel") or "").strip().upper()
    preview = str(req.get("preview_text") or "").strip()
    subject = str(req.get("subject") or "").strip()
    cover_letter = str(req.get("cover_letter") or "").strip()
    answers_raw = str(req.get("answers_json") or "").strip()
    answers: dict[str, str] = {}
    if answers_raw:
        try:
            parsed = json.loads(answers_raw)
            if isinstance(parsed, dict):
                answers = {str(k): str(v) for k, v in parsed.items()}
        except json.JSONDecodeError:
            answers = {}
    score = int(job.get("tailor_score") or job.get("match_score") or 7)
    score = max(1, min(10, score))
    if channel == "EMAIL":
        return TailoredApplication(
            match_score=score,
            should_apply=True,
            application_message=preview[:500] or f"Application for {job.get('role') or 'Flutter Developer'}",
            email_subject=subject,
            email_body=preview,
            cover_letter=cover_letter,
            application_answers=answers,
        )
    return TailoredApplication(
        match_score=score,
        should_apply=True,
        application_message=preview,
        email_subject=subject or f"Application for {job.get('role') or 'Flutter Developer'}",
        email_body=preview,
        cover_letter=cover_letter,
        application_answers=answers,
    )


def validate_approval_for_execution(
    settings: Settings,
    request_id: int,
    *,
    revalidator: Callable[[dict, dict], tuple[bool, str]] | None = None,
) -> tuple[PreflightResult, dict | None, dict | None]:
    """Strictly validate an APPROVED request before claiming or executing (read-only)."""
    if not settings.db_path.exists():
        return PreflightResult(request_id, 0, "", "", False, "Database missing", ""), None, None

    with get_conn(settings.db_path) as conn:
        req_row = conn.execute("SELECT * FROM approval_requests WHERE id = ?", (int(request_id),)).fetchone()
        if req_row is None:
            return PreflightResult(request_id, 0, "", "", False, f"Approval request #{request_id} not found", ""), None, None
        req = dict(req_row)
        job_row = conn.execute("SELECT * FROM jobs WHERE id = ?", (int(req["job_id"]),)).fetchone()
        if job_row is None:
            return PreflightResult(request_id, int(req["job_id"]), str(req["channel"]), str(req["target"]), False, "Associated job not found", ""), req, None
        job = dict(job_row)

    jid = int(job["id"])
    channel = str(req.get("channel") or "").strip().upper()
    target = str(req.get("target") or "").strip()
    company = str(job.get("company") or "").strip()
    role = str(job.get("role") or "").strip()

    def _fail(reason: str, comp_hash: str = "") -> tuple[PreflightResult, dict, dict]:
        return PreflightResult(request_id, jid, channel, target, False, reason, comp_hash, company, role), req, job

    if str(req.get("status") or "") != "APPROVED":
        return _fail(f"Approval status is {req.get('status')}, expected APPROVED")
    if str(job.get("status") or "") != "AWAITING_APPROVAL":
        return _fail(f"Job status is {job.get('status')}, expected AWAITING_APPROVAL")
    if channel not in ("EMAIL", "FORM"):
        return _fail(f"Unsupported channel: {channel}")

    # Verify target still matches job
    if channel == "EMAIL":
        job_email = str(job.get("hr_email") or "").strip().lower()
        if not target or (job_email and target.lower() != job_email):
            return _fail("Approval target email does not match job hr_email")
    else:
        job_url = str(job.get("application_url") or job.get("url") or "").strip()
        if not target or (job_url and target != job_url):
            return _fail("Approval target URL does not match job application URL")

    # Verify resume, cover letter, answers, and exact content_hash
    pdf = settings.resume_pdf_path
    if not pdf.exists() or pdf.stat().st_size == 0 or pdf.suffix.lower() != ".pdf":
        return _fail(f"Resume PDF missing or invalid: {pdf}")
    req_resume = str(req.get("resume_path") or "").strip()
    if req_resume and Path(req_resume).name != pdf.name:
        return _fail("Resume path changed since approval")

    req_answers = str(req.get("answers_json") or "").strip()
    job_answers = str(job.get("application_answers_json") or "").strip()
    if job_answers and req_answers and job_answers != req_answers:
        return _fail("Application answers changed since approval")

    req_cover = str(req.get("cover_letter") or "").strip()
    job_cover = str(job.get("cover_letter_text") or "").strip()
    if job_cover and req_cover and job_cover != req_cover:
        return _fail("Cover letter changed since approval")

    computed_hash = compute_application_hash(
        channel=channel,
        target=target.lower() if channel == "EMAIL" else target,
        subject=str(req.get("subject") or ""),
        preview_text=str(req.get("preview_text") or ""),
        cover_letter=req_cover,
        resume_path=str(pdf),
        answers_json=req_answers,
    )
    stored_hash = str(req.get("content_hash") or "").strip()
    if not stored_hash or computed_hash != stored_hash:
        return _fail("Content hash mismatch (application artifacts or resume changed since approval)", computed_hash)

    # Policy, exclusion, and vacancy checks
    if any(ex in company.lower() for ex in EXCLUDED_COMPANIES):
        return _fail(f"Excluded company: {company}", computed_hash)
    if is_senior_role(role) or str(job.get("experience_req") or "") in ("SENIOR", "2_PLUS_YEARS"):
        return _fail("Senior/2+ yr role excluded", computed_hash)
    if str(job.get("verification_status") or "") in ("VERIFIED_CLOSED", "INVALID_LISTING"):
        return _fail(f"Vacancy closed/invalid ({job.get('verification_status')})", computed_hash)
    if str(job.get("match_category") or "") == "NOT_RELEVANT":
        return _fail("Job marked NOT_RELEVANT", computed_hash)

    # Duplicate and cooldown checks
    qa = QAAgent(settings)
    dup_kind, dup_reason = qa._check_duplicate_applied(
        url=str(job.get("application_url") or job.get("url") or ""),
        company=company,
        role=role,
        job_location=str(job.get("job_location") or ""),
        ats_provider=str(job.get("ats_provider") or ""),
        ats_job_id=str(job.get("ats_job_id") or ""),
    )
    if dup_kind != "NONE":
        return _fail(dup_reason, computed_hash)
    if is_domain_in_cooldown(settings.db_path, hr_email=target if channel == "EMAIL" else "", company=company, days=30):
        return _fail("30-day domain/company send cooldown active", computed_hash)

    # Channel-specific revalidation (Phase 1 strict provenance & non-generic URL)
    if channel == "EMAIL":
        is_manual_verified = str(job.get("email_confidence") or "").strip().upper() == "MANUAL_VERIFIED"
        ver = verify_email(
            target,
            source_url=str(job.get("email_source_url") or job.get("url") or ""),
            evidence=str(job.get("email_evidence") or ""),
            db_path=settings.db_path,
            check_mx=True,
            manual_verified=is_manual_verified,
        )
        if ver.classification != CLASS_VERIFIED_RECRUITING or not ver.send_allowed:
            return _fail(f"Email failed Phase 1 provenance/bounce/MX check ({ver.classification}): {ver.error}", computed_hash)
    else:
        url_block = is_non_application_url(target)
        if url_block:
            return _fail(f"Invalid form destination: {url_block}", computed_hash)
        ats_name, _slug = detect_ats_from_url(target)
        if ats_name in ("workday", "oracle"):
            return _fail(f"Unsupported ATS portal: {ats_name}", computed_hash)

    if revalidator is not None:
        try:
            rev_ok, rev_reason = revalidator(req, job)
        except Exception as exc:
            return _fail(f"Vacancy revalidation error: {exc}", computed_hash)
        if not rev_ok:
            return _fail(f"Vacancy revalidation failed: {rev_reason}", computed_hash)

    return PreflightResult(request_id, jid, channel, target, True, "READY", computed_hash, company, role), req, job


def preflight_approved_requests(
    settings: Settings,
    *,
    request_ids: list[int] | None = None,
    revalidator: Callable[[dict, dict], tuple[bool, str]] | None = None,
) -> list[PreflightResult]:
    """Read-only preflight of APPROVED requests (zero side effects)."""
    if request_ids:
        ids = [int(x) for x in request_ids]
    else:
        ids = [int(r["id"]) for r in list_approval_requests(settings.db_path, status="APPROVED", limit=200)]
    results: list[PreflightResult] = []
    for rid in ids:
        res, _req, _job = validate_approval_for_execution(settings, rid, revalidator=revalidator)
        results.append(res)
    return results


def execute_approved_requests(
    settings: Settings,
    *,
    request_ids: list[int],
    execute_live: bool = False,
    dry_run: bool = False,
) -> list[dict]:
    """Execute explicitly selected APPROVED request IDs with atomic claim, local preflight, and fresh revalidation.

    Never executes all approvals automatically; never triggers ManagerAgent summary emails;
    never allows bypassing fresh revalidation on live execution.
    """
    if not request_ids:
        raise ValueError("Explicit --request-id selection is required for execution.")
    if execute_live and dry_run:
        raise ValueError("Cannot combine --execute-live with --dry-run.")
    if not execute_live and not dry_run:
        # Preflight-only mode
        return [
            {
                "request_id": r.request_id,
                "job_id": r.job_id,
                "channel": r.channel,
                "target": r.target,
                "status": "READY" if r.eligible else "BLOCKED",
                "reason": r.reason,
            }
            for r in preflight_approved_requests(settings, request_ids=request_ids)
        ]

    outcomes: list[dict] = []
    executor = ExecutorAgent(settings)

    for rid in request_ids:
        pre, req, job = validate_approval_for_execution(settings, int(rid))
        if not pre.eligible or req is None or job is None:
            if execute_live and req is not None and job is not None and str(req.get("status")) == "APPROVED":
                mark_approval_manual_review(
                    settings.db_path,
                    int(rid),
                    int(job["id"]),
                    reason=f"Pre-execution validation failed: {pre.reason}",
                )
            outcomes.append(
                {
                    "request_id": int(rid),
                    "job_id": pre.job_id,
                    "channel": pre.channel,
                    "target": pre.target,
                    "status": "MANUAL_REVIEW" if execute_live else "BLOCKED",
                    "reason": pre.reason,
                }
            )
            continue

        if dry_run:
            draft = _build_draft_from_approval(req, job)
            try:
                st = executor.execute(
                    job_id=pre.job_id,
                    url=str(job.get("application_url") or job.get("url") or ""),
                    hr_email=str(job.get("hr_email") or "") if pre.channel == "EMAIL" else "",
                    draft=draft,
                    dry_run=True,
                    approved=True,
                    cover_letter=str(req.get("cover_letter") or ""),
                    answers_json=str(req.get("answers_json") or ""),
                )
                outcomes.append(
                    {
                        "request_id": int(rid),
                        "job_id": pre.job_id,
                        "channel": pre.channel,
                        "target": pre.target,
                        "status": f"DRY_RUN_{st}",
                        "reason": "Dry-run simulated without external side effects",
                    }
                )
            except Exception as exc:
                outcomes.append(
                    {
                        "request_id": int(rid),
                        "job_id": pre.job_id,
                        "channel": pre.channel,
                        "target": pre.target,
                        "status": "DRY_RUN_ERROR",
                        "reason": str(exc),
                    }
                )
            continue

        # Live execution requires BOTH --execute-live AND channel-specific settings opt-in
        if pre.channel == "EMAIL" and not settings.auto_send_emails:
            outcomes.append(
                {
                    "request_id": int(rid),
                    "job_id": pre.job_id,
                    "channel": pre.channel,
                    "target": pre.target,
                    "status": "BLOCKED",
                    "reason": "Live email sending disabled (requires ALLOW_LIVE_OUTREACH=true and AUTO_SEND_EMAILS=true)",
                }
            )
            continue
        if pre.channel == "FORM" and not settings.auto_submit_forms:
            outcomes.append(
                {
                    "request_id": int(rid),
                    "job_id": pre.job_id,
                    "channel": pre.channel,
                    "target": pre.target,
                    "status": "BLOCKED",
                    "reason": "Live form submission disabled (requires ALLOW_LIVE_OUTREACH=true and AUTO_SUBMIT_FORMS=true)",
                }
            )
            continue

        # Fresh source & channel revalidation immediately before claim (fail closed, leave APPROVED intact)
        try:
            rev = revalidate_approved_request(settings, req, job)
            rev_ok, rev_reason = rev.is_valid_for(
                request_id=int(rid),
                job_id=pre.job_id,
                destination=pre.target,
                content_hash=pre.computed_hash,
            )
        except Exception as exc:
            rev_ok = False
            rev_reason = f"REVALIDATION_ERROR: {exc}"

        if not rev_ok:
            outcomes.append(
                {
                    "request_id": int(rid),
                    "job_id": pre.job_id,
                    "channel": pre.channel,
                    "target": pre.target,
                    "status": "BLOCKED",
                    "reason": rev_reason,
                }
            )
            continue

        claimed, claim_reason = claim_approval_for_execution(
            settings.db_path,
            int(rid),
            expected_hash=pre.computed_hash,
        )
        if not claimed:
            outcomes.append(
                {
                    "request_id": int(rid),
                    "job_id": pre.job_id,
                    "channel": pre.channel,
                    "target": pre.target,
                    "status": "CONFLICT",
                    "reason": f"Could not claim approval for execution: {claim_reason}",
                }
            )
            continue

        draft = _build_draft_from_approval(req, job)
        try:
            final_status = executor.execute(
                job_id=pre.job_id,
                url=str(job.get("application_url") or job.get("url") or ""),
                hr_email=str(job.get("hr_email") or "") if pre.channel == "EMAIL" else "",
                draft=draft,
                dry_run=False,
                cover_letter=str(req.get("cover_letter") or ""),
                answers_json=str(req.get("answers_json") or ""),
                claimed_request_id=int(rid),
                expected_hash=pre.computed_hash,
            )
            outcomes.append(
                {
                    "request_id": int(rid),
                    "job_id": pre.job_id,
                    "channel": pre.channel,
                    "target": pre.target,
                    "status": final_status,
                    "reason": "Executed",
                }
            )
        except Exception as exc:
            mark_approval_manual_review(
                settings.db_path,
                int(rid),
                pre.job_id,
                reason=f"Execution interrupted/uncertain: {exc}",
            )
            outcomes.append(
                {
                    "request_id": int(rid),
                    "job_id": pre.job_id,
                    "channel": pre.channel,
                    "target": pre.target,
                    "status": "MANUAL_REVIEW",
                    "reason": f"Execution interrupted/uncertain: {exc}",
                }
            )

    return outcomes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Explicitly preflight or execute selected APPROVED approval requests (read-only by default)."
    )
    parser.add_argument(
        "--request-id",
        dest="request_ids",
        action="append",
        type=int,
        default=[],
        help="Explicit approval_requests.id to preflight/execute (repeatable; required for --dry-run or --execute-live).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate selected request IDs without SMTP, form submission, DB events, or follow-ups.",
    )
    parser.add_argument(
        "--execute-live",
        action="store_true",
        help="Execute selected request IDs live (requires ALLOW_LIVE_OUTREACH=true and channel flag).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = get_settings()

    if not args.dry_run and not args.execute_live:
        results = preflight_approved_requests(settings, request_ids=args.request_ids or None)
        print(f"Approved requests preflight ({len(results)}):")
        for r in results:
            flag = "READY" if r.eligible else "BLOCKED"
            print(f"  [{flag}] req=#{r.request_id} job=#{r.job_id} ({r.channel}) {r.company} | {r.target} -> {r.reason}")
        stale = list_stale_executing_approvals(settings.db_path)
        if stale:
            print(f"Stale/interrupted EXECUTING requests ({len(stale)}) — manual reconciliation required:")
            for s in stale:
                print(
                    f"  [EXECUTING{' STALE' if s['is_stale'] else ''}] req=#{s['request_id']} job=#{s['job_id']} "
                    f"({s['channel']}) {s['company']} | {s['target']} | claimed_at={s['claimed_at']} | age_min={s['age_minutes']}"
                )
        return 0

    if not args.request_ids:
        parser.error("--request-id is required when using --dry-run or --execute-live.")

    outcomes = execute_approved_requests(
        settings,
        request_ids=args.request_ids,
        execute_live=bool(args.execute_live),
        dry_run=bool(args.dry_run),
    )
    for o in outcomes:
        print(f"  [{o['status']}] req=#{o['request_id']} job=#{o['job_id']} ({o['channel']}) {o['target']} -> {o['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
