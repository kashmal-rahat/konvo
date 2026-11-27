"""In-app per-IP (per-instance) sliding-window rate limiter keyed by HMAC IP hash."""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

_MAX_TRACKED_KEYS = 10_000


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Outcome of a per-IP rate-limit check."""

    allowed: bool
    retry_after_seconds: int = 0


class InMemoryRateLimiter:
    """Per-instance sliding-window rate limiter storing only opaque hashed IP keys."""

    def __init__(
        self,
        *,
        max_requests: int,
        window_seconds: float = 60.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._monotonic_fn = monotonic_fn
        self._buckets: dict[str, deque[float]] = {}

    def _evict_if_oversized(self, now: float) -> None:
        if len(self._buckets) < _MAX_TRACKED_KEYS:
            return
        cutoff = now - self._window_seconds
        stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] < cutoff]
        for key in stale:
            del self._buckets[key]
        if len(self._buckets) >= _MAX_TRACKED_KEYS:
            oldest_key = next(iter(self._buckets))
            del self._buckets[oldest_key]

    def check(self, key_hash: str) -> RateLimitDecision:
        """Record a request attempt and return whether it is within the per-IP limit."""
        now = self._monotonic_fn()
        cutoff = now - self._window_seconds
        bucket = self._buckets.get(key_hash)
        if bucket is None:
            self._evict_if_oversized(now)
            bucket = deque()
            self._buckets[key_hash] = bucket

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= self._max_requests:
            retry_after = max(1, math.ceil((bucket[0] + self._window_seconds) - now))
            return RateLimitDecision(allowed=False, retry_after_seconds=retry_after)

        bucket.append(now)
        return RateLimitDecision(allowed=True)
