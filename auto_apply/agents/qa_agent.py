from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Iterable

import openpyxl
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from config import Settings
from db import get_conn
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
BLOCKED_EMAIL_PREFIXES = ("noreply@", "no-reply@", "support@", "admin@")


class FactualityAudit(BaseModel):
    is_factual: bool = Field(..., description="True only if all claims match the resume.")
    issues: list[str] = Field(default_factory=list, description="List of unsupported or invented claims.")


@dataclass
class QAResult:
    approved: bool
    errors: list[str]
    severity: str  # "NONE", "MEDIUM", "HIGH"

    def to_dict(self) -> dict:
        return {"approved": self.approved, "errors": self.errors, "severity": self.severity}


class QAAgent:
    """Zero-mistake gatekeeper running deterministic + Gemini factuality checks."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._applied_companies_xlsx = self._load_applied_from_xlsx()

    def _load_applied_from_xlsx(self) -> set[str]:
        applied: set[str] = set()
        path = self.settings.tracker_xlsx_path
        if not path.exists():
            return applied
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb[wb.sheetnames[0]]
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0:
                continue
            company = str(row[1]).strip().lower() if len(row) > 1 and row[1] else ""
            if company:
                applied.add(company)
        wb.close()
        return applied

    def _is_duplicate_applied(self, url: str, company: str) -> bool:
        if company and company.strip().lower() in self._applied_companies_xlsx:
            return True
        if not self.settings.db_path.exists():
            return False
        with get_conn(self.settings.db_path) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM jobs
                WHERE status IN ('APPLIED_FORM', 'APPLIED_EMAIL')
                  AND (url = ? OR (company != '' AND LOWER(company) = LOWER(?)))
                LIMIT 1
                """,
                (url.strip(), company.strip()),
            ).fetchone()
            return row is not None

    def _check_placeholders(self, texts: Iterable[str]) -> list[str]:
        errors: list[str] = []
        combined = "\n".join(texts)
        for pat in PLACEHOLDER_PATTERNS:
            if pat.search(combined):
                errors.append(f"Placeholder detected matching pattern: {pat.pattern}")
        return errors

    def _check_hr_email(self, hr_email: str) -> list[str]:
        if not hr_email:
            return []
        email = hr_email.strip().lower()
        if not EMAIL_RE.match(email):
            return [f"Malformed HR email: {hr_email}"]
        if email.startswith(BLOCKED_EMAIL_PREFIXES):
            return [f"Blocked generic/no-reply HR email: {hr_email}"]
        return []

    def _gemini_factuality_audit(self, resume_text: str, draft: TailoredApplication) -> list[str]:
        if not self.settings.gemini_api_key:
            return []
        client = genai.Client(api_key=self.settings.gemini_api_key)
        prompt = f"""
Audit the following application message and cold email against the candidate's actual resume.
Flag ANY invented years of experience, fake companies, unverified metrics, or skills not in the resume.

RESUME:
{resume_text}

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
                response_schema=FactualityAudit,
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
    ) -> QAResult:
        errors: list[str] = []

        # 1. Resume PDF exists and non-empty
        if not self.settings.resume_pdf_path.exists() or self.settings.resume_pdf_path.stat().st_size == 0:
            errors.append(f"Resume PDF missing or empty: {self.settings.resume_pdf_path}")

        # 2. Duplicate check
        if self._is_duplicate_applied(url, company):
            errors.append(f"Duplicate application: {company or url} already marked applied.")

        # 3. HR email validation
        errors.extend(self._check_hr_email(hr_email))

        # 4. Placeholder check
        errors.extend(
            self._check_placeholders([draft.application_message, draft.email_subject, draft.email_body])
        )

        # 5. Length checks
        if not draft.email_subject.strip() or len(draft.email_subject.strip()) >= 90:
            errors.append("Email subject must be non-empty and under 90 characters.")
        if not (20 <= len(draft.application_message.strip()) <= 900):
            errors.append("Form pitch must be concise and readable (20-900 chars).")

        # 6. Gemini factuality audit (only if deterministic checks passed or if requested)
        if run_llm_audit and not errors:
            try:
                errors.extend(self._gemini_factuality_audit(resume_text, draft))
            except Exception as exc:
                errors.append(f"Gemini factuality audit failed: {exc}")

        if not errors:
            return QAResult(approved=True, errors=[], severity="NONE")
        severity = "HIGH" if any("Duplicate" in e or "Resume PDF" in e or "email" in e.lower() for e in errors) else "MEDIUM"
        return QAResult(approved=False, errors=errors, severity=severity)
