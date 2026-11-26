"""Verification lockout storage port for server-side brute-force protection."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Protocol, TypeVar

from scheduling_api.domain.models import LockoutStatus

_T = TypeVar("_T")


class VerificationLockoutStore(Protocol):
    """Async store tracking hashed verification attempts and sliding-window lockouts."""

    async def check_locked(
        self,
        *,
        target_key_hash: str,
        client_key_hash: str,
        now: datetime,
    ) -> LockoutStatus:
        """Check whether either the target hash (5/hr) or client IP hash (20/hr) is locked."""
        ...

    async def record_attempt(
        self,
        *,
        target_key_hash: str,
        client_key_hash: str,
        success: bool,
        now: datetime,
    ) -> None:
        """Record a verification attempt (expired X-Appointment-Tokens must never call this)."""
        ...

    async def run_with_lockout(
        self,
        *,
        target_key_hash: str,
        client_key_hash: str,
        now: datetime,
        lookup: Callable[[], Awaitable[tuple[bool, _T]]],
    ) -> _T:
        """Reserve an attempt slot under lockout, run lookup unlocked, then mark match.

        Implementations must NOT hold a database connection or lock while awaiting ``lookup``
        so concurrent verifications cannot exhaust the connection pool.
        """
        ...
