"""Voice call usage ledger and rolling 24-hour limit enforcement (PostgreSQL & in-memory)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from riverbend_agent.clock import Clock, SystemClock

VoiceLimitScope = Literal["session_calls", "session_minutes", "total_minutes"]

# Fixed signed 64-bit advisory lock key ("RBVCRSV1") serializing voice_calls reservations.
_RESERVE_ADVISORY_LOCK_KEY = 0x5242_5643_5253_5631
_MIN_GRANT_SECONDS = 60
_STALE_HEARTBEAT_SECONDS = 60
_FINISH_OVERRUN_CAP_SECONDS = 30
_ROLLING_WINDOW_HOURS = 24


@dataclass(frozen=True)
class VoiceLimits:
    """Per-call, per-session, and total rolling 24-hour voice limits."""

    max_call_seconds: int
    calls_per_session: int
    seconds_per_session: int
    seconds_total: int


class VoiceLimitReached(Exception):
    """Raised when reserving a voice call would exceed a per-session or total limit."""

    scope: VoiceLimitScope

    def __init__(self, scope: VoiceLimitScope, message: str | None = None) -> None:
        self.scope = scope
        super().__init__(message or f"Voice limit reached ({scope}).")


class VoiceCallStore(Protocol):
    """Protocol reserving, heartbeating, and finishing non-PII voice call usage rows."""

    async def reserve(self, *, call_id: str, session_id: str, limits: VoiceLimits) -> int:
        """Reserve a voice call and return granted max_seconds, or raise VoiceLimitReached."""
        ...

    async def heartbeat(self, call_id: str) -> None:
        """Refresh last_seen_at for an open voice call."""
        ...

    async def finish(self, call_id: str, *, connected: bool) -> None:
        """Record final used_seconds (connected=True) or remove row (connected=False)."""
        ...


def _compute_grant(
    *,
    session_calls: int,
    session_seconds: int,
    total_seconds: int,
    limits: VoiceLimits,
) -> int:
    """Compute granted call seconds or raise VoiceLimitReached."""
    if limits.max_call_seconds <= 0:
        msg = "max_call_seconds must be positive."
        raise ValueError(msg)
    if session_calls >= limits.calls_per_session:
        raise VoiceLimitReached("session_calls")

    min_grant = min(_MIN_GRANT_SECONDS, limits.max_call_seconds)
    session_remaining = limits.seconds_per_session - session_seconds
    if session_remaining < min_grant:
        raise VoiceLimitReached("session_minutes")

    total_remaining = limits.seconds_total - total_seconds
    if total_remaining < min_grant:
        raise VoiceLimitReached("total_minutes")

    return min(limits.max_call_seconds, session_remaining, total_remaining)


_ADVISORY_LOCK_SQL = text("SELECT pg_advisory_xact_lock(:lock_key)")

# Uses PostgreSQL now() exclusively so clock skew or frozen CLINIC_CLOCK_OVERRIDE has no effect.
_USAGE_SUMMARY_SQL = text(
    """
    SELECT
        COUNT(*) FILTER (WHERE session_id = :session_id) AS session_calls,
        COALESCE(
            SUM(
                CASE
                    WHEN used_seconds IS NOT NULL THEN used_seconds
                    WHEN last_seen_at > now() - interval '60 seconds' THEN reserved_seconds
                    ELSE GREATEST(
                        0,
                        CEIL(EXTRACT(EPOCH FROM (last_seen_at - started_at)))::integer
                    )
                END
            ) FILTER (WHERE session_id = :session_id),
            0
        ) AS session_seconds,
        COALESCE(
            SUM(
                CASE
                    WHEN used_seconds IS NOT NULL THEN used_seconds
                    WHEN last_seen_at > now() - interval '60 seconds' THEN reserved_seconds
                    ELSE GREATEST(
                        0,
                        CEIL(EXTRACT(EPOCH FROM (last_seen_at - started_at)))::integer
                    )
                END
            ),
            0
        ) AS total_seconds
    FROM voice_calls
    WHERE started_at > now() - interval '24 hours'
    """
)

_INSERT_CALL_SQL = text(
    """
    INSERT INTO voice_calls (
        call_id, session_id, started_at, last_seen_at, reserved_seconds, used_seconds
    )
    VALUES (:call_id, :session_id, now(), now(), :reserved_seconds, NULL)
    """
)

_HEARTBEAT_SQL = text(
    """
    UPDATE voice_calls
    SET last_seen_at = now()
    WHERE call_id = :call_id AND used_seconds IS NULL
    """
)

_FINISH_CONNECTED_SQL = text(
    """
    UPDATE voice_calls
    SET used_seconds = LEAST(
        reserved_seconds + :overrun_cap,
        GREATEST(0, CEIL(EXTRACT(EPOCH FROM (now() - started_at)))::bigint)
    )::integer
    WHERE call_id = :call_id AND used_seconds IS NULL
    """
)

_FINISH_UNCONNECTED_SQL = text(
    """
    DELETE FROM voice_calls
    WHERE call_id = :call_id AND used_seconds IS NULL
    """
)


class PostgresVoiceCallStore:
    """PostgreSQL-backed VoiceCallStore using advisory locks and database now()."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def reserve(self, *, call_id: str, session_id: str, limits: VoiceLimits) -> int:
        """Serialize via pg_advisory_xact_lock, check 24 h usage, and insert reservation."""
        async with self._engine.begin() as conn:
            await conn.execute(_ADVISORY_LOCK_SQL, {"lock_key": _RESERVE_ADVISORY_LOCK_KEY})
            result = await conn.execute(_USAGE_SUMMARY_SQL, {"session_id": session_id})
            row = result.one()
            granted = _compute_grant(
                session_calls=int(row.session_calls),
                session_seconds=int(row.session_seconds),
                total_seconds=int(row.total_seconds),
                limits=limits,
            )
            await conn.execute(
                _INSERT_CALL_SQL,
                {
                    "call_id": call_id,
                    "session_id": session_id,
                    "reserved_seconds": granted,
                },
            )
        return granted

    async def heartbeat(self, call_id: str) -> None:
        """Refresh last_seen_at using database now() while the call is open."""
        async with self._engine.begin() as conn:
            await conn.execute(_HEARTBEAT_SQL, {"call_id": call_id})

    async def finish(self, call_id: str, *, connected: bool) -> None:
        """Finalize used_seconds or delete an unconnected reservation (idempotent)."""
        async with self._engine.begin() as conn:
            if connected:
                await conn.execute(
                    _FINISH_CONNECTED_SQL,
                    {
                        "call_id": call_id,
                        "overrun_cap": _FINISH_OVERRUN_CAP_SECONDS,
                    },
                )
            else:
                await conn.execute(_FINISH_UNCONNECTED_SQL, {"call_id": call_id})


@dataclass(slots=True)
class _InMemoryVoiceCallRecord:
    call_id: str
    session_id: str
    started_at: datetime
    last_seen_at: datetime
    reserved_seconds: int
    used_seconds: int | None = None


class InMemoryVoiceCallStore:
    """In-memory VoiceCallStore for unit/component tests (defaults to real SystemClock)."""

    def __init__(self, *, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()
        self._calls: dict[str, _InMemoryVoiceCallRecord] = {}

    def _counted_seconds(self, rec: _InMemoryVoiceCallRecord, now: datetime) -> int:
        if rec.used_seconds is not None:
            return rec.used_seconds
        stale_cutoff = now - timedelta(seconds=_STALE_HEARTBEAT_SECONDS)
        if rec.last_seen_at > stale_cutoff:
            return rec.reserved_seconds
        elapsed = (rec.last_seen_at - rec.started_at).total_seconds()
        return max(0, math.ceil(elapsed))

    async def reserve(self, *, call_id: str, session_id: str, limits: VoiceLimits) -> int:
        """Check 24 h usage and reserve call_id atomically within the event loop."""
        now = self._clock.now()
        window_cutoff = now - timedelta(hours=_ROLLING_WINDOW_HOURS)
        session_calls = 0
        session_seconds = 0
        total_seconds = 0

        for rec in self._calls.values():
            if rec.started_at <= window_cutoff:
                continue
            counted = self._counted_seconds(rec, now)
            total_seconds += counted
            if rec.session_id == session_id:
                session_calls += 1
                session_seconds += counted

        granted = _compute_grant(
            session_calls=session_calls,
            session_seconds=session_seconds,
            total_seconds=total_seconds,
            limits=limits,
        )
        if call_id in self._calls:
            raise IntegrityError(None, None, ValueError("duplicate call_id"))
        self._calls[call_id] = _InMemoryVoiceCallRecord(
            call_id=call_id,
            session_id=session_id,
            started_at=now,
            last_seen_at=now,
            reserved_seconds=granted,
        )
        return granted

    async def heartbeat(self, call_id: str) -> None:
        """Refresh last_seen_at while the call is open."""
        rec = self._calls.get(call_id)
        if rec is not None and rec.used_seconds is None:
            rec.last_seen_at = self._clock.now()

    async def finish(self, call_id: str, *, connected: bool) -> None:
        """Finalize used_seconds or delete an unconnected reservation (idempotent)."""
        rec = self._calls.get(call_id)
        if rec is None or rec.used_seconds is not None:
            return
        if not connected:
            del self._calls[call_id]
            return
        elapsed = max(0, math.ceil((self._clock.now() - rec.started_at).total_seconds()))
        rec.used_seconds = min(rec.reserved_seconds + _FINISH_OVERRUN_CAP_SECONDS, elapsed)
