from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from difflib import SequenceMatcher
import hashlib
import json
import logging
import re
import threading

from google import genai
from google.genai import types

from config import Settings
from tailor import TailoredApplication, call_gemini_with_retry, extract_resume_text, tailor_job

logger = logging.getLogger(__name__)

_CACHE_MAXSIZE = 1000
_SIMILARITY_THRESHOLD = 0.80


@dataclass(frozen=True)
class _CacheEntry:
    company: str
    role: str
    company_norm: str
    role_norm: str
    target_norm: str
    draft: TailoredApplication


def _normalize_text(value: str) -> str:
    return " ".join((value or "").strip().lower().split())


def _snippet_hash(job_snippet: str) -> str:
    return hashlib.sha256(_normalize_text(job_snippet).encode("utf-8")).hexdigest()[:16]


def _replace_reference(text: str, old_value: str, new_value: str) -> str:
    if not text or not old_value or not new_value:
        return text
    if _normalize_text(old_value) == _normalize_text(new_value):
        return text
    pattern = re.compile(rf"(?<!\w){re.escape(old_value.strip())}(?!\w)", re.IGNORECASE)
    return pattern.sub(lambda _: new_value.strip(), text)


def _adapt_cloned_draft(
    cached: TailoredApplication,
    *,
    old_company: str,
    new_company: str,
    old_role: str,
    new_role: str,
) -> TailoredApplication:
    cloned = cached.model_copy(deep=True)
    for field_name in ("email_subject", "email_body", "application_message", "cover_letter", "skip_reason"):
        value = getattr(cloned, field_name, "")
        if value:
            value = _replace_reference(value, old_company, new_company)
            value = _replace_reference(value, old_role, new_role)
            setattr(cloned, field_name, value)
    if cloned.application_answers:
        if "company" in cloned.application_answers and new_company.strip():
            cloned.application_answers["company"] = new_company.strip()
        if "role" in cloned.application_answers and new_role.strip():
            cloned.application_answers["role"] = new_role.strip()
    return TailoredApplication(**cloned.model_dump())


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
        self._draft_cache: OrderedDict[tuple[str, str, str, str], _CacheEntry] = OrderedDict()

    @property
    def resume_text(self) -> str:
        if self._resume_text is None:
            self._resume_text = extract_resume_text(self.settings.resume_pdf_path)
        return self._resume_text

    def _put_cache(
        self,
        key: tuple[str, str, str, str],
        *,
        company: str,
        role: str,
        target_norm: str,
        draft: TailoredApplication,
    ) -> None:
        entry = _CacheEntry(
            company=company,
            role=role,
            company_norm=_normalize_text(company),
            role_norm=_normalize_text(role),
            target_norm=target_norm,
            draft=draft.model_copy(deep=True),
        )
        with self._cache_lock:
            if key in self._draft_cache:
                self._draft_cache.move_to_end(key)
            self._draft_cache[key] = entry
            while len(self._draft_cache) > _CACHE_MAXSIZE:
                self._draft_cache.popitem(last=False)

    def _find_similar_entry(
        self,
        *,
        company_norm: str,
        role_norm: str,
        target_norm: str,
    ) -> tuple[_CacheEntry, float] | None:
        if not target_norm:
            return None
        with self._cache_lock:
            entries = list(self._draft_cache.values())

        best_entry: _CacheEntry | None = None
        best_similarity = 0.0
        for entry in entries:
            company_sim = (
                SequenceMatcher(None, company_norm, entry.company_norm).ratio()
                if company_norm and entry.company_norm
                else 0.0
            )
            role_sim = (
                SequenceMatcher(None, role_norm, entry.role_norm).ratio()
                if role_norm and entry.role_norm
                else 0.0
            )
            if company_sim < _SIMILARITY_THRESHOLD and role_sim < _SIMILARITY_THRESHOLD:
                continue
            target_sim = SequenceMatcher(None, target_norm, entry.target_norm).ratio()
            if target_sim >= _SIMILARITY_THRESHOLD and target_sim > best_similarity:
                best_similarity = target_sim
                best_entry = entry

        if best_entry is None:
            return None
        return best_entry, best_similarity

    def draft(self, *, company: str, role: str, job_url: str, job_snippet: str = "") -> TailoredApplication:
        company_norm = _normalize_text(company)
        role_norm = _normalize_text(role)
        url_norm = _normalize_text(job_url)
        target_norm = _normalize_text(f"{role} {job_snippet}")
        cache_key = (company_norm, role_norm, url_norm, _snippet_hash(job_snippet))

        with self._cache_lock:
            cached_entry = self._draft_cache.get(cache_key)
            if cached_entry is not None:
                self._draft_cache.move_to_end(cache_key)
                draft = cached_entry.draft.model_copy(deep=True)
                quality = score_draft_quality(draft)
                logger.info(
                    "TailorAgent cache hit for company=%r role=%r quality=%d/100",
                    company,
                    role,
                    quality,
                )
                return draft

        similar = self._find_similar_entry(
            company_norm=company_norm,
            role_norm=role_norm,
            target_norm=target_norm,
        )
        if similar is not None:
            matched_entry, similarity = similar
            draft = _adapt_cloned_draft(
                matched_entry.draft,
                old_company=matched_entry.company,
                new_company=company,
                old_role=matched_entry.role,
                new_role=role,
            )
            self._put_cache(
                cache_key,
                company=company,
                role=role,
                target_norm=target_norm,
                draft=draft,
            )
            quality = score_draft_quality(draft)
            logger.info(
                "TailorAgent similarity reuse (similarity=%.2f) for company=%r role=%r quality=%d/100",
                similarity,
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
            company=company,
            role=role,
            target_norm=target_norm,
            draft=draft,
        )
        quality = score_draft_quality(draft)
        logger.info(
            "TailorAgent drafted new application for company=%r role=%r quality=%d/100",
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
