from __future__ import annotations

import logging
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path

from bs4 import BeautifulSoup, Comment

try:
    import dns.exception
    import dns.name
    import dns.resolver
except ImportError:  # pragma: no cover - surfaced clearly at runtime
    dns = None  # type: ignore[assignment]

from db import _ist_now, is_blocked_email_domain, is_email_invalid

# Classification outcomes (strictly distinguishes MX routing from mailbox proof)
CLASS_VERIFIED_RECRUITING = "VERIFIED_RECRUITING"
CLASS_PUBLISHED_GENERIC = "PUBLISHED_GENERIC"
CLASS_UNVERIFIED = "UNVERIFIED"
CLASS_INVALID = "INVALID"
CLASS_BOUNCED = "BOUNCED"

STRICT_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._%+-]*[A-Za-z0-9])?@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,24}$"
)
EMAIL_FIND_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}\b")

logger = logging.getLogger(__name__)

# Placeholder and generic local-part pattern blocked by is_valid_email / QA gate
PLACEHOLDER_OR_GENERIC_EMAIL_RE = re.compile(
    r"^(name|john|johndoe|test|user|example|info|contact|ceo|admin)@",
    re.IGNORECASE,
)
PLACEHOLDER_ONLY_EMAIL_RE = re.compile(
    r"^(name|john|johndoe|test|user|example)@",
    re.IGNORECASE,
)
FREE_WEBMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "yahoo.com",
        "yahoo.co.in",
        "hotmail.com",
        "outlook.com",
        "live.com",
        "aol.com",
        "icloud.com",
        "protonmail.com",
        "proton.me",
        "mail.com",
        "yandex.com",
        "zoho.com",
        "rediffmail.com",
    }
)
ESTABLISHED_TLDS = frozenset(
    {
        "com",
        "in",
        "org",
        "net",
        "io",
        "ai",
        "co",
        "dev",
        "tech",
        "edu",
        "gov",
        "app",
        "uk",
        "us",
        "de",
        "au",
        "ca",
        "sg",
    }
)

# Blocked placeholder / automated / non-hiring local-parts
HARD_BLOCKED_LOCAL_PARTS = frozenset(
    {
        "noreply",
        "no-reply",
        "no_reply",
        "donotreply",
        "do-not-reply",
        "mailer-daemon",
        "postmaster",
        "example",
        "name",
        "yourname",
        "your.name",
        "johndoe",
        "john.doe",
        "john",
        "janedoe",
        "jane.doe",
        "jane",
        "test",
        "user",
        "email",
        "sentry",
        "abuse",
        "privacy",
        "legal",
        "dpo",
        "security",
        "billing",
        "accounts",
        "finance",
        "helpdesk",
        "grievance",
        "customercare",
        "customer",
        "ethics",
        "compliance",
        "whistleblower",
        "press",
        "media",
        "investor",
        "investors",
        "analystrelations",
        "webmaster",
    }
)

BLOCKED_LOCAL_SUBSTRINGS = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "whistleblower",
    "customercare",
    "report2",
    "-sales",
    "sentry",
    "wixpress",
    "schema.org",
    "johndoe",
    "janedoe",
)

# Generic business mailboxes: may be stored as PUBLISHED_GENERIC, NEVER auto-sent as HR
GENERIC_LOCAL_PREFIXES = (
    "info",
    "admin",
    "sales",
    "support",
    "hello",
    "contact",
    "ceo",
    "office",
    "general",
    "enquiry",
    "enquiries",
    "inquiry",
    "inquiries",
    "biz",
    "business",
    "services",
    "marketing",
    "team",
)

# Explicit recruitment-specific local-parts
RECRUITING_LOCAL_EXACT = frozenset(
    {
        "hr",
        "hrs",
        "hrd",
        "hrteam",
        "career",
        "careers",
        "job",
        "jobs",
        "hiring",
        "hire",
        "talent",
        "talents",
        "recruit",
        "recruiting",
        "recruitment",
        "recruiter",
        "people",
        "peopleops",
        "join",
        "joinus",
        "apply",
        "application",
        "applications",
        "ta",
    }
)
RECRUITING_LOCAL_PREFIXES = (
    "hr.",
    "hr-",
    "hr_",
    "career.",
    "career-",
    "careers.",
    "careers-",
    "jobs.",
    "jobs-",
    "talent.",
    "talent-",
    "recruit",
    "hiring.",
    "hiring-",
)

BAD_ASSET_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".woff", ".woff2")
DEFAULT_DNS_TTL_SECONDS = 300.0
DEFAULT_DNS_TIMEOUT = 2.5
DEFAULT_DNS_LIFETIME = 4.0

_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE: dict[str, tuple[float, tuple[str, list[str], str]]] = {}

_EMAIL_VERIFICATION_CACHE_MAXSIZE = 10000
_CACHE_MISSING = object()
_EMAIL_VERIFICATION_CACHE_LOCK = threading.Lock()
_VERIFY_EMAIL_CACHE: OrderedDict[tuple[str, bool, bool], VerificationResult] = OrderedDict()
_IS_VALID_EMAIL_CACHE: OrderedDict[tuple[str, bool], bool] = OrderedDict()

_BOUNCE_BLACKLIST_LOCK = threading.Lock()
KNOWN_BOUNCE_BLACKLIST: set[str] = set()


@dataclass(frozen=True)
class VerificationResult:
    email: str
    domain: str
    classification: str
    send_allowed: bool
    mx_status: str
    mx_hosts: list[str] = field(default_factory=list)
    source_url: str = ""
    evidence: str = ""
    error: str = ""
    verified_at: str = ""
    extraction_method: str = ""
    recruiting_context: bool = False
    manual_verified: bool = False

    def to_db_kwargs(self) -> dict[str, object]:
        return {
            "company_domain": self.domain,
            "email_confidence": self.classification,
            "email_verified_at": self.verified_at,
            "email_mx_status": self.mx_status,
            "email_source_url": self.source_url,
            "email_evidence": self.evidence,
            "email_verify_error": self.error,
            "email_send_allowed": 1 if self.send_allowed else 0,
        }


def clear_email_verification_cache() -> None:
    """Clear bounded email verification caches and runtime bounce blacklist."""
    with _EMAIL_VERIFICATION_CACHE_LOCK:
        _VERIFY_EMAIL_CACHE.clear()
        _IS_VALID_EMAIL_CACHE.clear()
    with _BOUNCE_BLACKLIST_LOCK:
        KNOWN_BOUNCE_BLACKLIST.clear()


def clear_dns_cache() -> None:
    with _DNS_CACHE_LOCK:
        _DNS_CACHE.clear()
    clear_email_verification_cache()


def _cache_get(cache: OrderedDict, key: object) -> object:
    with _EMAIL_VERIFICATION_CACHE_LOCK:
        val = cache.get(key, _CACHE_MISSING)
        if val is not _CACHE_MISSING:
            cache.move_to_end(key)
        return val


def _cache_set(cache: OrderedDict, key: object, value: object) -> None:
    with _EMAIL_VERIFICATION_CACHE_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > _EMAIL_VERIFICATION_CACHE_MAXSIZE:
            cache.popitem(last=False)


def is_blacklisted_bounce_email(email: str, db_path: Path | None = None) -> bool:
    """Fast O(1) in-memory bounce blacklist check backed by DB invalid_emails."""
    clean = normalize_email(email)
    if not clean:
        return False
    with _BOUNCE_BLACKLIST_LOCK:
        if clean in KNOWN_BOUNCE_BLACKLIST:
            return True
    if db_path is not None and is_email_invalid(db_path, clean):
        with _BOUNCE_BLACKLIST_LOCK:
            KNOWN_BOUNCE_BLACKLIST.add(clean)
        return True
    return False


def normalize_email(raw: str) -> str:
    return (raw or "").strip().lower().strip(".,;:<>\"'()[]{}")


def extract_domain(url_or_email: str) -> str:
    raw = (url_or_email or "").strip().lower()
    if not raw:
        return ""
    if "@" in raw and "://" not in raw:
        return raw.rsplit("@", 1)[-1].strip().rstrip(".")
    parsed = urllib.parse.urlparse(raw if "://" in raw else f"https://{raw}")
    return (parsed.netloc or "").split(":")[0].removeprefix("www.").strip().rstrip(".")


def is_valid_syntax(email: str) -> bool:
    clean = normalize_email(email)
    if not clean or len(clean) > 254 or ".." in clean:
        return False
    if any(clean.endswith(ext) for ext in BAD_ASSET_EXTENSIONS):
        return False
    return bool(STRICT_EMAIL_RE.match(clean))


def is_blocked_local_part(local_part: str) -> bool:
    lp = (local_part or "").strip().lower()
    if not lp:
        return True
    if lp in HARD_BLOCKED_LOCAL_PARTS:
        return True
    return any(sub in lp for sub in BLOCKED_LOCAL_SUBSTRINGS)


def is_generic_local_part(local_part: str) -> bool:
    lp = (local_part or "").strip().lower()
    return any(lp == p or lp.startswith(f"{p}.") or lp.startswith(f"{p}-") or lp.startswith(f"{p}_") for p in GENERIC_LOCAL_PREFIXES)


def is_recruiting_local_part(local_part: str) -> bool:
    lp = (local_part or "").strip().lower()
    if lp in RECRUITING_LOCAL_EXACT:
        return True
    return any(lp.startswith(pref) for pref in RECRUITING_LOCAL_PREFIXES)


def is_placeholder_or_generic_email(email: str) -> bool:
    """Return True if email matches the blocked placeholder/generic prefix pattern."""
    clean = normalize_email(email)
    return bool(clean and PLACEHOLDER_OR_GENERIC_EMAIL_RE.match(clean))


def is_valid_email(email: str, check_mx: bool = True, use_cache: bool = True) -> bool:
    """Validate email syntax, block placeholder/generic prefixes, and optionally verify MX records."""
    clean = normalize_email(email)
    if not clean:
        return False

    if is_blacklisted_bounce_email(clean):
        return False

    cache_key = (clean, bool(check_mx))
    if use_cache:
        cached = _cache_get(_IS_VALID_EMAIL_CACHE, cache_key)
        if cached is not _CACHE_MISSING:
            return bool(cached)

    if PLACEHOLDER_OR_GENERIC_EMAIL_RE.match(clean):
        logger.warning("Blocked placeholder/generic email: %s", clean)
        if use_cache:
            _cache_set(_IS_VALID_EMAIL_CACHE, cache_key, False)
        return False

    if not is_valid_syntax(clean):
        if use_cache:
            _cache_set(_IS_VALID_EMAIL_CACHE, cache_key, False)
        return False

    if is_blocked_email_domain(clean):
        logger.warning("Blocked placeholder/example domain email: %s", clean)
        if use_cache:
            _cache_set(_IS_VALID_EMAIL_CACHE, cache_key, False)
        return False

    local_part = clean.rsplit("@", 1)[0]
    if is_blocked_local_part(local_part) or is_generic_local_part(local_part):
        logger.warning("Blocked non-hiring/generic local-part email: %s", clean)
        if use_cache:
            _cache_set(_IS_VALID_EMAIL_CACHE, cache_key, False)
        return False

    if not check_mx:
        if use_cache:
            _cache_set(_IS_VALID_EMAIL_CACHE, cache_key, True)
        return True

    domain = extract_domain(clean)
    mx_status, _, _ = check_domain_mx(domain, use_cache=use_cache)
    valid = mx_status == "MX_OK"
    if use_cache and mx_status in ("MX_OK", "NO_MX", "NXDOMAIN", "INVALID_DOMAIN"):
        _cache_set(_IS_VALID_EMAIL_CACHE, cache_key, valid)
    return valid


def email_quality_score(
    email: str,
    *,
    check_mx: bool = True,
    use_cache: bool = True,
) -> int:
    """Score an email 0-100 on placeholder/generic status, MX records, and domain heuristics.

    Offline-safe: temporary DNS failures or disabled MX checks degrade gracefully rather
    than crashing or zeroing out otherwise valid corporate addresses.
    """
    clean = normalize_email(email)
    if not is_valid_syntax(clean):
        return 0

    if is_blacklisted_bounce_email(clean):
        return 0

    domain = extract_domain(clean)
    if not domain or is_blocked_email_domain(clean):
        return 0

    local_part = clean.rsplit("@", 1)[0]
    if PLACEHOLDER_ONLY_EMAIL_RE.match(clean) or is_blocked_local_part(local_part):
        logger.warning("email_quality_score=0 for placeholder/blocked email: %s", clean)
        return 0

    is_generic = bool(PLACEHOLDER_OR_GENERIC_EMAIL_RE.match(clean) or is_generic_local_part(local_part))

    score = 20  # Valid syntax + non-blocked domain
    score += 15  # Not a placeholder / hard-blocked local-part
    if not is_generic:
        score += 15
        score += 10 if is_recruiting_local_part(local_part) else 5

    # Domain quality / age heuristics (offline-safe)
    if domain in FREE_WEBMAIL_DOMAINS:
        score += 3
    else:
        score += 10

    labels = domain.split(".")
    sld = labels[-2] if len(labels) >= 2 else ""
    tld = labels[-1] if labels else ""
    if tld in ESTABLISHED_TLDS and len(sld) >= 3 and sld.count("-") <= 1 and not sld.isdigit():
        score += 5

    # MX record check (offline-safe on transient DNS errors)
    mx_failed_hard = False
    if check_mx:
        mx_status, _, _ = check_domain_mx(domain, use_cache=use_cache)
        if mx_status == "MX_OK":
            score += 25
        elif mx_status in ("NO_MX", "NXDOMAIN", "INVALID_DOMAIN"):
            mx_failed_hard = True
        else:
            # TIMEOUT / SERVFAIL / TEMP_FAIL / ERROR: offline-safe neutral credit
            score += 10
    else:
        score += 15

    if mx_failed_hard:
        score = min(score, 35)
    if is_generic:
        score = min(score, 35 if not mx_failed_hard else 20)

    return max(0, min(100, score))


AGGREGATOR_SOURCE_DOMAINS = (
    "simplyhired.com",
    "simplyhired.co.in",
    "indeed.com",
    "indeed.co.in",
    "naukri.com",
    "linkedin.com",
    "glassdoor.com",
    "glassdoor.co.in",
    "internshala.com",
    "wellfound.com",
    "angel.co",
    "cutshort.io",
    "instahyre.com",
    "hirist.tech",
    "hirist.com",
    "foundit.in",
    "monsterindia.com",
    "shine.com",
    "timesjobs.com",
    "apna.co",
    "workindia.in",
    "ziprecruiter.com",
    "ambitionbox.com",
    "clutch.co",
    "goodfirms.co",
    "justdial.com",
    "sulekha.com",
    "indiamart.com",
)

STRUCTURED_EXTRACTION_PREFIXES = (
    "mailto:",
    "visible_text:",
    "form_fallback_visible_dom",
    "official_career_jsonld",
    "greenhouse_public_api:",
    "lever_public_api:",
    "ashby_public_api:",
    "smartrecruiters_public_api:",
    "keka_public_api:",
    "ats_api:",
)

RECRUITING_CONTEXT_URL_MARKERS = (
    "career",
    "careers",
    "job",
    "jobs",
    "hiring",
    "hire",
    "join",
    "apply",
    "talent",
    "recruit",
    "opening",
    "openings",
    "vacancy",
    "vacancies",
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "workable.com",
    "keka.com",
)

RECRUITING_CONTEXT_TEXT_RE = re.compile(
    r"\b(apply|application|career|careers|hiring|recruit|recruiting|recruitment|talent|resume|cv|vacancy|opening)\b",
    re.IGNORECASE,
)


def is_aggregator_source_url(source_url: str) -> bool:
    """Return True if source_url points to a job board / aggregator / directory."""
    dom = extract_domain(source_url)
    if not dom:
        return False
    return any(dom == agg or dom.endswith(f".{agg}") for agg in AGGREGATOR_SOURCE_DOMAINS)


def extract_extraction_method(evidence: str, *, manual_verified: bool = False) -> str:
    """Return the normalized extraction method from structured evidence, or '' if unprovenanced."""
    if manual_verified:
        return "manual_verified"
    ev = (evidence or "").strip()
    low = ev.lower()
    for pref in STRUCTURED_EXTRACTION_PREFIXES:
        if low.startswith(pref):
            return pref.rstrip(":")
    return ""


def has_recruiting_context(source_url: str, evidence: str = "", context_text: str = "") -> bool:
    """Return True when URL or surrounding evidence demonstrates an application/recruiting context."""
    url_low = (source_url or "").strip().lower()
    ev_low = (evidence or "").strip().lower()
    if any(m in url_low for m in RECRUITING_CONTEXT_URL_MARKERS):
        return True
    if ev_low.startswith(("form_fallback_visible_dom", "official_career_jsonld", "greenhouse_public_api:", "lever_public_api:", "ashby_public_api:", "smartrecruiters_public_api:", "keka_public_api:", "ats_api:")):
        return True
    if context_text and RECRUITING_CONTEXT_TEXT_RE.search(context_text):
        return True
    return False


def has_credible_source(
    source_url: str,
    evidence: str = "",
    *,
    manual_verified: bool = False,
    context_text: str = "",
) -> bool:
    """Fail-closed provenance check: requires structured extraction + non-aggregator URL + recruiting context,
    or explicit manual_verified=True."""
    url = (source_url or "").strip().lower()
    if is_aggregator_source_url(url):
        return False
    if manual_verified:
        return True
    if not url.startswith(("http://", "https://")):
        return False
    method = extract_extraction_method(evidence, manual_verified=False)
    if not method:
        return False
    return has_recruiting_context(url, evidence, context_text)


def check_domain_mx(
    domain: str,
    *,
    timeout: float = DEFAULT_DNS_TIMEOUT,
    lifetime: float = DEFAULT_DNS_LIFETIME,
    use_cache: bool = True,
    ttl_seconds: float = DEFAULT_DNS_TTL_SECONDS,
) -> tuple[str, list[str], str]:
    """Check DNS MX records using dnspython.

    Returns (mx_status, mx_hosts, error_message).
    MX existence ONLY proves mail-routing infrastructure — NOT mailbox existence.
    """
    dom = (domain or "").strip().lower().rstrip(".")
    if not dom or "." not in dom or " " in dom:
        return "INVALID_DOMAIN", [], f"Invalid domain: {domain}"

    if use_cache:
        with _DNS_CACHE_LOCK:
            cached = _DNS_CACHE.get(dom)
            if cached and (time.monotonic() - cached[0]) < ttl_seconds:
                return cached[1]

    if dns is None:
        return "TEMP_FAIL", [], "dnspython is not installed"

    result: tuple[str, list[str], str]
    try:
        resolver = dns.resolver.Resolver()
        resolver.timeout = timeout
        resolver.lifetime = lifetime
        answers = resolver.resolve(dom, "MX")
        hosts = sorted(
            {str(r.exchange).rstrip(".").lower() for r in answers if str(r.exchange).strip() not in ("", ".")}
        )
        if not hosts:
            result = ("NO_MX", [], f"Domain {dom} returned empty/null MX records")
        else:
            result = ("MX_OK", hosts, "")
    except dns.resolver.NXDOMAIN:
        result = ("NXDOMAIN", [], f"Domain does not exist (NXDOMAIN): {dom}")
    except dns.resolver.NoAnswer:
        result = ("NO_MX", [], f"No MX records found for domain: {dom}")
    except dns.resolver.NoNameservers as exc:
        result = ("SERVFAIL", [], f"SERVFAIL / no nameservers for {dom}: {exc}")
    except (dns.resolver.LifetimeTimeout, dns.exception.Timeout) as exc:
        result = ("TIMEOUT", [], f"DNS MX lookup timed out for {dom}: {exc}")
    except (dns.name.LabelTooLong, dns.name.EmptyLabel, dns.name.NameTooLong) as exc:
        result = ("INVALID_DOMAIN", [], f"Invalid DNS domain name {dom}: {exc}")
    except dns.exception.DNSException as exc:
        result = ("TEMP_FAIL", [], f"Temporary DNS failure for {dom}: {exc}")
    except Exception as exc:
        result = ("ERROR", [], f"Unexpected DNS error for {dom}: {exc}")

    if use_cache and result[0] in ("MX_OK", "NO_MX", "NXDOMAIN", "INVALID_DOMAIN"):
        with _DNS_CACHE_LOCK:
            _DNS_CACHE[dom] = (time.monotonic(), result)

    return result


def verify_email(
    raw_email: str,
    *,
    source_url: str = "",
    evidence: str = "",
    db_path: Path | None = None,
    check_mx: bool = True,
    use_cache: bool = True,
    manual_verified: bool = False,
    context_text: str = "",
) -> VerificationResult:
    """Central fail-closed verification gate for all candidate email addresses."""
    now = _ist_now()
    email = normalize_email(raw_email)
    domain = extract_domain(email) if "@" in email else ""
    extraction_method = extract_extraction_method(evidence, manual_verified=manual_verified)
    recruiting_ctx = has_recruiting_context(source_url, evidence, context_text)

    if not is_valid_syntax(email):
        return VerificationResult(
            email=email,
            domain=domain,
            classification=CLASS_INVALID,
            send_allowed=False,
            mx_status="SKIPPED",
            source_url=source_url,
            evidence=evidence,
            error=f"Invalid email syntax: {raw_email}",
            verified_at=now,
            extraction_method=extraction_method,
            recruiting_context=recruiting_ctx,
            manual_verified=manual_verified,
        )

    local_part = email.rsplit("@", 1)[0]

    if is_blocked_email_domain(email):
        return VerificationResult(
            email=email,
            domain=domain,
            classification=CLASS_INVALID,
            send_allowed=False,
            mx_status="SKIPPED",
            source_url=source_url,
            evidence=evidence,
            error=f"Blocked placeholder/example domain: {domain}",
            verified_at=now,
            extraction_method=extraction_method,
            recruiting_context=recruiting_ctx,
            manual_verified=manual_verified,
        )

    if is_blacklisted_bounce_email(email, db_path):
        return VerificationResult(
            email=email,
            domain=domain,
            classification=CLASS_BOUNCED,
            send_allowed=False,
            mx_status="SKIPPED",
            source_url=source_url,
            evidence=evidence,
            error=f"Email previously bounced or marked invalid: {email}",
            verified_at=now,
            extraction_method=extraction_method,
            recruiting_context=recruiting_ctx,
            manual_verified=manual_verified,
        )

    credible = has_credible_source(
        source_url,
        evidence,
        manual_verified=manual_verified,
        context_text=context_text,
    )
    cache_key = (email, bool(check_mx), credible, bool(manual_verified))
    if use_cache:
        cached = _cache_get(_VERIFY_EMAIL_CACHE, cache_key)
        if cached is not _CACHE_MISSING:
            assert isinstance(cached, VerificationResult)
            return replace(
                cached,
                source_url=source_url,
                evidence=evidence or cached.evidence,
                manual_verified=bool(manual_verified),
            )

    def _finish(result: VerificationResult) -> VerificationResult:
        if use_cache and result.mx_status in ("SKIPPED", "MX_OK", "NO_MX", "NXDOMAIN", "INVALID_DOMAIN"):
            _cache_set(_VERIFY_EMAIL_CACHE, cache_key, result)
        return result

    if is_blocked_local_part(local_part):
        return _finish(
            VerificationResult(
                email=email,
                domain=domain,
                classification=CLASS_INVALID,
                send_allowed=False,
                mx_status="SKIPPED",
                source_url=source_url,
                evidence=evidence,
                error=f"Blocked/placeholder/non-hiring local-part: {local_part}@",
                verified_at=now,
            )
        )

    mx_status = "SKIPPED"
    mx_hosts: list[str] = []
    mx_error = ""
    if check_mx:
        mx_status, mx_hosts, mx_error = check_domain_mx(domain, use_cache=use_cache)
        if mx_status in ("NO_MX", "NXDOMAIN", "INVALID_DOMAIN"):
            return _finish(
                VerificationResult(
                    email=email,
                    domain=domain,
                    classification=CLASS_INVALID,
                    send_allowed=False,
                    mx_status=mx_status,
                    mx_hosts=mx_hosts,
                    source_url=source_url,
                    evidence=evidence,
                    error=mx_error,
                    verified_at=now,
                )
            )
        if mx_status != "MX_OK":
            # Temporary DNS failure / timeout / SERVFAIL must NEVER allow sending
            return VerificationResult(
                email=email,
                domain=domain,
                classification=CLASS_UNVERIFIED,
                send_allowed=False,
                mx_status=mx_status,
                mx_hosts=mx_hosts,
                source_url=source_url,
                evidence=evidence,
                error=mx_error or f"MX lookup did not succeed ({mx_status})",
                verified_at=now,
            )

    if is_generic_local_part(local_part):
        return _finish(
            VerificationResult(
                email=email,
                domain=domain,
                classification=CLASS_PUBLISHED_GENERIC if credible else CLASS_UNVERIFIED,
                send_allowed=False,
                mx_status=mx_status,
                mx_hosts=mx_hosts,
                source_url=source_url,
                evidence=evidence or "generic_mailbox",
                error="Generic mailbox is not confirmed as recruitment-specific (manual review only)",
                verified_at=now,
            )
        )

    if is_recruiting_local_part(local_part):
        if credible:
            return _finish(
                VerificationResult(
                    email=email,
                    domain=domain,
                    classification=CLASS_VERIFIED_RECRUITING,
                    send_allowed=True,
                    mx_status=mx_status,
                    mx_hosts=mx_hosts,
                    source_url=source_url,
                    evidence=evidence or ("manual_verified" if manual_verified else "recruiting_mailbox_on_credible_source"),
                    error="",
                    verified_at=now,
                    extraction_method=extraction_method,
                    recruiting_context=recruiting_ctx,
                    manual_verified=manual_verified,
                )
            )
        return _finish(
            VerificationResult(
                email=email,
                domain=domain,
                classification=CLASS_UNVERIFIED,
                send_allowed=False,
                mx_status=mx_status,
                mx_hosts=mx_hosts,
                source_url=source_url,
                evidence=evidence,
                error="Email lacks verified extraction/publication evidence or is from an aggregator/non-recruiting source",
                verified_at=now,
                extraction_method=extraction_method,
                recruiting_context=recruiting_ctx,
                manual_verified=manual_verified,
            )
        )

    return _finish(
        VerificationResult(
            email=email,
            domain=domain,
            classification=CLASS_UNVERIFIED,
            send_allowed=False,
            mx_status=mx_status,
            mx_hosts=mx_hosts,
            source_url=source_url,
            evidence=evidence or "non_recruiting_mailbox",
            error="Address is not confirmed as recruitment-specific",
            verified_at=now,
        )
    )


def _is_hidden_tag(tag) -> bool:
    if tag.has_attr("hidden"):
        return True
    if str(tag.get("aria-hidden") or "").lower() == "true":
        return True
    style = str(tag.get("style") or "").replace(" ", "").lower()
    return "display:none" in style or "visibility:hidden" in style


def extract_emails_from_html(html: str, source_url: str = "") -> list[tuple[str, str]]:
    """Extract emails ONLY from visible DOM text and visible mailto: links.

    Explicitly strips <script>, <style>, <noscript>, <template>, <code>, <pre>, <svg>,
    HTML comments, and hidden elements. Returns (normalized_email, evidence_tag) pairs.
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")

    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()

    for tag in list(soup.find_all(["script", "style", "noscript", "template", "code", "pre", "svg"])):
        tag.decompose()

    for tag in list(soup.find_all(True)):
        if tag.attrs is None:
            continue
        if _is_hidden_tag(tag):
            tag.decompose()

    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    for a in soup.select("a[href^='mailto:']"):
        raw = urllib.parse.unquote(a.get("href", "").split(":", 1)[-1].split("?")[0])
        for match in EMAIL_FIND_RE.findall(raw):
            clean = normalize_email(match)
            if clean and clean not in seen:
                seen.add(clean)
                found.append((clean, f"mailto:{source_url}" if source_url else "mailto_link"))

    visible_text = soup.get_text(" ", strip=True)
    for match in EMAIL_FIND_RE.findall(visible_text):
        clean = normalize_email(match)
        if clean and clean not in seen:
            seen.add(clean)
            found.append((clean, f"visible_text:{source_url}" if source_url else "visible_text"))

    return found


def pick_verified_recruitment_email(
    html: str,
    *,
    source_url: str = "",
    db_path: Path | None = None,
    check_mx: bool = True,
) -> VerificationResult | None:
    """Return the first VERIFIED_RECRUITING email with send_allowed=True from visible HTML."""
    for candidate, evidence in extract_emails_from_html(html, source_url=source_url):
        res = verify_email(
            candidate,
            source_url=source_url,
            evidence=evidence,
            db_path=db_path,
            check_mx=check_mx,
        )
        if res.classification == CLASS_VERIFIED_RECRUITING and res.send_allowed:
            return res
    return None
