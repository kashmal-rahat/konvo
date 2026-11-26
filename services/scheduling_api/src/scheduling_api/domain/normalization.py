"""Pure normalization helpers (patient names, confirmation codes) and deterministic UUIDv7."""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from uuid import UUID

from riverbend_contracts import CONFIRMATION_CODE_PATTERN
from scheduling_api.domain.errors import ValidationDomainError

_WHITESPACE_RE = re.compile(r"\s+")
_CODE_SEPARATOR_RE = re.compile(r"[\s-]+")
_CONFIRMATION_CODE_RE = re.compile(CONFIRMATION_CODE_PATTERN)
UUID7_RANDOM_BYTES_LEN = 10


def normalize_patient_name(name: str) -> str:
    """Normalize a patient name for lookup: strip diacritics, casefold, collapse whitespace."""
    decomposed = unicodedata.normalize("NFKD", name)
    stripped_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    collapsed = _WHITESPACE_RE.sub(" ", stripped_marks).strip().casefold()
    if not collapsed:
        raise ValidationDomainError("Patient name must not be empty.")
    return collapsed


def normalize_confirmation_code(code: str) -> str:
    """Normalize user-entered confirmation codes by removing separators and uppercasing."""
    return _CODE_SEPARATOR_RE.sub("", code).upper()


def is_valid_confirmation_code(code: str) -> bool:
    """Return True if the normalized string matches the 8-char Crockford Base32 pattern."""
    return _CONFIRMATION_CODE_RE.fullmatch(code) is not None


def generate_uuid7(now: datetime, random_bytes: bytes) -> UUID:
    """Build an RFC 9562 UUIDv7 from an injected aware timestamp and 10 random bytes."""
    if now.tzinfo is None:
        raise ValidationDomainError("Timestamp must be timezone-aware.")
    if len(random_bytes) != UUID7_RANDOM_BYTES_LEN:
        raise ValidationDomainError(
            f"UUIDv7 requires exactly {UUID7_RANDOM_BYTES_LEN} random bytes."
        )
    unix_ms = int(now.astimezone(UTC).timestamp() * 1000) & ((1 << 48) - 1)
    rand_a = int.from_bytes(random_bytes[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(random_bytes[2:], "big") & ((1 << 62) - 1)

    value = (unix_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return UUID(int=value)
