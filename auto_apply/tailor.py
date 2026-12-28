from __future__ import annotations

import json
import logging
import textwrap
import time
from pathlib import Path

from google import genai
from google.genai import types
from pydantic import BaseModel, Field, field_validator, model_validator
from pypdf import PdfReader

from config import Settings

logger = logging.getLogger(__name__)


class _TailoredApplicationGeminiSchema(BaseModel):
    match_score: int = Field(..., ge=1, le=10, description="Fit score 1-10 for 0-2 yr Flutter/Android roles.")
    should_apply: bool = Field(..., description="False if senior 4+ yrs or unrelated stack.")
    skip_reason: str = Field(default="", description="Reason if should_apply is False.")
    application_message: str = Field(
        ...,
        description="Short, natural 3-4 line application message highlighting immediate joining and real shipped apps.",
    )
    email_subject: str = Field(default="", description="Crisp cold-email subject line.")
    email_body: str = Field(
        ...,
        description=(
            "Well-formatted multi-paragraph cold email body using blank lines between sections "
            "and '- ' bullet points for the 3 highlights (never a single wall-of-text paragraph)."
        ),
    )
    cover_letter: str = Field(default="", description="Optional structured cover letter based strictly on resume facts.")


def fallback_email_subject(role: str = "", applicant_name: str = "") -> str:
    """Return a deterministic fallback email subject when email_subject is missing or empty."""
    role_clean = (role or "").strip()
    name_clean = (applicant_name or "").strip()
    if role_clean and name_clean:
        return f"Application for {role_clean} - {name_clean}"
    if role_clean:
        return f"Application for {role_clean}"
    if name_clean:
        return f"Job Application - {name_clean}"
    return "Job Application"


class TailoredApplication(_TailoredApplicationGeminiSchema):
    application_answers: dict[str, str] = Field(
        default_factory=dict,
        description="Verified candidate answers only; unknown answers must remain omitted or UNKNOWN.",
    )

    @field_validator("email_subject", mode="before")
    @classmethod
    def _coerce_email_subject(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value)

    @model_validator(mode="after")
    def _ensure_email_subject(self) -> TailoredApplication:
        self.email_subject = self.email_subject.strip()
        if not self.email_subject:
            role = (self.application_answers.get("role") or "").strip()
            applicant_name = (self.application_answers.get("applicant_name") or "").strip()
            if role and applicant_name:
                self.email_subject = fallback_email_subject(role, applicant_name)
        return self


def build_verified_application_answers(settings: Settings) -> dict[str, str]:
    """Return strictly verified candidate answers without inventing salary, legal, or employment data."""
    return {
        "applicant_name": settings.applicant_name,
        "applicant_email": settings.applicant_email,
        "applicant_phone": settings.applicant_phone,
        "experience_years": settings.experience_years,
        "notice_period": settings.notice_period,
        "github_url": settings.github_url,
        "linkedin_url": settings.linkedin_url,
        "portfolio_url": settings.portfolio_url,
        "resume_file": settings.resume_pdf_path.name,
        "salary_expectation": "UNKNOWN",
        "work_authorization_legal": "UNKNOWN",
    }


def generate_cover_letter_text(
    settings: Settings,
    *,
    company: str,
    role: str,
    draft: TailoredApplication,
) -> str:
    """Create a clean plain-text cover letter from verified resume/draft content without fabricating facts."""
    if draft.cover_letter.strip():
        return draft.cover_letter.strip()
    comp = company.strip() or "Hiring Team"
    role_title = role.strip() or "Flutter Developer"
    return "\n".join(
        [
            f"Cover Letter — {role_title} at {comp}",
            "",
            f"Dear {comp} Hiring Team,",
            "",
            draft.application_message.strip(),
            "",
            draft.email_body.strip(),
            "",
            f"Resume Attached: {settings.resume_pdf_path.name}",
            f"Experience: {settings.experience_years} year | Notice Period: {settings.notice_period}",
        ]
    ).strip()


def generate_cover_letter_pdf(text: str, out_path: Path) -> Path:
    """Render a minimal single-page valid PDF 1.4 document cleanly offline (no external dependencies)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw_lines = []
    for para in (text or "").replace("\r\n", "\n").splitlines():
        if not para.strip():
            raw_lines.append("")
        else:
            raw_lines.extend(textwrap.wrap(para, width=88, replace_whitespace=False) or [""])
    lines = raw_lines[:56]

    def _pdf_esc(s: str) -> str:
        safe = s.encode("latin-1", "replace").decode("latin-1")
        return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    stream_cmds = ["BT", "/F1 10 Tf", "50 760 Td", "13 TL"]
    for idx, line in enumerate(lines):
        if idx == 0:
            stream_cmds.append(f"({_pdf_esc(line)}) Tj")
        else:
            stream_cmds.append(f"T* ({_pdf_esc(line)}) Tj")
    stream_cmds.append("ET")
    stream_bytes = "\n".join(stream_cmds).encode("latin-1")

    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(stream_bytes)} >>\nstream\n".encode("latin-1") + stream_bytes + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    out_path.write_bytes(bytes(out))
    return out_path


def extract_resume_text(pdf_path: Path) -> str:
    if not pdf_path.exists():
        raise FileNotFoundError(f"Resume PDF not found: {pdf_path}")
    reader = PdfReader(str(pdf_path))
    pages = [page.extract_text() or "" for page in reader.pages]
    return "\n".join(pages).strip()


def call_gemini_with_retry(
    client: genai.Client,
    *,
    model: str,
    contents: str,
    config: types.GenerateContentConfig,
    max_retries: int = 3,
) -> str:
    delay = 2.0
    for attempt in range(max_retries + 1):
        try:
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
            return response.text
        except Exception as exc:
            msg = str(exc)
            if attempt < max_retries and ("503" in msg or "429" in msg or "UNAVAILABLE" in msg):
                logger.warning("Gemini transient error (%s). Retrying in %.1fs...", msg[:80], delay)
                time.sleep(delay)
                delay *= 2
                continue
            raise
    raise RuntimeError("Unreachable")


def tailor_job(
    settings: Settings,
    *,
    resume_text: str,
    company: str,
    role: str,
    job_url: str,
    job_snippet: str = "",
) -> TailoredApplication:
    if not settings.gemini_api_key:
        raise ValueError("GEMINI_API_KEY is missing in .env")

    client = genai.Client(api_key=settings.gemini_api_key)
    prompt = f"""
You are helping {settings.applicant_name} apply for a job.
Use ONLY the facts from the resume below. NEVER invent experience, companies, metrics, or skills.
Target experience level: 0-2 years (auto-skip senior 4+ year roles by setting should_apply=false).
Availability / Notice period: State "Available to join from 1 January 2027" (do NOT say "join immediately" without mentioning 1 January 2027, to match the resume).
Projects vs Internships: Clearly distinguish internship work (Pixovo at PrintDeed; TechyPanther) from personal/open-source projects (Go Retail POS, My Revolt, CineVault OS, pub.dev packages).
Location & availability: Based in Ahmedabad, open to relocating anywhere in India, and available for remote work or freelance projects worldwide.

RESUME:
{resume_text}

JOB DETAILS:
Company: {company or 'Unknown'}
Role: {role or 'Flutter / Mobile Developer'}
URL: {job_url}
Snippet: {job_snippet[:1500]}

Return structured JSON matching the schema:
- match_score: 1-10
- should_apply: true/false
- skip_reason: short reason if false
- application_message: 3-4 natural, human-sounding lines highlighting availability from 1 January 2027 and real shipped apps/projects (e.g., Pixovo at PrintDeed, Go Retail POS project, 6 pub.dev packages)
- email_subject: REQUIRED non-empty crisp subject line (under 90 chars, no ALL-CAPS, no spam tokens)
- email_body: a clean, scannable multi-paragraph plain-text email using blank lines (\\n\\n) between every section — NEVER a single wall-of-text paragraph. Follow this exact structure:
  1. Greeting: `Hi <Company/Hiring Team>,`
  2. Short 1-2 line opening tailored to the company and role.
  3. Exactly 3 concise bullet points (each starting with `- `) highlighting only verified resume facts relevant to the role:
     - 1 year of Flutter/Dart production experience across internship work (Pixovo at PrintDeed, Masafi, Erina Paper / `go_retail_now` — use only what is in the resume)
     - Technical strengths such as Shorebird OTA, Firebase, REST APIs, and clean state management/architecture
     - 6 published pub.dev packages and shipped apps/open-source work
  4. 1-2 line availability & CTA (available to join from 1 January 2027 / immediate discussion, open to Ahmedabad, Gandhinagar, GIFT City, or Remote roles).
  5. Links on separate lines (GitHub: {settings.github_url}, Portfolio: {settings.portfolio_url}, LinkedIn: {settings.linkedin_url}) followed by a clean sign-off:
     `Best regards,`
     `{settings.applicant_name}`
     `{settings.applicant_phone}`
""".strip()

    text = call_gemini_with_retry(
        client,
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.3,
        ),
    )
    data = json.loads(text)
    if data.get("skip_reason") is None:
        data["skip_reason"] = ""
    if data.get("cover_letter") is None:
        data["cover_letter"] = ""
    if data.get("application_answers") is None:
        data["application_answers"] = {}
    if not str(data.get("email_subject") or "").strip():
        data["email_subject"] = fallback_email_subject(
            role or "Flutter / Mobile Developer",
            settings.applicant_name,
        )
        logger.warning(
            "Gemini omitted email_subject for %s (%s); using fallback subject: %s",
            company or "Unknown",
            role or "Unknown",
            data["email_subject"],
        )
    return TailoredApplication(**data)
