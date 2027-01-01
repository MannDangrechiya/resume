from __future__ import annotations

import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Iterable

import openpyxl
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from config import Settings
from db import get_conn, is_domain_in_cooldown, update_job
from discover import is_non_application_url
from job_verifier import normalize_company_name, normalize_job_title, normalize_url
from email_verifier import (
    CLASS_BOUNCED,
    CLASS_INVALID,
    CLASS_PUBLISHED_GENERIC,
    CLASS_VERIFIED_RECRUITING,
    email_quality_score,
    is_blacklisted_bounce_email,
    is_placeholder_or_generic_email,
    normalize_email,
    verify_email,
)
from tailor import TailoredApplication, call_gemini_with_retry

PLACEHOLDER_PATTERNS = [
    re.compile(r"\[company\]", re.IGNORECASE),
    re.compile(r"\[role\]", re.IGNORECASE),
    re.compile(r"\[name\]", re.IGNORECASE),
    re.compile(r"\bYOUR_[A-Z0-9_]*\b"),
    re.compile(r"\bTBD\b", re.IGNORECASE),
    re.compile(r"\bLorem\b", re.IGNORECASE),
]

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
MANUAL_REVIEW_EMAIL_PREFIXES = ("info@", "admin@", "sales@", "support@", "hello@")
HARD_BLOCKED_EMAIL_PREFIXES = ("noreply@", "no-reply@")
BLOCKED_EMAIL_PREFIXES = HARD_BLOCKED_EMAIL_PREFIXES + MANUAL_REVIEW_EMAIL_PREFIXES
SPAM_TOKEN_RE = re.compile(r"\b(FREE|URGENT|ACT NOW|GUARANTEED|CLICK HERE|100%|WINNER)\b|!!!|\$\$\$")
ROLE_KEYWORD_RE = re.compile(r"flutter|android|mobile|developer", re.IGNORECASE)
FLUTTER_RE = re.compile(r"flutter", re.IGNORECASE)
EXPERIENCE_OR_JOINER_RE = re.compile(r"1 |1\+|1-year|1 year|2027|immediate", re.IGNORECASE)
PORTFOLIO_LINK_RE = re.compile(r"github\.com|linkedin\.com|https?://", re.IGNORECASE)


def is_generic_hr_email(hr_email: str) -> bool:
    email = (hr_email or "").strip().lower()
    return bool(email) and email.startswith(BLOCKED_EMAIL_PREFIXES)


def is_manual_review_email(hr_email: str) -> bool:
    email = (hr_email or "").strip().lower()
    return bool(email) and email.startswith(MANUAL_REVIEW_EMAIL_PREFIXES)


class FactualityAudit(BaseModel):
    is_factual: bool = Field(..., description="True only if all claims match the resume.")
    issues: list[str] = Field(default_factory=list, description="List of unsupported or invented claims.")


@dataclass
class QAResult:
    approved: bool
    errors: list[str]
    severity: str  # "NONE", "MEDIUM", "HIGH"
    manual_review: bool = False
    email_quality_score: int | None = None
    qa_notes: str = ""

    def to_dict(self) -> dict:
        return {
            "approved": self.approved,
            "errors": self.errors,
            "severity": self.severity,
            "manual_review": self.manual_review,
            "email_quality_score": self.email_quality_score,
            "qa_notes": self.qa_notes,
        }


class QAAgent:
    """Zero-mistake gatekeeper running deterministic + Gemini factuality checks."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._applied_records_xlsx = self._load_applied_from_xlsx()
        self._applied_companies_xlsx = {c for c, _r in self._applied_records_xlsx}

    def _load_applied_from_xlsx(self) -> list[tuple[str, str]]:
        applied: list[tuple[str, str]] = []
        path = self.settings.tracker_xlsx_path
        if not path.exists():
            return applied
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb[wb.sheetnames[0]]
        comp_idx, role_idx = 1, 2
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0:
                headers = [str(c).strip().lower() if c is not None else "" for c in row]
                for idx, h in enumerate(headers):
                    if h in ("company", "organization", "employer"):
                        comp_idx = idx
                    elif h in ("role", "role focus", "position", "title"):
                        role_idx = idx
                continue
            company = str(row[comp_idx]).strip() if len(row) > comp_idx and row[comp_idx] else ""
            role = str(row[role_idx]).strip() if len(row) > role_idx and row[role_idx] else ""
            norm_comp = normalize_company_name(company)
            if norm_comp:
                applied.append((norm_comp, normalize_job_title(role)))
        wb.close()
        return applied

    def _check_duplicate_applied(
        self,
        *,
        url: str,
        company: str,
        role: str = "",
        job_location: str = "",
        ats_provider: str = "",
        ats_job_id: str = "",
    ) -> tuple[str, str]:
        """Return (kind, reason): 'NONE' | 'EXACT_DUPLICATE' | 'DIFFERENT_ROLE_SAME_COMPANY'."""
        norm_comp = normalize_company_name(company)
        norm_role = normalize_job_title(role)
        norm_loc = normalize_job_title(job_location)
        norm_url = normalize_url(url)

        if self.settings.db_path.exists():
            with get_conn(self.settings.db_path) as conn:
                rows = conn.execute(
                    """
                    SELECT id, url, company, role, job_location, ats_provider, ats_job_id
                    FROM jobs
                    WHERE status IN ('APPLIED_FORM', 'APPLIED_EMAIL')
                    """
                ).fetchall()
            same_company_rows = []
            for r in rows:
                r_url = normalize_url(str(r["url"] or ""))
                if norm_url and r_url and norm_url == r_url:
                    return "EXACT_DUPLICATE", f"Duplicate application: {company or url} already marked applied (matching URL)."
                if ats_provider and ats_job_id and str(r["ats_provider"] or "").lower() == ats_provider.lower() and str(r["ats_job_id"] or "") == ats_job_id:
                    return "EXACT_DUPLICATE", f"Duplicate application: {company or url} already marked applied (matching ATS ID)."
                r_comp = normalize_company_name(str(r["company"] or ""))
                if norm_comp and r_comp == norm_comp:
                    same_company_rows.append(r)

            if same_company_rows:
                for r in same_company_rows:
                    r_role = normalize_job_title(str(r["role"] or ""))
                    r_loc = normalize_job_title(str(r["job_location"] or ""))
                    same_loc = (not norm_loc) or (not r_loc) or (norm_loc == r_loc)
                    if not norm_role or not r_role:
                        if same_loc:
                            return "EXACT_DUPLICATE", f"Duplicate application: {company or url} already marked applied."
                    elif (norm_role == r_role or SequenceMatcher(None, norm_role, r_role).ratio() >= 0.92) and same_loc:
                        return "EXACT_DUPLICATE", f"Duplicate application: {company or url} ({role}) already marked applied."
                prev_roles = ", ".join(str(r["role"] or "unknown role") for r in same_company_rows[:2])
                return (
                    "DIFFERENT_ROLE_SAME_COMPANY",
                    f"Different role/requisition at previously applied company {company} (previous: {prev_roles}); routed to MANUAL_REVIEW.",
                )

        if norm_comp:
            xlsx_matches = [r for c, r in self._applied_records_xlsx if c == norm_comp]
            if xlsx_matches:
                for xr in xlsx_matches:
                    if not norm_role or not xr or norm_role == xr or SequenceMatcher(None, norm_role, xr).ratio() >= 0.92:
                        return "EXACT_DUPLICATE", f"Duplicate application: {company or url} already marked applied in tracker."
                return (
                    "DIFFERENT_ROLE_SAME_COMPANY",
                    f"Different role/requisition at previously applied company {company} (tracker: {xlsx_matches[0]}); routed to MANUAL_REVIEW.",
                )
        return "NONE", ""

    def _is_duplicate_applied(self, url: str, company: str, role: str = "") -> bool:
        kind, _ = self._check_duplicate_applied(url=url, company=company, role=role)
        return kind != "NONE"

    def _check_placeholders(self, texts: Iterable[str]) -> list[str]:
        errors: list[str] = []
        combined = "\n".join(texts)
        for pat in PLACEHOLDER_PATTERNS:
            if pat.search(combined):
                errors.append(f"Placeholder detected matching pattern: {pat.pattern}")
        return errors

    def _check_hr_email(
        self,
        hr_email: str,
        url: str = "",
        *,
        email_evidence: str = "",
        email_source_url: str = "",
        manual_verified: bool = False,
    ) -> tuple[list[str], bool, int | None]:
        if not hr_email:
            return [], False, None
        if is_blacklisted_bounce_email(hr_email, self.settings.db_path):
            clean_email = normalize_email(hr_email)
            return [
                f"Invalid/bounced HR email routed to MANUAL_REVIEW: {clean_email} (Email previously bounced or marked invalid: {clean_email}; email_quality_score=0/100)"
            ], True, 0
        quality_score = email_quality_score(hr_email, check_mx=True, use_cache=True)
        has_direct_form = url.strip().startswith(("http://", "https://")) and is_non_application_url(url) is None
        res = verify_email(
            hr_email,
            source_url=email_source_url or url or "",
            evidence=email_evidence,
            db_path=self.settings.db_path,
            check_mx=True,
            use_cache=True,
            manual_verified=manual_verified,
        )
        if is_placeholder_or_generic_email(hr_email):
            is_generic_cls = res.classification == CLASS_PUBLISHED_GENERIC
            return [
                f"Blocked placeholder/generic HR email ({res.email}, email_quality_score={quality_score}/100)"
            ], is_generic_cls and not has_direct_form, quality_score
        if res.classification == CLASS_BOUNCED:
            return [
                f"Invalid/bounced HR email routed to MANUAL_REVIEW: {res.email} ({res.error}; email_quality_score={quality_score}/100)"
            ], True, quality_score
        if res.classification == CLASS_INVALID:
            return [
                f"Invalid HR email ({res.classification}, mx={res.mx_status}, email_quality_score={quality_score}/100): {res.email} - {res.error}"
            ], False, quality_score
        if quality_score < 50:
            is_generic_cls = res.classification == CLASS_PUBLISHED_GENERIC
            return [
                f"Low-quality HR email rejected (email_quality_score={quality_score}/100 < 50, {res.classification}): {res.email}"
            ], is_generic_cls and not has_direct_form, quality_score
        if res.classification == CLASS_VERIFIED_RECRUITING and res.send_allowed:
            return [], False, quality_score
        if res.classification == CLASS_PUBLISHED_GENERIC:
            if has_direct_form:
                return [], False, quality_score
            return [
                f"Generic role mailbox ({res.classification}, email_quality_score={quality_score}/100) routed to MANUAL_REVIEW: {res.email}"
            ], True, quality_score
        # UNVERIFIED (including temporary DNS failures, timeouts, SERVFAIL, unknown local-part)
        if has_direct_form:
            return [], False, quality_score
        return [
            f"Unverified HR email ({res.classification}, mx={res.mx_status}, email_quality_score={quality_score}/100) routed to MANUAL_REVIEW: {res.email} - {res.error}"
        ], True, quality_score

    def _gemini_factuality_audit(self, resume_text: str, draft: TailoredApplication) -> list[str]:
        if not self.settings.gemini_api_key:
            return []
        client = genai.Client(api_key=self.settings.gemini_api_key)
        prompt = f"""
Audit the following application message and cold email against the candidate's actual resume.
Flag ANY invented years of experience, fake companies, unverified metrics, or skills not in the resume.

RESUME:
{resume_text}

Return JSON with exact keys: {{"is_factual": true/false, "issues": ["..."]}}.

APPLICATION MESSAGE:
{draft.application_message}

EMAIL SUBJECT:
{draft.email_subject}

EMAIL BODY:
{draft.email_body}
""".strip()
        text = call_gemini_with_retry(
            client,
            model="gemini-3.5-flash-lite",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.0,
            ),
        )
        audit = FactualityAudit(**json.loads(text))
        return audit.issues if not audit.is_factual else []

    def review(
        self,
        *,
        url: str,
        company: str,
        hr_email: str,
        draft: TailoredApplication,
        resume_text: str,
        run_llm_audit: bool = True,
        role: str = "",
        job_location: str = "",
        ats_provider: str = "",
        ats_job_id: str = "",
        email_evidence: str = "",
        email_source_url: str = "",
        manual_verified: bool = False,
    ) -> QAResult:
        errors: list[str] = []
        route_manual_review = False

        # 1. Verified PDF attachment check
        pdf = self.settings.resume_pdf_path
        if not pdf.exists() or pdf.stat().st_size == 0 or pdf.suffix.lower() != ".pdf":
            errors.append(f"Resume PDF missing, empty, or invalid extension: {pdf}")

        # 2. User-excluded companies, duplicate, invalid/bounced & 30-day cooldown check
        from config import EXCLUDED_COMPANIES

        comp_low = (company or "").lower()
        if any(ex in comp_low for ex in EXCLUDED_COMPANIES):
            errors.append(f"Excluded company by user preference: {company}")
        dup_kind, dup_reason = self._check_duplicate_applied(
            url=url,
            company=company,
            role=role,
            job_location=job_location,
            ats_provider=ats_provider,
            ats_job_id=ats_job_id,
        )
        if dup_kind == "EXACT_DUPLICATE":
            errors.append(dup_reason)
        elif dup_kind == "DIFFERENT_ROLE_SAME_COMPANY":
            errors.append(dup_reason)
            route_manual_review = True
        if hr_email and is_domain_in_cooldown(self.settings.db_path, hr_email=hr_email, company=company, days=30):
            errors.append(f"30-day domain/company send cooldown active for {hr_email or company}")
            if dup_kind != "EXACT_DUPLICATE":
                route_manual_review = True

        # 3. HR email & URL validation
        email_errs, email_manual, email_score = self._check_hr_email(
            hr_email,
            url=url,
            email_evidence=email_evidence,
            email_source_url=email_source_url,
            manual_verified=manual_verified,
        )
        errors.extend(email_errs)
        if email_manual:
            route_manual_review = True
        url_block = is_non_application_url(url)
        if url_block and (not hr_email or is_generic_hr_email(hr_email)):
            errors.append(url_block)

        # 4. Placeholder & spam-token check
        errors.extend(
            self._check_placeholders([draft.application_message, draft.email_subject, draft.email_body])
        )
        subj = draft.email_subject.strip()
        body = draft.email_body.replace("\r\n", "\n").replace("\r", "\n").strip()
        if any(c.isalpha() for c in subj) and subj == subj.upper():
            errors.append("Email subject must not be ALL-CAPS.")
        if SPAM_TOKEN_RE.search(subj) or SPAM_TOKEN_RE.search(body):
            errors.append("Email subject/body contains spam-like tokens.")

        # 5. Length & required email body content checks (multi-line bodies supported)
        if not subj or len(subj) >= 90:
            errors.append("Email subject must be non-empty and under 90 characters.")
        if not (20 <= len(draft.application_message.strip()) <= 900):
            errors.append("Form pitch must be concise and readable (20-900 chars).")
        if len(body) < 80 or "\n" not in body:
            errors.append("Email body must be formatted across multiple lines/paragraphs.")

        if not ROLE_KEYWORD_RE.search(body):
            errors.append("Email body must mention the target role (Flutter/Android/Mobile).")
        if not (FLUTTER_RE.search(body) and EXPERIENCE_OR_JOINER_RE.search(body)):
            errors.append("Email body must include 1-year Flutter / immediate-joiner (or Jan 2027) summary.")
        if not PORTFOLIO_LINK_RE.search(body):
            errors.append("Email body must include portfolio/GitHub/LinkedIn link.")

        # 6. Gemini factuality audit (only if deterministic checks passed or if requested)
        if run_llm_audit and not errors:
            try:
                errors.extend(self._gemini_factuality_audit(resume_text, draft))
            except Exception as exc:
                errors.append(f"Gemini factuality audit failed: {exc}")

        score_note = f"email_quality_score={email_score}/100" if email_score is not None else ""
        if not errors:
            return QAResult(
                approved=True,
                errors=[],
                severity="NONE",
                manual_review=False,
                email_quality_score=email_score,
                qa_notes=score_note,
            )
        severity = (
            "HIGH"
            if any(
                k in e
                for e in errors
                for k in ("Duplicate", "Resume PDF", "email", "Blocked ", "MANUAL_REVIEW", "cooldown")
            )
            else "MEDIUM"
        )
        notes = "; ".join(errors)
        if score_note and score_note not in notes:
            notes = f"{notes}; {score_note}" if notes else score_note
        return QAResult(
            approved=False,
            errors=errors,
            severity=severity,
            manual_review=route_manual_review,
            email_quality_score=email_score,
            qa_notes=notes,
        )
