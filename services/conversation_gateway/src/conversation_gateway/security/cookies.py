"""HMAC-SHA256 signed __Host- session cookie signing and constant-time verification."""

from __future__ import annotations

import hashlib
import hmac
import re

SESSION_COOKIE_NAME = "__Host-riverbend_session"
_COOKIE_VERSION = "v1"
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class SessionCookieSigner:
    """Signs and verifies opaque anonymous session IDs using SESSION_COOKIE_KEY."""

    def __init__(self, secret_key: bytes) -> None:
        if not secret_key:
            msg = "SESSION_COOKIE_KEY must not be empty."
            raise ValueError(msg)
        self._key = secret_key

    def _mac(self, session_id: str) -> str:
        payload = f"{_COOKIE_VERSION}.{session_id}".encode("ascii")
        return hmac.new(self._key, payload, hashlib.sha256).hexdigest()

    def sign(self, session_id: str) -> str:
        """Sign a session_id into ``v1.<session_id>.<hex_hmac>``."""
        if not _SESSION_ID_RE.fullmatch(session_id):
            msg = "Invalid session_id format."
            raise ValueError(msg)
        return f"{_COOKIE_VERSION}.{session_id}.{self._mac(session_id)}"

    def verify(self, cookie_value: str | None) -> str | None:
        """Verify signature and return session_id if authentic, else None."""
        if not cookie_value or len(cookie_value) > 256:
            return None
        parts = cookie_value.split(".")
        if len(parts) != 3:
            return None
        version, session_id, signature = parts
        if version != _COOKIE_VERSION:
            return None
        if not _SESSION_ID_RE.fullmatch(session_id):
            return None
        if not _HEX64_RE.fullmatch(signature):
            return None
        expected = self._mac(session_id)
        if not hmac.compare_digest(expected, signature):
            return None
        return session_id
