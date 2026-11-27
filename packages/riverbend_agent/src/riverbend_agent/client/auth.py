"""Google-signed OIDC ID-token providers for service-to-service scheduling-api auth."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Callable
from typing import Protocol

from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

_REFRESH_BUFFER_SECONDS = 60.0
_FALLBACK_TTL_SECONDS = 3000.0


class IdTokenProvider(Protocol):
    """Provides bearer tokens for authenticating to scheduling-api."""

    async def get_token(self, audience: str) -> str | None:
        """Return a Google-signed OIDC ID token for audience, or None when disabled locally."""
        ...


class NoopIdTokenProvider:
    """Local development bypass that attaches no Authorization header."""

    async def get_token(self, audience: str) -> str | None:
        """Return None so local scheduling-api requests run without GCP credentials."""
        _ = audience
        return None


def _extract_jwt_exp(token: str) -> float | None:
    """Decode the unverified JWT payload 'exp' claim purely for local cache TTL scheduling."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload_b64 + padding)
        claims = json.loads(decoded.decode("utf-8"))
    except Exception:
        return None
    if isinstance(claims, dict):
        exp = claims.get("exp")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool):
            return float(exp)
    return None


class GoogleIdTokenProvider:
    """Fetches and caches Google-signed OIDC ID tokens for Cloud Run service-to-service calls."""

    def __init__(
        self,
        *,
        fetcher: Callable[[object, str], str] | None = None,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self._fetcher: Callable[[object, str], str] = (
            fetcher if fetcher is not None else id_token.fetch_id_token
        )
        self._request: object = google_requests.Request() if fetcher is None else object()
        self._time_fn = time_fn
        self._lock = asyncio.Lock()
        self._cache: dict[str, tuple[str, float]] = {}

    async def get_token(self, audience: str) -> str | None:
        """Return a cached or freshly fetched Google OIDC ID token for audience."""
        now = self._time_fn()
        cached = self._cache.get(audience)
        if cached is not None and now < cached[1] - _REFRESH_BUFFER_SECONDS:
            return cached[0]

        async with self._lock:
            now = self._time_fn()
            cached = self._cache.get(audience)
            if cached is not None and now < cached[1] - _REFRESH_BUFFER_SECONDS:
                return cached[0]

            fetched = await asyncio.to_thread(self._fetcher, self._request, audience)
            exp = _extract_jwt_exp(fetched)
            expires_at = exp if exp is not None else now + _FALLBACK_TTL_SECONDS
            self._cache[audience] = (fetched, expires_at)
            return fetched
