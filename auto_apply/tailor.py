from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from pypdf import PdfReader

from config import Settings

logger = logging.getLogger(__name__)


class TailoredApplication(BaseModel):
    match_score: int = Field(..., ge=1, le=10, description="Fit score 1-10 for 0-2 yr Flutter/Android roles.")
    should_apply: bool = Field(..., description="False if senior 4+ yrs or unrelated stack.")
    skip_reason: str = Field(default="", description="Reason if should_apply is False.")
    application_message: str = Field(
        ...,
        description="Short, natural 3-4 line application message highlighting immediate joining and real shipped apps.",
    )
    email_subject: str = Field(..., description="Crisp cold-email subject line.")
    email_body: str = Field(..., description="Concise, human-sounding cold-email body.")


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
- email_subject: crisp subject line
- email_body: concise cold email body signed by {settings.applicant_name} ({settings.applicant_phone}, {settings.github_url})
""".strip()

    text = call_gemini_with_retry(
        client,
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=TailoredApplication,
            temperature=0.3,
        ),
    )
    data = json.loads(text)
    return TailoredApplication(**data)
