"""Clock adapters (production SystemClock and deterministic FixedClock)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from scheduling_api.domain.errors import ValidationDomainError


class SystemClock:
    """Production clock returning current UTC timestamps."""

    def now(self) -> datetime:
        """Return current timezone-aware UTC datetime."""
        return datetime.now(UTC)


class FixedClock:
    """Deterministic mutable clock for unit tests, evals, and transcripts."""

    def __init__(self, initial: datetime) -> None:
        if initial.tzinfo is None:
            raise ValidationDomainError("FixedClock requires a timezone-aware datetime.")
        self._current = initial

    def now(self) -> datetime:
        """Return the frozen timestamp."""
        return self._current

    def set(self, moment: datetime) -> None:
        """Set the clock to a specific timezone-aware timestamp."""
        if moment.tzinfo is None:
            raise ValidationDomainError("FixedClock requires a timezone-aware datetime.")
        self._current = moment

    def advance(self, delta: timedelta) -> None:
        """Advance the frozen clock by delta."""
        self._current = self._current + delta
