from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import logging
import threading

from google import genai
from google.genai import types

from config import Settings
from tailor import TailoredApplication, call_gemini_with_retry, extract_resume_text, tailor_job

logger = logging.getLogger(__name__)

_CACHE_MAXSIZE = 1000


@dataclass(frozen=True)
class _CacheEntry:
    job_id: int | None
    company: str
    role: str
    draft: TailoredApplication


def _normalize_text(value: str) -> str:
    return " ".join((value or "").strip().lower().split())


def _text_hash(value: str) -> str:
    return hashlib.sha256(_normalize_text(value).encode("utf-8")).hexdigest()[:16]


def score_draft_quality(draft: TailoredApplication) -> int:
    """Return a 0-100 heuristic quality score for a TailoredApplication draft."""
    score = 0

    subject = (draft.email_subject or "").strip()
    if subject:
        score += 20 if len(subject) <= 90 else 12

    body_len = len((draft.email_body or "").strip())
    if body_len >= 200:
        score += 35
    elif body_len >= 100:
        score += 25
    elif body_len >= 40:
        score += 15
    elif body_len > 0:
        score += 5

    msg_len = len((draft.application_message or "").strip())
    if msg_len >= 80:
        score += 25
    elif msg_len >= 40:
        score += 18
    elif msg_len > 0:
        score += 10

    match_score = max(0, min(10, int(getattr(draft, "match_score", 0) or 0)))
    score += match_score * 2

    return max(0, min(100, score))


class TailorAgent:
    """Scores job fit and drafts tailored form pitches & cold emails strictly from resume facts."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._resume_text: str | None = None
        self._cache_lock = threading.RLock()
        self._draft_cache: OrderedDict[tuple[int | None, str, str, str, str, str], _CacheEntry] = OrderedDict()

    @property
    def resume_text(self) -> str:
        if self._resume_text is None:
            self._resume_text = extract_resume_text(self.settings.resume_pdf_path)
        return self._resume_text

    def _context_fingerprint(self) -> str:
        """Hash of candidate resume + profile fields that affect generated draft content."""
        parts = "|".join(
            [
                self.resume_text,
                self.settings.applicant_name,
                self.settings.applicant_phone,
                self.settings.notice_period,
                self.settings.experience_years,
                self.settings.github_url,
                self.settings.linkedin_url,
                self.settings.portfolio_url,
            ]
        )
        return hashlib.sha256(parts.encode("utf-8")).hexdigest()[:16]

    def _put_cache(
        self,
        key: tuple[int | None, str, str, str, str, str],
        *,
        job_id: int | None,
        company: str,
        role: str,
        draft: TailoredApplication,
    ) -> None:
        entry = _CacheEntry(
            job_id=job_id,
            company=company,
            role=role,
            draft=draft.model_copy(deep=True),
        )
        with self._cache_lock:
            if key in self._draft_cache:
                self._draft_cache.move_to_end(key)
            self._draft_cache[key] = entry
            while len(self._draft_cache) > _CACHE_MAXSIZE:
                self._draft_cache.popitem(last=False)

    def draft(
        self,
        *,
        company: str,
        role: str,
        job_url: str,
        job_snippet: str = "",
        job_id: int | None = None,
    ) -> TailoredApplication:
        company_norm = _normalize_text(company)
        role_norm = _normalize_text(role)
        url_norm = _normalize_text(job_url)
        cache_key = (
            job_id,
            company_norm,
            role_norm,
            url_norm,
            _text_hash(job_snippet),
            self._context_fingerprint(),
        )

        with self._cache_lock:
            cached_entry = self._draft_cache.get(cache_key)
            if cached_entry is not None:
                self._draft_cache.move_to_end(cache_key)
                draft = cached_entry.draft.model_copy(deep=True)
                quality = score_draft_quality(draft)
                logger.info(
                    "TailorAgent exact cache hit for job_id=%s company=%r role=%r quality=%d/100",
                    job_id,
                    company,
                    role,
                    quality,
                )
                return draft

        draft = tailor_job(
            self.settings,
            resume_text=self.resume_text,
            company=company,
            role=role,
            job_url=job_url,
            job_snippet=job_snippet,
        )
        self._put_cache(
            cache_key,
            job_id=job_id,
            company=company,
            role=role,
            draft=draft,
        )
        quality = score_draft_quality(draft)
        logger.info(
            "TailorAgent drafted new application for job_id=%s company=%r role=%r quality=%d/100",
            job_id,
            company,
            role,
            quality,
        )
        return draft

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
