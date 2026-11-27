"""Domain-separated HMAC-SHA256 subkey derivation matching scheduling-api (RFC 5869 HKDF)."""

from __future__ import annotations

import hashlib
import hmac
from enum import StrEnum

# Must match scheduling_api/domain/hashing.py byte-for-byte so gateway-forwarded
# X-Client-Ip-Hash and X-Session-Ref-Hash digests align across services.
_HKDF_SALT = b"riverbend-hmac-subkey-v1"


class HmacPurpose(StrEnum):
    """Explicit domain-separation purposes derived from HASH_HMAC_KEY."""

    LOCKOUT_NAME = "lockout_name"
    LOCKOUT_CODE = "lockout_code"
    CLIENT_IP = "client_ip"
    SESSION_REF = "session_ref"
    REQUEST_HASH = "request_hash"
    ACCESS_CODE = "access_code"


class GatewayHasher:
    """Derives isolated 32-byte HMAC-SHA256 subkeys per purpose from HASH_HMAC_KEY."""

    def __init__(self, master_key: bytes) -> None:
        if not master_key:
            msg = "HASH_HMAC_KEY must not be empty."
            raise ValueError(msg)
        prk = hmac.new(_HKDF_SALT, master_key, hashlib.sha256).digest()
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

    def hash_client_ip_prefix(self, ip_prefix: str) -> str:
        """Hash a truncated IPv4 /24 or IPv6 /64 client IP prefix."""
        cleaned = ip_prefix.strip().lower()
        if not cleaned:
            msg = "Client IP prefix must not be empty."
            raise ValueError(msg)
        return self.hash_value(HmacPurpose.CLIENT_IP, cleaned)

    def hash_session_ref(self, session_id: str) -> str:
        """Hash a session identifier for idempotency scoping and non-PII logging."""
        cleaned = session_id.strip()
        if not cleaned:
            msg = "Session identifier must not be empty."
            raise ValueError(msg)
        return self.hash_value(HmacPurpose.SESSION_REF, cleaned)
