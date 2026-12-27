from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

BARRIER_OTP_MFA_RE = re.compile(
    r"\b(one[\s-]?time\s+password|otp|verification\s+code|enter\s+the\s+code|two[\s-]?factor|2fa|mfa|authenticator)\b",
    re.IGNORECASE,
)
BARRIER_LEGAL_RE = re.compile(
    r"\b(work\s+authorization|visa\s+sponsorship|legally\s+authorized|equal\s+employment\s+opportunity|"
    r"veteran\s+status|disability\s+status|race\s*/?\s*ethnicity|background\s+check\s+consent|"
    r"i\s+certify\s+that|felony|criminal\s+conviction)\b",
    re.IGNORECASE,
)
STRICT_CONFIRM_URL_RE = re.compile(
    r"(/thank[-_]?you|/confirmation|/submitted|/applied|/success)(/|$|\?)",
    re.IGNORECASE,
)
AUTH_REDIRECT_RE = re.compile(r"(/login|/signin|/sign-in|/auth|/sso)(/|$|\?)", re.IGNORECASE)


@dataclass
class FormBarrierReport:
    blocked: bool = False
    barrier_type: str = ""  # CAPTCHA | OTP_MFA | AUTH_WALL | LEGAL_DECLARATION | MISSING_REQUIRED | ""
    reasons: list[str] = field(default_factory=list)


def detect_text_barriers(page_text: str) -> FormBarrierReport:
    """Detect human-only barriers (OTP/MFA, legal/EEO declarations, work authorization)."""
    text = page_text or ""
    reasons: list[str] = []
    btype = ""
    if BARRIER_OTP_MFA_RE.search(text):
        btype = "OTP_MFA"
        reasons.append("OTP / MFA verification prompt detected")
    if BARRIER_LEGAL_RE.search(text):
        if not btype:
            btype = "LEGAL_DECLARATION"
        reasons.append("Legal / EEO / work-authorization declaration requires explicit user input")
    return FormBarrierReport(blocked=bool(reasons), barrier_type=btype, reasons=reasons)


def is_confirmed_submission(url_before: str, url_after: str, body_text: str, confirmation_re: re.Pattern[str]) -> bool:
    """Tight confirmation check: rejects login/error redirects even if URL changed."""
    after = (url_after or "").strip()
    if AUTH_REDIRECT_RE.search(after):
        return False
    if confirmation_re.search(body_text or ""):
        return True
    if after != (url_before or "").strip() and STRICT_CONFIRM_URL_RE.search(after):
        return True
    return False


class ATSFormAdapter:
    name: str = "generic"
    supports_multi_step: bool = True

    def matches(self, url: str) -> bool:
        return True

    def field_selectors(self) -> dict[str, list[str]]:
        return {
            "name": ["input[name*='name' i]", "input[id*='name' i]", "input[placeholder*='name' i]"],
            "email": ["input[type='email']", "input[name*='email' i]", "input[id*='email' i]"],
            "phone": ["input[type='tel']", "input[name*='phone' i]", "input[id*='phone' i]"],
            "linkedin": ["input[name*='linkedin' i]", "input[placeholder*='linkedin' i]"],
            "github": ["input[name*='github' i]", "input[placeholder*='github' i]"],
            "portfolio": ["input[name*='portfolio' i]", "input[name*='website' i]"],
            "message": ["textarea[name*='cover' i]", "textarea[name*='message' i]", "textarea"],
            "resume": ["input[type='file']"],
            "next_step": ["button:has-text('Next')", "button:has-text('Continue')"],
        }


class GreenhouseAdapter(ATSFormAdapter):
    name = "greenhouse"

    def matches(self, url: str) -> bool:
        host = (urllib.parse.urlparse(url or "").netloc or "").lower()
        return "greenhouse.io" in host

    def field_selectors(self) -> dict[str, list[str]]:
        base = super().field_selectors()
        base["first_name"] = ["#first_name", "input[name*='first_name' i]"]
        base["last_name"] = ["#last_name", "input[name*='last_name' i]"]
        base["email"] = ["#email", "input[type='email']"]
        base["phone"] = ["#phone", "input[type='tel']"]
        return base


class LeverAdapter(ATSFormAdapter):
    name = "lever"

    def matches(self, url: str) -> bool:
        host = (urllib.parse.urlparse(url or "").netloc or "").lower()
        return "jobs.lever.co" in host

    def field_selectors(self) -> dict[str, list[str]]:
        base = super().field_selectors()
        base["name"] = ["input[name='name']", "input[placeholder*='Full name' i]"]
        base["email"] = ["input[name='email']", "input[type='email']"]
        base["phone"] = ["input[name='phone']", "input[type='tel']"]
        base["linkedin"] = ["input[name='urls[LinkedIn]']", "input[name*='linkedin' i]"]
        base["github"] = ["input[name='urls[GitHub]']", "input[name*='github' i]"]
        base["portfolio"] = ["input[name='urls[Portfolio]']", "input[name*='portfolio' i]"]
        return base


class AshbyAdapter(ATSFormAdapter):
    name = "ashby"

    def matches(self, url: str) -> bool:
        host = (urllib.parse.urlparse(url or "").netloc or "").lower()
        return "jobs.ashbyhq.com" in host


class SmartRecruitersAdapter(ATSFormAdapter):
    name = "smartrecruiters"

    def matches(self, url: str) -> bool:
        host = (urllib.parse.urlparse(url or "").netloc or "").lower()
        return "smartrecruiters.com" in host


class KekaAdapter(ATSFormAdapter):
    name = "keka"

    def matches(self, url: str) -> bool:
        host = (urllib.parse.urlparse(url or "").netloc or "").lower()
        return host.endswith(".keka.com")


class GenericFormAdapter(ATSFormAdapter):
    name = "generic"


_ADAPTERS: tuple[ATSFormAdapter, ...] = (
    GreenhouseAdapter(),
    LeverAdapter(),
    AshbyAdapter(),
    SmartRecruitersAdapter(),
    KekaAdapter(),
    GenericFormAdapter(),
)


def detect_adapter(url: str) -> ATSFormAdapter:
    for adapter in _ADAPTERS:
        if adapter.matches(url):
            return adapter
    return GenericFormAdapter()
