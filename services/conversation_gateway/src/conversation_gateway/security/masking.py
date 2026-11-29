"""Chat history masking: hides DOBs and reveals only the last 4 characters of confirmation codes.

Confirmation codes are masked by exact session-known values first (handling all-letter Crockford
codes such as ``KQMXRTBH``), followed by a word-bounded pattern fallback whose lookaheads stay
strictly inside the token (never garbling normal words like ``December`` in ``December 8``).

Dates are treated as DOBs when explicitly labelled as DOB/born/birthday, when appearing in a
patient (``user``) message, or when clearly in the past (> 365 days before ``now``) in an
assistant message—preserving upcoming appointment dates intact.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from datetime import date, datetime, timedelta
from typing import Literal

from riverbend_agent.clock import SystemClock

_DOB_MASK = "[DOB redacted]"

_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_MONTH_ALT = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)

_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_INTERNAL_TOKEN_RE = re.compile(
    r"\b(?:slot|appt|cursor):v\d+:[A-Za-z0-9_.\-+/=]+\b"
    r"|\bv1\.[A-Za-z0-9_-]{24,}\b"
    r"|\bpa-[A-Za-z0-9_-]{12,}\b"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)

# Explicit DOB phrases (always redacted regardless of role): supports ISO, M/D/YYYY, M/D/YY,
# Month D, YYYY, and D Month YYYY.
_EXPLICIT_DOB_RE = re.compile(
    rf"\b(?:dob|date of birth|birthday|born(?:\s+on)?)\s*[:=]?\s*"
    rf"(?:"
    rf"(?:19|20)\d{{2}}-(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12]\d|3[01])"
    rf"|(?:0?[1-9]|1[0-2])[/-](?:0?[1-9]|[12]\d|3[01])[/-](?:(?:19|20)\d{{2}}|\d{{2}})"
    rf"|(?:{_MONTH_ALT})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+(?:19|20)\d{{2}}"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTH_ALT})\.?,?\s+(?:19|20)\d{{2}}"
    rf")\b",
    re.IGNORECASE,
)

# Standalone date patterns evaluated against role and reference date
_ISO_DATE_RE = re.compile(r"\b((?:19|20)\d{2})-(0?[1-9]|1[0-2])-(0?[1-9]|[12]\d|3[01])\b")
_US_DATE_4Y_RE = re.compile(r"\b(0?[1-9]|1[0-2])/(0?[1-9]|[12]\d|3[01])/((?:19|20)\d{2})\b")
_US_DATE_2Y_RE = re.compile(r"\b(0?[1-9]|1[0-2])/(0?[1-9]|[12]\d|3[01])/(\d{2})\b")
_MDY_WRITTEN_RE = re.compile(
    rf"\b({_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+((?:19|20)\d{{2}})\b",
    re.IGNORECASE,
)
_DMY_WRITTEN_RE = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_ALT})\.?,?\s+((?:19|20)\d{{2}})\b",
    re.IGNORECASE,
)

# Fallback code patterns:
# 1. Hyphenated 8-char Crockford with at least one digit (case-insensitive) OR all-uppercase.
_CROCKFORD_HYPHEN_DIGIT_RE = re.compile(
    r"\b(?=[0-9A-HJKMNP-TV-Z-]{9}\b)(?=[A-HJKMNP-TV-Z-]*\d)"
    r"[0-9A-HJKMNP-TV-Z]{4}-([0-9A-HJKMNP-TV-Z]{4})\b",
    re.IGNORECASE,
)
_CROCKFORD_HYPHEN_UPPER_RE = re.compile(
    r"\b[0-9A-HJKMNP-TV-Z]{4}-([0-9A-HJKMNP-TV-Z]{4})\b",
)
# 2. Compact 8-char Crockford: lookaheads stay strictly inside the 8-char word (never `.*`)!
_CROCKFORD_COMPACT_RE = re.compile(
    r"\b(?=[0-9A-HJKMNP-TV-Z]{8}\b)(?=[A-HJKMNP-TV-Z]*\d)(?=[0-9]*[A-HJKMNP-TV-Z])"
    r"[0-9A-HJKMNP-TV-Z]{4}([0-9A-HJKMNP-TV-Z]{4})\b",
    re.IGNORECASE,
)

_CLEAN_CODE_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{8}$")


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _resolve_two_digit_year(yy: int, ref_year: int) -> int:
    pivot = (ref_year % 100) + 1
    return 1900 + yy if yy > pivot else 2000 + yy


def _should_mask_date(
    parsed: date | None,
    *,
    role: Literal["user", "assistant"],
    ref_date: date,
) -> bool:
    if parsed is None:
        return False
    if role == "user":
        # A DOB is always in the past (an infant's may be days old). Today and future dates
        # in a patient's message are appointment requests or slot selections, not DOBs (F-07).
        # Explicit "DOB/born ..." phrases are masked separately whatever the date.
        return parsed < ref_date
    return parsed < (ref_date - timedelta(days=365))


def _mask_known_codes(text: str, known_codes: Collection[str]) -> str:
    result = text
    for raw_code in known_codes:
        cleaned = raw_code.strip().replace("-", "").upper()
        if not _CLEAN_CODE_RE.fullmatch(cleaned):
            continue
        last4 = cleaned[4:]
        hyphenated = f"{cleaned[:4]}-{last4}"
        pattern = re.compile(
            rf"\b(?:{re.escape(cleaned)}|{re.escape(hyphenated)})\b",
            re.IGNORECASE,
        )
        result = pattern.sub(f"****-{last4}", result)
    return result


def mask_history_text(
    text: str,
    *,
    role: Literal["user", "assistant"] = "user",
    known_codes: Collection[str] = (),
    now: datetime | None = None,
) -> str:
    """Mask DOBs and all but the last 4 characters of confirmation codes for /history."""
    ref_date = (now or SystemClock().now()).date()

    masked = _INTERNAL_TOKEN_RE.sub("[REDACTED]", text)
    masked = _SSN_RE.sub("[REDACTED]", masked)

    # 1. Confirmation codes: exact session-known codes first, then word-bounded fallbacks.
    if known_codes:
        masked = _mask_known_codes(masked, known_codes)
    masked = _CROCKFORD_HYPHEN_DIGIT_RE.sub(lambda m: f"****-{m.group(1).upper()}", masked)
    masked = _CROCKFORD_HYPHEN_UPPER_RE.sub(lambda m: f"****-{m.group(1).upper()}", masked)
    masked = _CROCKFORD_COMPACT_RE.sub(lambda m: f"****-{m.group(1).upper()}", masked)

    # 2. Explicit DOB phrases (always redacted).
    masked = _EXPLICIT_DOB_RE.sub(_DOB_MASK, masked)

    # 3. Standalone dates (masked in user messages, or when > 1 year in the past for assistant).
    def _replace_iso(match: re.Match[str]) -> str:
        parsed = _safe_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        return (
            _DOB_MASK if _should_mask_date(parsed, role=role, ref_date=ref_date) else match.group(0)
        )

    def _replace_us4(match: re.Match[str]) -> str:
        parsed = _safe_date(int(match.group(3)), int(match.group(1)), int(match.group(2)))
        return (
            _DOB_MASK if _should_mask_date(parsed, role=role, ref_date=ref_date) else match.group(0)
        )

    def _replace_us2(match: re.Match[str]) -> str:
        year = _resolve_two_digit_year(int(match.group(3)), ref_date.year)
        parsed = _safe_date(year, int(match.group(1)), int(match.group(2)))
        return (
            _DOB_MASK if _should_mask_date(parsed, role=role, ref_date=ref_date) else match.group(0)
        )

    def _replace_mdy(match: re.Match[str]) -> str:
        month = _MONTHS.get(match.group(1).lower(), 0)
        parsed = _safe_date(int(match.group(3)), month, int(match.group(2)))
        return (
            _DOB_MASK if _should_mask_date(parsed, role=role, ref_date=ref_date) else match.group(0)
        )

    def _replace_dmy(match: re.Match[str]) -> str:
        month = _MONTHS.get(match.group(2).lower(), 0)
        parsed = _safe_date(int(match.group(3)), month, int(match.group(1)))
        return (
            _DOB_MASK if _should_mask_date(parsed, role=role, ref_date=ref_date) else match.group(0)
        )

    masked = _ISO_DATE_RE.sub(_replace_iso, masked)
    masked = _US_DATE_4Y_RE.sub(_replace_us4, masked)
    masked = _US_DATE_2Y_RE.sub(_replace_us2, masked)
    masked = _MDY_WRITTEN_RE.sub(_replace_mdy, masked)
    return _DMY_WRITTEN_RE.sub(_replace_dmy, masked)
