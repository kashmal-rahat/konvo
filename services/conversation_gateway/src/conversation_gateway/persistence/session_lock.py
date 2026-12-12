"""Row-based session lease lock (uses database now() and zero open transactions across streams)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from riverbend_agent.clock import SystemClock


class TurnInProgressError(Exception):
    """Raised when another turn holds the session lease beyond the wait budget."""


@dataclass(frozen=True, slots=True)
class SessionLease:
    """Owned row lease handle for one active turn on one chat session."""

    session_id: str
    owner_id: UUID
    expires_at: datetime


class SessionLockStore(Protocol):
    """Protocol for acquiring and owner-checked releasing per-session row leases."""

    async def acquire(
        self,
        session_id: str,
        *,
        ttl_seconds: float = 45.0,
        retry_interval_seconds: float = 0.2,
        wait_timeout_seconds: float = 2.0,
    ) -> SessionLease:
        """Acquire a session lease, retrying until wait_timeout_seconds then raising."""
        ...

    async def release(self, lease: SessionLease) -> None:
        """Release the lease ONLY if still owned by lease.owner_id."""
        ...

    async def renew(
        self,
        lease: SessionLease,
        *,
        ttl_seconds: float = 45.0,
    ) -> SessionLease | None:
        """Extend an active, still-owned lease; return None if expired or lost."""
        ...


# Always uses PostgreSQL's own now() so frozen CLINIC_CLOCK_OVERRIDE or host clock skew
# can never prevent a crashed turn's lease from expiring (PLAN §5.5).
_ACQUIRE_SQL = text(
    """
    INSERT INTO session_locks (session_id, owner_id, expires_at)
    VALUES (:session_id, :owner_id, now() + make_interval(secs => :ttl_seconds))
    ON CONFLICT (session_id) DO UPDATE
      SET owner_id = EXCLUDED.owner_id,
          expires_at = now() + make_interval(secs => :ttl_seconds)
    WHERE session_locks.expires_at < now()
    RETURNING owner_id, expires_at
    """
)

_RELEASE_SQL = text(
    """
    DELETE FROM session_locks
    WHERE session_id = :session_id AND owner_id = :owner_id
    """
)

_RENEW_SQL = text(
    """
    UPDATE session_locks
    SET expires_at = now() + make_interval(secs => :ttl_seconds)
    WHERE session_id = :session_id AND owner_id = :owner_id AND expires_at > now()
    RETURNING expires_at
    """
)


class PostgresSessionLockStore:
    """PostgreSQL row-lease store using database now() and autocommitted upsert/delete.

    No transaction is ever held open across LLM streaming or tool calls.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._engine = engine
        self._monotonic = monotonic_fn

    async def _try_acquire_once(
        self,
        session_id: str,
        owner_id: UUID,
        *,
        ttl_seconds: float,
    ) -> SessionLease | None:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                _ACQUIRE_SQL,
                {
                    "session_id": session_id,
                    "owner_id": owner_id,
                    "ttl_seconds": float(ttl_seconds),
                },
            )
            row = result.first()
        if row is not None:
            return SessionLease(
                session_id=session_id,
                owner_id=owner_id,
                expires_at=row.expires_at,
            )
        return None

    async def acquire(
        self,
        session_id: str,
        *,
        ttl_seconds: float = 45.0,
        retry_interval_seconds: float = 0.2,
        wait_timeout_seconds: float = 2.0,
    ) -> SessionLease:
        """Atomically acquire or take over an expired session lease, retrying up to 2 s."""
        owner_id = uuid4()
        deadline = self._monotonic() + wait_timeout_seconds
        while True:
            lease = await self._try_acquire_once(session_id, owner_id, ttl_seconds=ttl_seconds)
            if lease is not None:
                return lease
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise TurnInProgressError("Another turn is currently in progress for this session.")
            await asyncio.sleep(min(retry_interval_seconds, remaining))

    async def release(self, lease: SessionLease) -> None:
        """Owner-checked DELETE ensuring a turn never releases another turn's lease."""
        async with self._engine.begin() as conn:
            await conn.execute(
                _RELEASE_SQL,
                {"session_id": lease.session_id, "owner_id": lease.owner_id},
            )

    async def renew(
        self,
        lease: SessionLease,
        *,
        ttl_seconds: float = 45.0,
    ) -> SessionLease | None:
        """Atomically renew an active lease owned by lease.owner_id, or return None if lost."""
        async with self._engine.begin() as conn:
            result = await conn.execute(
                _RENEW_SQL,
                {
                    "session_id": lease.session_id,
                    "owner_id": lease.owner_id,
                    "ttl_seconds": float(ttl_seconds),
                },
            )
            row = result.first()
        if row is None:
            return None
        return SessionLease(
            session_id=lease.session_id,
            owner_id=lease.owner_id,
            expires_at=row.expires_at,
        )


class InMemorySessionLockStore:
    """In-memory row-lease store using real wall time (never a frozen scheduling clock)."""

    def __init__(
        self,
        *,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = SystemClock()
        self._monotonic = monotonic_fn
        self._locks: dict[str, SessionLease] = {}

    def active_lock_count(self) -> int:
        """Return number of currently stored lock rows (for test assertions)."""
        return len(self._locks)

    async def acquire(
        self,
        session_id: str,
        *,
        ttl_seconds: float = 45.0,
        retry_interval_seconds: float = 0.2,
        wait_timeout_seconds: float = 2.0,
    ) -> SessionLease:
        """Acquire or take over an expired in-memory lease using real SystemClock time."""
        owner_id = uuid4()
        deadline = self._monotonic() + wait_timeout_seconds
        while True:
            now = self._clock.now()
            existing = self._locks.get(session_id)
            if existing is None or existing.expires_at < now:
                lease = SessionLease(
                    session_id=session_id,
                    owner_id=owner_id,
                    expires_at=now + timedelta(seconds=ttl_seconds),
                )
                self._locks[session_id] = lease
                return lease
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise TurnInProgressError("Another turn is currently in progress for this session.")
            await asyncio.sleep(min(retry_interval_seconds, remaining))

    async def release(self, lease: SessionLease) -> None:
        """Owner-checked release."""
        existing = self._locks.get(lease.session_id)
        if existing is not None and existing.owner_id == lease.owner_id:
            del self._locks[lease.session_id]

    async def renew(
        self,
        lease: SessionLease,
        *,
        ttl_seconds: float = 45.0,
    ) -> SessionLease | None:
        """Extend an active, still-owned in-memory lease; never revive an expired one."""
        now = self._clock.now()
        existing = self._locks.get(lease.session_id)
        if existing is None or existing.owner_id != lease.owner_id or existing.expires_at <= now:
            return None
        renewed = SessionLease(
            session_id=lease.session_id,
            owner_id=lease.owner_id,
            expires_at=now + timedelta(seconds=ttl_seconds),
        )
        self._locks[lease.session_id] = renewed
        return renewed
