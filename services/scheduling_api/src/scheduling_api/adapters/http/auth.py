"""Gateway SA Google OIDC ID-token verification (with cert caching) and header extraction."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from fastapi import Request
from google.auth import transport as google_transport
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from scheduling_api.adapters.http.errors import GatewayAuthenticationError
from scheduling_api.config import SchedulingApiSettings
from scheduling_api.domain.errors import ValidationDomainError
from scheduling_api.domain.hashing import DomainSeparatedHasher

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_AGE_RE = re.compile(r"(?:^|,)\s*max-age\s*=\s*(\d+)\b", re.IGNORECASE)
_VALID_GOOGLE_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})
_MAX_CERT_CACHE_TTL_SECONDS = 24 * 60 * 60


class IdTokenVerifier(Protocol):
    """Protocol verifying Google-signed OIDC ID tokens from the trusted gateway SA."""

    async def verify(self, token: str) -> dict[str, Any]:
        """Verify token signature, expiry, and audience; return claims dict."""
        ...


def _parse_cache_max_age(headers: object) -> int | None:
    """Extract Cache-Control max-age seconds when cacheable; return None if no-store/no-cache."""
    if not isinstance(headers, dict):
        return None
    cache_control = ""
    for key, val in headers.items():
        if str(key).lower() == "cache-control":
            cache_control = str(val)
            break
    lowered = cache_control.lower()
    if not lowered or "no-store" in lowered or "no-cache" in lowered:
        return None
    match = _MAX_AGE_RE.search(lowered)
    if match is None:
        return None
    seconds = int(match.group(1))
    if seconds <= 0:
        return None
    return min(seconds, _MAX_CERT_CACHE_TTL_SECONDS)


class CachingTransportRequest(google_transport.Request):
    """Thread-safe google-auth Request wrapper caching GET 200 cert responses by Cache-Control.

    ``google.oauth2.id_token.verify_oauth2_token`` fetches Google's public certificate
    endpoint on every call unless the supplied ``google.auth.transport.Request`` caches
    responses according to ``Cache-Control: max-age``.
    """

    def __init__(
        self,
        *,
        inner: Callable[..., google_transport.Response] | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner: Callable[..., google_transport.Response] = (
            inner if inner is not None else google_requests.Request()
        )
        self._monotonic = monotonic_clock
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, google_transport.Response]] = {}

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        **kwargs: object,
    ) -> google_transport.Response:
        """Serve cached GET 200 responses until Cache-Control max-age expires."""
        if method.upper() == "GET" and body is None:
            now = self._monotonic()
            with self._lock:
                entry = self._cache.get(url)
                if entry is not None and now < entry[0]:
                    return entry[1]

        response = self._inner(
            url,
            method=method,
            body=body,
            headers=headers,
            timeout=timeout,
            **kwargs,
        )
        if method.upper() == "GET" and getattr(response, "status", None) == 200:
            ttl = _parse_cache_max_age(getattr(response, "headers", None))
            if ttl is not None:
                expires_at = self._monotonic() + ttl
                with self._lock:
                    self._cache[url] = (expires_at, response)
        return response


class GoogleOidcIdTokenVerifier:
    """Production Google OIDC ID token verifier using google-auth with cert caching."""

    def __init__(self, *, audience: str) -> None:
        self._audience = audience
        self._transport = CachingTransportRequest()

    async def verify(self, token: str) -> dict[str, Any]:
        """Verify Google OIDC token in a worker thread without blocking the event loop."""
        claims: dict[str, Any] = await asyncio.to_thread(
            id_token.verify_oauth2_token,
            token,
            self._transport,
            self._audience,
        )
        return claims


@dataclass(frozen=True, slots=True)
class CallerContext:
    """Verified caller identity and hashed lockout/idempotency scoping keys."""

    caller: str
    is_trusted_gateway: bool
    client_key_hash: str
    session_ref_hash: str
    has_session_ref_hash: bool = False


def truncate_ip_prefix(raw_ip: str | None) -> str:
    """Truncate an IPv4 address to /24 or IPv6 address to /64 (handling IPv4-mapped IPv6)."""
    if not raw_ip or not raw_ip.strip():
        return "peer:unknown"
    cleaned = raw_ip.strip()
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return f"peer:{cleaned.lower()}"

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    if isinstance(addr, ipaddress.IPv4Address):
        return str(ipaddress.ip_network(f"{addr}/24", strict=False))
    return str(ipaddress.ip_network(f"{addr}/64", strict=False))


def _validate_hex64_header(value: str, header_name: str) -> str:
    cleaned = value.strip()
    if not _HEX64_RE.fullmatch(cleaned):
        raise ValidationDomainError(
            f"{header_name} must be a 64-character lowercase hexadecimal HMAC-SHA256 digest."
        )
    return cleaned


class GatewayAuthService:
    """Authenticates gateway SA callers and extracts trusted vs fallback HMAC scoping headers."""

    def __init__(
        self,
        *,
        settings: SchedulingApiSettings,
        hasher: DomainSeparatedHasher,
        id_token_verifier: IdTokenVerifier | None = None,
    ) -> None:
        self._settings = settings
        self._hasher = hasher
        if id_token_verifier is not None:
            self._verifier: IdTokenVerifier | None = id_token_verifier
        elif settings.id_token_audience:
            self._verifier = GoogleOidcIdTokenVerifier(audience=settings.id_token_audience)
        else:
            self._verifier = None

    async def authenticate(self, request: Request) -> CallerContext:
        """Resolve caller identity and trusted X-Client-Ip-Hash / X-Session-Ref-Hash headers."""
        caller, is_trusted = await self._resolve_identity(request)

        peer_host = request.client.host if request.client is not None else None
        fallback_client_hash = self._hasher.hash_client_ip_prefix(truncate_ip_prefix(peer_host))
        fallback_session_hash = self._hasher.hash_session_ref("unauthenticated")

        if is_trusted:
            raw_ip_hash = request.headers.get("X-Client-Ip-Hash")
            raw_session_hash = request.headers.get("X-Session-Ref-Hash")
            client_key_hash = (
                _validate_hex64_header(raw_ip_hash, "X-Client-Ip-Hash")
                if raw_ip_hash is not None and raw_ip_hash.strip()
                else fallback_client_hash
            )
            if raw_session_hash is not None and raw_session_hash.strip():
                session_ref_hash = _validate_hex64_header(raw_session_hash, "X-Session-Ref-Hash")
                has_session_ref_hash = True
            else:
                session_ref_hash = fallback_session_hash
                has_session_ref_hash = False
        else:
            # Never trust client-supplied IP or session hashes from untrusted callers
            client_key_hash = fallback_client_hash
            session_ref_hash = fallback_session_hash
            has_session_ref_hash = False

        return CallerContext(
            caller=caller,
            is_trusted_gateway=is_trusted,
            client_key_hash=client_key_hash,
            session_ref_hash=session_ref_hash,
            has_session_ref_hash=has_session_ref_hash,
        )

    async def _resolve_identity(self, request: Request) -> tuple[str, bool]:
        if self._settings.require_gateway_auth:
            auth_header = request.headers.get("Authorization")
            if not auth_header or not auth_header.startswith("Bearer "):
                raise GatewayAuthenticationError("Missing or invalid gateway Authorization header.")
            raw_token = auth_header.removeprefix("Bearer ").strip()
            if not raw_token or self._verifier is None:
                raise GatewayAuthenticationError("Gateway token verifier is unavailable.")

            try:
                claims = await self._verifier.verify(raw_token)
            except Exception as exc:
                raise GatewayAuthenticationError("Gateway ID token verification failed.") from exc

            issuer = str(claims.get("iss", ""))
            email = str(claims.get("email", ""))
            email_verified = claims.get("email_verified") is True
            expected_email = (self._settings.trusted_gateway_sa_email or "").strip().lower()

            if (
                issuer not in _VALID_GOOGLE_ISSUERS
                or not email_verified
                or not expected_email
                or not hmac.compare_digest(email.strip().lower(), expected_email)
            ):
                raise GatewayAuthenticationError("Caller identity is not an authorized gateway SA.")

            return email.strip().lower(), True

        if self._settings.is_local and self._settings.trust_local_gateway_headers:
            return "local-gateway", True

        return "local-untrusted", False
