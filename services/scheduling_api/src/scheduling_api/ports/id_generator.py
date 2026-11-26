"""Unique identifier generator port."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID


class IdGenerator(Protocol):
    """Generates time-ordered UUIDv7 identifiers from an injected timestamp."""

    def generate(self, now: datetime) -> UUID:
        """Return a fresh UUIDv7 anchored to now."""
        ...
