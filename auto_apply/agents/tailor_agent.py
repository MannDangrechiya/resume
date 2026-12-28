from __future__ import annotations

import json

from google import genai
from google.genai import types

from config import Settings
from tailor import TailoredApplication, call_gemini_with_retry, extract_resume_text, tailor_job


class TailorAgent:
    """Scores job fit and drafts tailored form pitches & cold emails strictly from resume facts."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._resume_text: str | None = None

    @property
    def resume_text(self) -> str:
        if self._resume_text is None:
            self._resume_text = extract_resume_text(self.settings.resume_pdf_path)
        return self._resume_text

    def draft(self, *, company: str, role: str, job_url: str, job_snippet: str = "") -> TailoredApplication:
        return tailor_job(
            self.settings,
            resume_text=self.resume_text,
            company=company,
            role=role,
            job_url=job_url,
            job_snippet=job_snippet,
        )

    def retry_with_feedback(
        self,
        *,
        company: str,
        role: str,
        job_url: str,
        draft: TailoredApplication,
        qa_errors: list[str],
    ) -> TailoredApplication:
        if not self.settings.gemini_api_key:
            raise ValueError("GEMINI_API_KEY is missing in .env")

        client = genai.Client(api_key=self.settings.gemini_api_key)
        prompt = f"""
Your previous application draft failed QA verification with these errors:
{chr(10).join(f'- {e}' for e in qa_errors)}

Fix ALL listed issues. Use ONLY facts from the resume below.
Do NOT use placeholders like [Company], [Role], [Name], YOUR_, TBD, or Lorem.
Keep email_subject under 90 characters and application_message concise (3-4 lines).
Preserve the clean multi-paragraph email_body format (greeting, 1-2 line opening, 3 '- ' bullet points, availability/CTA, links, clean sign-off) with blank lines between sections.

RESUME:
{self.resume_text}

JOB:
Company: {company or 'Unknown'}
Role: {role or 'Flutter / Mobile Developer'}
URL: {job_url}

PREVIOUS DRAFT:
{draft.model_dump_json(indent=2)}
""".strip()

        text = call_gemini_with_retry(
            client,
            model="gemini-3.5-flash-lite",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.2,
            ),
        )
        data = json.loads(text)
        if data.get("skip_reason") is None:
            data["skip_reason"] = ""
        if data.get("cover_letter") is None:
            data["cover_letter"] = ""
        if data.get("application_answers") is None:
            data["application_answers"] = {}
        return TailoredApplication(**data)
