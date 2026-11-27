"""Non-blocking post-turn unoffered-time detector (zero ADK imports).

Compares clock times stated in the model's final response against offered slots,
ignoring office-hours ranges, the patient's own verified appointment times, and
relative durations (e.g. '15 minutes early', '24 hours').
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

_DEFAULT_TIME_ZONE = ZoneInfo("America/Denver")

# Strip explicit office-hours range spans before checking stated times so quoting
# clinic hours (e.g. "8:00 AM to 5:00 PM", "08:00-19:00", "9:00 AM - 1:00 PM")
# never triggers false positives, while inventing an opening at "9:00 AM" still does.
_OFFICE_HOURS_RANGE_RE = re.compile(
    r"(?:"
    r"\b(?:0?8(?::00)?\s*(?:a\.?m\.?)?)\s*(?:to|-|\u2013|\u2014)\s*(?:(?:0?5|0?7)(?::00)?\s*(?:p\.?m\.?)|1[79]:00)\b"
    r"|\b(?:0?9(?::00)?\s*(?:a\.?m\.?)?)\s*(?:to|-|\u2013|\u2014)\s*(?:0?1(?::00)?\s*(?:p\.?m\.?)|13:00)\b"
    r")",
    re.IGNORECASE,
)

# 12-hour clock times: "10:00 AM", "2:30 p.m.", "3 PM"
_CLOCK_12H_RE = re.compile(
    r"\b(?P<hour>1[0-2]|0?[1-9])(?::(?P<minute>[0-5]\d))?\s*(?P<meridiem>a\.?m\.?|p\.?m\.?)\b",
    re.IGNORECASE,
)

# 24-hour clock times with colon: "08:00", "14:30", "19:00" (excludes HH:MM:SS timestamps / dates)
_CLOCK_24H_RE = re.compile(
    r"(?<!\d)(?<!-)(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)(?!:\d)(?!\s*(?:a\.?m\.?|p\.?m\.?))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class TimeDetectionResult:
    """Result of scanning a final assistant response for unoffered clock times."""

    stated_times: tuple[tuple[int, int], ...]
    unoffered_times: tuple[tuple[int, int], ...]

    @property
    def has_unoffered_times(self) -> bool:
        """Return True when one or more stated times were not in allowed sources."""
        return len(self.unoffered_times) > 0


def _to_local_hm(moment: datetime, tz: ZoneInfo) -> tuple[int, int]:
    local_dt = moment.astimezone(tz)
    return (local_dt.hour, local_dt.minute)


def _extract_clock_times(text: str) -> list[tuple[int, int]]:
    """Extract normalized (hour_24, minute) tuples from text, ignoring office-hours ranges."""
    masked = _OFFICE_HOURS_RANGE_RE.sub(" ", text)
    found: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()

    for match in _CLOCK_12H_RE.finditer(masked):
        hour = int(match.group("hour"))
        minute = int(match.group("minute") or "0")
        meridiem = match.group("meridiem").lower().replace(".", "")
        if meridiem == "am":
            hour_24 = 0 if hour == 12 else hour
        else:
            hour_24 = 12 if hour == 12 else hour + 12
        hm = (hour_24, minute)
        if hm not in seen:
            seen.add(hm)
            found.append(hm)

    for match in _CLOCK_24H_RE.finditer(masked):
        hour_24 = int(match.group("hour"))
        minute = int(match.group("minute"))
        hm = (hour_24, minute)
        if hm not in seen:
            seen.add(hm)
            found.append(hm)

    return found


def detect_unoffered_times(
    text: str,
    *,
    offered_slot_starts: Iterable[datetime],
    offered_slot_ends: Iterable[datetime] = (),
    verified_appointment_times: Iterable[datetime] = (),
    extra_allowed_times: Iterable[datetime] = (),
    time_zone: ZoneInfo = _DEFAULT_TIME_ZONE,
) -> TimeDetectionResult:
    """Compare clock times stated in ``text`` against offered and verified appointment times.

    Non-blocking telemetry helper: callers emit a metric for review and never alter the reply.
    """
    if not text or not text.strip():
        return TimeDetectionResult(stated_times=(), unoffered_times=())

    allowed: set[tuple[int, int]] = set()
    for group in (
        offered_slot_starts,
        offered_slot_ends,
        verified_appointment_times,
        extra_allowed_times,
    ):
        for dt in group:
            allowed.add(_to_local_hm(dt, time_zone))

    stated = _extract_clock_times(text)
    unoffered = tuple(hm for hm in stated if hm not in allowed)
    return TimeDetectionResult(stated_times=tuple(stated), unoffered_times=unoffered)
