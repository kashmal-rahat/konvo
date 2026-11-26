"""Domain-separated HMAC-SHA256 subkey derivation (HKDF-SHA256) and hashing helpers."""

from __future__ import annotations

import hashlib
import hmac
import json
from enum import StrEnum

from scheduling_api.domain.errors import ValidationDomainError
from scheduling_api.domain.normalization import (
    normalize_confirmation_code,
    normalize_patient_name,
)

_HKDF_SALT = b"riverbend-hmac-subkey-v1"


class HmacPurpose(StrEnum):
    """Explicit domain-separation purposes derived from HASH_HMAC_KEY."""

    LOCKOUT_NAME = "lockout_name"
    LOCKOUT_CODE = "lockout_code"
    CLIENT_IP = "client_ip"
    SESSION_REF = "session_ref"
    REQUEST_HASH = "request_hash"


class DomainSeparatedHasher:
    """Derives isolated 32-byte HMAC-SHA256 subkeys per purpose via RFC 5869 HKDF-SHA256."""

    def __init__(self, master_key: bytes) -> None:
        if not master_key:
            raise ValidationDomainError("HASH_HMAC_KEY must not be empty.")
        # HKDF-Extract(salt, IKM) -> PRK (32 bytes)
        prk = hmac.new(_HKDF_SALT, master_key, hashlib.sha256).digest()
        # HKDF-Expand(PRK, info=purpose, L=32) -> T(1) = HMAC(PRK, info || 0x01)
        self._subkeys: dict[HmacPurpose, bytes] = {
            purpose: hmac.new(prk, purpose.value.encode("ascii") + b"\x01", hashlib.sha256).digest()
            for purpose in HmacPurpose
        }

    def derive_subkey(self, purpose: HmacPurpose) -> bytes:
        """Return the derived 32-byte subkey for a specific purpose."""
        return self._subkeys[purpose]

    def hash_value(self, purpose: HmacPurpose, value: str) -> str:
        """Compute lowercase 64-char hex HMAC-SHA256 using the purpose-specific subkey."""
        return hmac.new(self._subkeys[purpose], value.encode("utf-8"), hashlib.sha256).hexdigest()

    def verify_hash(self, purpose: HmacPurpose, value: str, expected_hex: str) -> bool:
        """Constant-time verification of a domain-separated HMAC digest."""
        computed = self.hash_value(purpose, value)
        return hmac.compare_digest(computed, expected_hex)

    def hash_lockout_name(self, patient_name: str) -> str:
        """Hash a normalized patient name for verification lockout tracking."""
        return self.hash_value(HmacPurpose.LOCKOUT_NAME, normalize_patient_name(patient_name))

    def hash_lockout_code(self, code: str) -> str:
        """Hash a normalized confirmation code for verification lockout tracking."""
        return self.hash_value(HmacPurpose.LOCKOUT_CODE, normalize_confirmation_code(code))

    def hash_client_ip_prefix(self, ip_prefix: str) -> str:
        """Hash a truncated client IP prefix (IPv4 /24 or IPv6 /64) for lockout tracking."""
        cleaned = ip_prefix.strip().lower()
        if not cleaned:
            raise ValidationDomainError("Client IP prefix must not be empty.")
        return self.hash_value(HmacPurpose.CLIENT_IP, cleaned)

    def hash_session_ref(self, session_id: str) -> str:
        """Hash a session identifier for idempotency scoping and non-PII logging."""
        cleaned = session_id.strip()
        if not cleaned:
            raise ValidationDomainError("Session identifier must not be empty.")
        return self.hash_value(HmacPurpose.SESSION_REF, cleaned)

    def hash_request_payload(self, payload: object) -> str:
        """Hash a canonical JSON request payload for idempotency payload-mismatch checks."""
        canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=True)
        return self.hash_value(HmacPurpose.REQUEST_HASH, canonical)
