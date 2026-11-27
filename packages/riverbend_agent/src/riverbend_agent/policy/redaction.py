"""Pure PII and internal-token redaction helpers for logs, handoffs, and egress (zero ADK)."""

from __future__ import annotations

import re

_REDACTED = "[REDACTED]"

# Patterns for PII / sensitive data scrubbed from logs and staff handoff reasons
_ISO_DATE_RE = re.compile(r"\b(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b")
_US_DATE_RE = re.compile(r"\b(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/(?:19|20)\d{2}\b")
_WRITTEN_DOB_RE = re.compile(
    r"\b(?:dob|date of birth|born(?: on)?)\s*[:=]?\s*"
    r"(?:(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\s+\d{1,2},?\s+(?:19|20)\d{2}|\d{1,2}[/-]\d{1,2}[/-](?:19|20)\d{2})",
    re.IGNORECASE,
)
_CROCKFORD_CODE_RE = re.compile(
    r"\b[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}\b"
    r"|\b(?=[0-9A-HJKMNP-TV-Z]{8}\b)(?=.*\d)(?=.*[A-HJKMNP-TV-Z])[0-9A-HJKMNP-TV-Z]{8}\b",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")

# Patterns for internal signed tokens / secrets / stack traces never allowed in egress or logs
_INTERNAL_TOKEN_RE = re.compile(
    r"\b(?:slot|appt|cursor):v\d+:[A-Za-z0-9_.\-+/=]+\b"
    r"|\bv1\.[A-Za-z0-9_-]{24,}\b"
    r"|\bpa-[A-Za-z0-9_-]{12,}\b"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
    r"|\bBearer\s+[A-Za-z0-9_.\-+/=]{12,}\b"
)
_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):[\s\S]*", re.IGNORECASE)


def redact_pii_for_logs(text: str) -> str:
    """Scrub DOBs, confirmation codes, emails, SSNs, and internal tokens for logs/handoffs."""
    scrubbed = _INTERNAL_TOKEN_RE.sub(_REDACTED, text)
    scrubbed = _WRITTEN_DOB_RE.sub(_REDACTED, scrubbed)
    scrubbed = _ISO_DATE_RE.sub(_REDACTED, scrubbed)
    scrubbed = _US_DATE_RE.sub(_REDACTED, scrubbed)
    scrubbed = _SSN_RE.sub(_REDACTED, scrubbed)
    scrubbed = _EMAIL_RE.sub(_REDACTED, scrubbed)
    return _CROCKFORD_CODE_RE.sub(_REDACTED, scrubbed)


def redact_output(text: str) -> str:
    """Sanitize patient-facing output (web or Part 2 LiveEgress pre-TTS).

    Strips leaked internal signed tokens, JWTs, sealed payloads, and stack traces while
    preserving patient confirmation codes and clinic phone numbers.
    """
    cleaned = _TRACEBACK_RE.sub("", text)
    cleaned = _INTERNAL_TOKEN_RE.sub(_REDACTED, cleaned)
    return cleaned.strip() if text.strip() else cleaned
