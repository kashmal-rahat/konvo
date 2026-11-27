"""Injectable clock protocol and adapters for riverbend_agent."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    """Timezone-aware clock abstraction so time is always deterministic in tests and evals."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC datetime."""
        ...


class SystemClock:
    """Production clock returning current UTC timestamps."""

    def now(self) -> datetime:
        """Return current timezone-aware UTC datetime."""
        return datetime.now(UTC)


class FixedClock:
    """Deterministic mutable clock for unit tests, evals, and transcripts."""

    def __init__(self, initial: datetime) -> None:
        if initial.tzinfo is None:
            msg = "FixedClock requires a timezone-aware datetime."
            raise ValueError(msg)
        self._current = initial

    def now(self) -> datetime:
        """Return the frozen timestamp."""
        return self._current

    def set(self, moment: datetime) -> None:
        """Set the clock to a specific timezone-aware timestamp."""
        if moment.tzinfo is None:
            msg = "FixedClock requires a timezone-aware datetime."
            raise ValueError(msg)
        self._current = moment

    def advance(self, delta: timedelta) -> None:
        """Advance the frozen clock by delta."""
        self._current = self._current + delta
