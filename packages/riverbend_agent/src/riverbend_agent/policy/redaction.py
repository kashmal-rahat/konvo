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
    r"\b(?:slot|appt|cursor):v\d+:[A-Za-z0-9_.\-+/=]*[A-Za-z0-9_=\-/+]"
    r"|\bv1\.[A-Za-z0-9_-]{24,}\b"
    r"|\bpa-[A-Za-z0-9_-]{12,}\b"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
    r"|\bBearer\s+[A-Za-z0-9_.\-+/=]{11,}[A-Za-z0-9_=\-/+]"
)
_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):[\s\S]*", re.IGNORECASE)
_TRACEBACK_PREFIX_LOWER = "traceback (most recent call last):"
_BEARER_TAIL_RE = re.compile(r"\bBearer\s+$")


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
    preserving patient confirmation codes, clinic phone numbers, and whitespace.
    """
    cleaned = _TRACEBACK_RE.sub("", text)
    return _INTERNAL_TOKEN_RE.sub(_REDACTED, cleaned)


def _find_traceback_prefix_hold_start(text: str, *, limit: int) -> int:
    """Return earliest index < limit where text[idx:] is a prefix of the traceback header."""
    lower = text.lower()
    start_min = max(0, len(text) - (len(_TRACEBACK_PREFIX_LOWER) - 1))
    for idx in range(start_min, limit):
        if idx > 0 and text[idx - 1].isalnum():
            continue
        if _TRACEBACK_PREFIX_LOWER.startswith(lower[idx:]):
            return idx
    return limit


class StreamingOutputRedactor:
    """Boundary-safe per-step streaming redactor reusable by web SSE and Part 2 LiveEgress.

    Holds back only the trailing non-whitespace run (so tokens split across chunks on
    punctuation like `:`, `.`, `-`, `+`, `/`, `=` are never emitted unredacted), plus
    `Bearer <whitespace>` while awaiting the credential token and any partial prefix of
    `Traceback (most recent call last):`. Once a traceback header is observed, all
    subsequent text in the step is suppressed until `reset()`.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._in_traceback = False

    def feed(self, chunk: str) -> str:
        """Accept a streamed text chunk and return the safe, redacted prefix ready to emit."""
        if not chunk or self._in_traceback:
            return ""
        self._buffer += chunk

        tb_match = _TRACEBACK_RE.search(self._buffer)
        if tb_match is not None:
            before_tb = self._buffer[: tb_match.start()]
            self._buffer = ""
            self._in_traceback = True
            return redact_output(before_tb)

        ws_idx = len(self._buffer) - 1
        while ws_idx >= 0 and not self._buffer[ws_idx].isspace():
            ws_idx -= 1
        flush_end = ws_idx + 1

        if flush_end > 0:
            bearer_match = _BEARER_TAIL_RE.search(self._buffer[:flush_end])
            if bearer_match is not None:
                flush_end = bearer_match.start()

        if flush_end > 0:
            flush_end = _find_traceback_prefix_hold_start(self._buffer, limit=flush_end)

        if flush_end <= 0:
            return ""

        ready = self._buffer[:flush_end]
        self._buffer = self._buffer[flush_end:]
        return redact_output(ready)

    def flush(self) -> str:
        """Flush and redact any remaining buffered text at step or turn end."""
        if self._in_traceback or not self._buffer:
            self._buffer = ""
            return ""
        remaining = self._buffer
        self._buffer = ""
        return redact_output(remaining)

    def reset(self) -> None:
        """Reset buffer and traceback suppression state for a new model step."""
        self._buffer = ""
        self._in_traceback = False
