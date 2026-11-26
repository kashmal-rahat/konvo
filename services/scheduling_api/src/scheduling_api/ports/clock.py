"""Clock port for deterministic time injection."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol


class Clock(Protocol):
    """Provides the current timezone-aware timestamp."""

    def now(self) -> datetime:
        """Return the current timezone-aware datetime (UTC or clinic zone)."""
        ...
