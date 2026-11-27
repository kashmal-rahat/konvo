"""Shared chat access code normalisation, constant-time HMAC verification, and lockout."""

from __future__ import annotations

import hmac
import math
import time
from collections import deque
from collections.abc import Callable

from conversation_gateway.security.hashing import GatewayHasher, HmacPurpose
from conversation_gateway.security.rate_limit import RateLimitDecision

MIN_ACCESS_CODE_LENGTH = 12
_MAX_TRACKED_KEYS = 10_000
_CROCKFORD_EQUIVALENTS = str.maketrans({"I": "1", "L": "1", "O": "0"})


def normalize_access_code(raw: str) -> str:
    """Normalise an access code: trim, remove hyphens/spaces, uppercase, Crockford I/L->1, O->0."""
    compact = "".join(ch for ch in raw.strip() if ch != "-" and not ch.isspace())
    return compact.upper().translate(_CROCKFORD_EQUIVALENTS)


class AccessCodeVerifier:
    """Constant-time domain-separated HMAC verifier for the shared chat access code."""

    def __init__(self, *, hasher: GatewayHasher, secret_code: str | None) -> None:
        self._hasher = hasher
        normalized_secret = normalize_access_code(secret_code) if secret_code else ""
        self._configured = bool(normalized_secret)
        self._expected_digest = hasher.hash_value(HmacPurpose.ACCESS_CODE, normalized_secret)

    def verify(self, candidate: str) -> bool:
        """Compare HMAC(subkey, normalize(candidate)) against secret HMAC in constant time."""
        normalized = normalize_access_code(candidate)
        candidate_digest = self._hasher.hash_value(HmacPurpose.ACCESS_CODE, normalized)
        matches = hmac.compare_digest(candidate_digest, self._expected_digest)
        return self._configured and bool(normalized) and matches


class InMemoryAccessCodeLockout:
    """Per-instance brute-force lockout for wrong access codes using the monotonic clock."""

    def __init__(
        self,
        *,
        max_failures: int = 5,
        window_seconds: float = 900.0,
        lockout_seconds: float = 900.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_failures = max_failures
        self._window_seconds = window_seconds
        self._lockout_seconds = lockout_seconds
        self._monotonic_fn = monotonic_fn
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    def _evict_if_oversized(self, now: float) -> None:
        if len(self._failures) < _MAX_TRACKED_KEYS:
            return
        cutoff = now - self._window_seconds
        expired_locks = [k for k, until in self._locked_until.items() if until <= now]
        for key in expired_locks:
            del self._locked_until[key]
        stale = [
            k
            for k, dq in self._failures.items()
            if k not in self._locked_until and (not dq or dq[-1] <= cutoff)
        ]
        for key in stale:
            del self._failures[key]
        if len(self._failures) >= _MAX_TRACKED_KEYS:
            oldest_key = next(iter(self._failures))
            self._failures.pop(oldest_key, None)
            self._locked_until.pop(oldest_key, None)

    def check(self, key_hash: str) -> RateLimitDecision:
        """Return whether key_hash is currently allowed or locked out."""
        now = self._monotonic_fn()
        locked_until = self._locked_until.get(key_hash)
        if locked_until is not None:
            if now < locked_until:
                retry_after = max(1, math.ceil(locked_until - now))
                return RateLimitDecision(allowed=False, retry_after_seconds=retry_after)
            self._locked_until.pop(key_hash, None)
            self._failures.pop(key_hash, None)
        return RateLimitDecision(allowed=True)

    def record_failure(self, key_hash: str) -> None:
        """Record one wrong-code failure and engage lockout once max_failures is reached."""
        now = self._monotonic_fn()
        cutoff = now - self._window_seconds
        bucket = self._failures.get(key_hash)
        if bucket is None:
            self._evict_if_oversized(now)
            bucket = deque()
            self._failures[key_hash] = bucket

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        bucket.append(now)
        if len(bucket) >= self._max_failures:
            self._locked_until[key_hash] = now + self._lockout_seconds
