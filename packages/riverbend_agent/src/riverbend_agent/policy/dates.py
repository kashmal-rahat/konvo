"""Pure date-parsing helpers shared by policy and tool modules (zero ADK imports)."""

from __future__ import annotations

from datetime import date


def parse_iso_date(raw: str) -> date | None:
    """Parse a strict YYYY-MM-DD ISO date string safely, returning None on invalid input."""
    cleaned = raw.strip()
    if len(cleaned) != 10:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None
