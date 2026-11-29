"""Pure HMAC-SHA256 signing and verification for slot_ids, cursors, and verification tokens."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, TypeGuard
from uuid import UUID

from riverbend_contracts import AppointmentTypeId
from scheduling_api.domain.errors import (
    InvalidSlotIdError,
    SlotExpiredError,
    ValidationDomainError,
    VerificationExpiredError,
    VerificationFailedError,
)
from scheduling_api.domain.models import (
    APPOINTMENT_TOKEN_TTL_SECONDS,
    SLOT_TOKEN_TTL_SECONDS,
    AppointmentTokenPayload,
    SlotPayload,
)

_SLOT_DOMAIN_PREFIX = b"slot:v1:"
_CURSOR_DOMAIN_PREFIX = b"cursor:v1:"
_APPT_DOMAIN_PREFIX = b"appt:v1:"
_MAX_TOKEN_LENGTH = 1024


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes | None:
    padding = "=" * (-len(encoded) % 4)
    try:
        return base64.b64decode(encoded + padding, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return None


def _sign_and_encode(secret_key: bytes, prefix: bytes, payload: dict[str, Any]) -> str:
    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(raw_json)
    tag = hmac.new(secret_key, prefix + payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(tag)}"


def _verify_and_decode(secret_key: bytes, prefix: bytes, token: str) -> dict[str, Any] | None:
    if not token.isascii() or len(token) > _MAX_TOKEN_LENGTH:
        return None
    parts = token.split(".")
    if len(parts) != 2:
        return None
    payload_b64, tag_b64 = parts
    expected_tag = hmac.new(
        secret_key, prefix + payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    provided_tag = _b64url_decode(tag_b64)
    if provided_tag is None or not hmac.compare_digest(expected_tag, provided_tag):
        return None
    raw_payload = _b64url_decode(payload_b64)
    if raw_payload is None:  # pragma: no cover - reachable only if HMAC collided on non-b64 payload
        return None
    try:
        parsed = json.loads(raw_payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _is_strict_int(value: object) -> TypeGuard[int]:
    return type(value) is int


def _has_version_one(data: dict[str, Any]) -> bool:
    v = data.get("v")
    return type(v) is int and v == 1


def _cursor_query_fields(
    *,
    type_id: AppointmentTypeId,
    date_from: date,
    date_to: date,
    time_from: time | None,
    time_to: time | None,
    preferred_time: time | None,
    limit: int,
    for_appointment_id: UUID | None,
) -> dict[str, Any]:
    return {
        "t": type_id.value,
        "df": date_from.isoformat(),
        "dt": date_to.isoformat(),
        "tf": time_from.isoformat() if time_from is not None else None,
        "tt": time_to.isoformat() if time_to is not None else None,
        "pt": preferred_time.isoformat() if preferred_time is not None else None,
        "l": limit,
        "f": str(for_appointment_id) if for_appointment_id is not None else None,
    }


class SlotTokenSigner:
    """Signs and verifies opaque HMAC-SHA256 slot_id and availability cursor tokens."""

    def __init__(self, secret_key: bytes, ttl_seconds: int = SLOT_TOKEN_TTL_SECONDS) -> None:
        if not secret_key:
            raise ValidationDomainError("Slot token secret key must not be empty.")
        if ttl_seconds <= 0:
            raise ValidationDomainError("Slot token TTL must be positive.")
        self._secret_key = secret_key
        self._ttl_seconds = ttl_seconds

    def sign(
        self,
        *,
        type_id: AppointmentTypeId,
        starts_at: datetime,
        now: datetime,
        for_appointment_id: UUID | None = None,
    ) -> str:
        """Create an opaque HMAC-signed slot_id bound to type, start instant, expiry, and scope."""
        if starts_at.tzinfo is None or now.tzinfo is None:
            raise ValidationDomainError("Slot timestamps must be timezone-aware.")
        expires_at = now.astimezone(UTC) + timedelta(seconds=self._ttl_seconds)
        payload: dict[str, Any] = {
            "v": 1,
            "t": type_id.value,
            "s": starts_at.astimezone(UTC).isoformat(),
            "e": int(expires_at.timestamp()),
            "f": str(for_appointment_id) if for_appointment_id is not None else None,
        }
        return _sign_and_encode(self._secret_key, _SLOT_DOMAIN_PREFIX, payload)

    def verify(self, token: str, *, now: datetime) -> SlotPayload:
        """Verify signature, payload structure, and expiry of an opaque slot_id."""
        if now.tzinfo is None:
            raise ValidationDomainError("Current timestamp must be timezone-aware.")
        data = _verify_and_decode(self._secret_key, _SLOT_DOMAIN_PREFIX, token)
        if data is None or not _has_version_one(data):
            raise InvalidSlotIdError("Slot identifier is invalid or corrupted.")

        raw_type = data.get("t")
        raw_start = data.get("s")
        raw_exp = data.get("e")
        raw_for = data.get("f")

        if not isinstance(raw_type, str) or not isinstance(raw_start, str):
            raise InvalidSlotIdError("Slot identifier payload is malformed.")
        if not _is_strict_int(raw_exp):
            raise InvalidSlotIdError("Slot identifier expiry is malformed.")

        try:
            type_id = AppointmentTypeId(raw_type)
            starts_at = datetime.fromisoformat(raw_start)
            for_appointment_id = UUID(raw_for) if raw_for is not None else None
        except (ValueError, TypeError) as exc:
            raise InvalidSlotIdError("Slot identifier contains invalid fields.") from exc

        if starts_at.tzinfo is None:
            raise InvalidSlotIdError("Slot identifier timestamp must be timezone-aware.")

        expires_at = datetime.fromtimestamp(raw_exp, tz=UTC)
        if now.astimezone(UTC) >= expires_at:
            raise SlotExpiredError("Selected slot has expired; please request fresh availability.")

        return SlotPayload(
            type_id=type_id,
            starts_at=starts_at.astimezone(UTC),
            expires_at=expires_at,
            for_appointment_id=for_appointment_id,
        )

    def sign_cursor(
        self,
        *,
        offset: int,
        type_id: AppointmentTypeId,
        date_from: date,
        date_to: date,
        time_from: time | None,
        time_to: time | None,
        preferred_time: time | None,
        limit: int,
        for_appointment_id: UUID | None,
    ) -> str:
        """Sign an availability pagination cursor bound to the full query parameters."""
        payload: dict[str, Any] = {
            "v": 1,
            "o": offset,
            **_cursor_query_fields(
                type_id=type_id,
                date_from=date_from,
                date_to=date_to,
                time_from=time_from,
                time_to=time_to,
                preferred_time=preferred_time,
                limit=limit,
                for_appointment_id=for_appointment_id,
            ),
        }
        return _sign_and_encode(self._secret_key, _CURSOR_DOMAIN_PREFIX, payload)

    def verify_cursor(
        self,
        cursor: str,
        *,
        type_id: AppointmentTypeId,
        date_from: date,
        date_to: date,
        time_from: time | None,
        time_to: time | None,
        preferred_time: time | None,
        limit: int,
        for_appointment_id: UUID | None,
    ) -> int:
        """Verify cursor HMAC signature and exact query-parameter match, returning offset."""
        data = _verify_and_decode(self._secret_key, _CURSOR_DOMAIN_PREFIX, cursor)
        if data is None or not _has_version_one(data):
            raise ValidationDomainError("Invalid pagination cursor.")

        raw_offset = data.get("o")
        if not _is_strict_int(raw_offset) or raw_offset < 0:
            raise ValidationDomainError("Invalid pagination cursor.")

        expected = _cursor_query_fields(
            type_id=type_id,
            date_from=date_from,
            date_to=date_to,
            time_from=time_from,
            time_to=time_to,
            preferred_time=preferred_time,
            limit=limit,
            for_appointment_id=for_appointment_id,
        )
        if any(data.get(key) != val for key, val in expected.items()):
            raise ValidationDomainError(
                "Pagination cursor does not match the requested availability query."
            )

        return raw_offset


class AppointmentTokenSigner:
    """Signs and verifies short-lived, appointment-scoped X-Appointment-Token values."""

    def __init__(self, secret_key: bytes, ttl_seconds: int = APPOINTMENT_TOKEN_TTL_SECONDS) -> None:
        if not secret_key:
            raise ValidationDomainError("Appointment token secret key must not be empty.")
        if ttl_seconds <= 0:
            raise ValidationDomainError("Appointment token TTL must be positive.")
        self._secret_key = secret_key
        self._ttl_seconds = ttl_seconds

    def sign(self, *, appointment_id: UUID, now: datetime) -> tuple[str, datetime]:
        """Mint an opaque appointment-scoped verification token and its UTC expiration time."""
        if now.tzinfo is None:
            raise ValidationDomainError("Current timestamp must be timezone-aware.")
        expires_at = (now.astimezone(UTC) + timedelta(seconds=self._ttl_seconds)).replace(
            microsecond=0
        )
        payload: dict[str, Any] = {
            "v": 1,
            "a": str(appointment_id),
            "e": int(expires_at.timestamp()),
        }
        return _sign_and_encode(self._secret_key, _APPT_DOMAIN_PREFIX, payload), expires_at

    def verify(
        self,
        token: str,
        *,
        expected_appointment_id: UUID,
        now: datetime,
        expiry_grace: timedelta = timedelta(0),
    ) -> AppointmentTokenPayload:
        """Verify signature, appointment scope, and expiry.

        Raises VerificationExpiredError (403 verification_expired) only when the
        signature and appointment scope match but the fixed TTL has elapsed, so
        expired tokens never increment brute-force lockout counters.

        ``expiry_grace`` accepts a genuine token for that long after it expires. Only the
        HTTP layer uses it, to let a retry replay an already-completed idempotent write;
        every use case still verifies with no grace before it writes anything.
        """
        if now.tzinfo is None:
            raise ValidationDomainError("Current timestamp must be timezone-aware.")
        data = _verify_and_decode(self._secret_key, _APPT_DOMAIN_PREFIX, token)
        if data is None or not _has_version_one(data):
            raise VerificationFailedError("Invalid appointment verification token.")

        raw_appt = data.get("a")
        raw_exp = data.get("e")
        if not isinstance(raw_appt, str) or not _is_strict_int(raw_exp):
            raise VerificationFailedError("Invalid appointment verification token.")

        try:
            appointment_id = UUID(raw_appt)
        except ValueError as exc:
            raise VerificationFailedError("Invalid appointment verification token.") from exc

        if appointment_id != expected_appointment_id:
            raise VerificationFailedError("Verification token is not valid for this appointment.")

        expires_at = datetime.fromtimestamp(raw_exp, tz=UTC)
        if now.astimezone(UTC) >= expires_at + expiry_grace:
            raise VerificationExpiredError(
                "Appointment verification token has expired; please verify again."
            )

        return AppointmentTokenPayload(appointment_id=appointment_id, expires_at=expires_at)
