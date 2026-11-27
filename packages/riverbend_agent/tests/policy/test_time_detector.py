"""Layer 5 unit tests for the non-blocking post-turn unoffered-time detector."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from riverbend_agent.policy.time_detector import detect_unoffered_times

DENVER = ZoneInfo("America/Denver")


def test_detector_allows_offered_slots_and_flags_invented_times() -> None:
    """Offered slot times pass cleanly; invented times not offered are flagged."""
    offered_starts = [
        datetime(2026, 12, 3, 10, 0, tzinfo=DENVER),
        datetime(2026, 12, 3, 14, 30, tzinfo=DENVER),
    ]

    clean = detect_unoffered_times(
        "I have openings on Thu Dec 3 at 10:00 AM MST and 2:30 PM MST.",
        offered_slot_starts=offered_starts,
        time_zone=DENVER,
    )
    assert clean.has_unoffered_times is False
    assert clean.unoffered_times == ()

    invented = detect_unoffered_times(
        "I can book you at 10:00 AM MST or 11:15 AM MST.",
        offered_slot_starts=offered_starts,
        time_zone=DENVER,
    )
    assert invented.has_unoffered_times is True
    assert invented.unoffered_times == ((11, 15),)


def test_detector_ignores_office_hours_verified_appointment_times_and_relative_durations() -> None:
    """Office hours, verified appointment times, and relative durations are ignored."""
    verified_times = [datetime(2026, 12, 4, 15, 45, tzinfo=DENVER)]

    text = (
        "Our office hours are Mon-Wed and Fri 8:00 AM to 5:00 PM MST, "
        "Thursday 8:00 AM - 7:00 PM MST, and Saturday 9:00 AM to 1:00 PM MST. "
        "Your current Follow-up Visit is at 3:45 PM MST. "
        "Please arrive 15 minutes early (30 minutes early for new patients), "
        "and cancel at least 24 hours in advance. Street parking is limited to 2 hours."
    )
    result = detect_unoffered_times(
        text,
        offered_slot_starts=[],
        verified_appointment_times=verified_times,
        time_zone=DENVER,
    )
    assert result.has_unoffered_times is False
    assert result.unoffered_times == ()


def test_detector_still_catches_invented_slot_even_if_it_matches_an_office_hour_number() -> None:
    """Stating an unoffered opening at 9:00 AM outside an office-hours range is still caught."""
    result = detect_unoffered_times(
        "I have an available slot tomorrow at 9:00 AM MST.",
        offered_slot_starts=[datetime(2026, 12, 3, 10, 0, tzinfo=DENVER)],
        time_zone=DENVER,
    )
    assert result.has_unoffered_times is True
    assert result.unoffered_times == ((9, 0),)


def test_detector_handles_24_hour_clock_and_slot_end_times() -> None:
    """24-hour times like 14:30 normalize; offered slot end times do not false-positive."""
    offered_starts = [datetime(2026, 12, 3, 14, 30, tzinfo=DENVER)]
    offered_ends = [datetime(2026, 12, 3, 15, 0, tzinfo=DENVER)]

    ok = detect_unoffered_times(
        "The slot runs from 14:30 to 15:00 MST.",
        offered_slot_starts=offered_starts,
        offered_slot_ends=offered_ends,
        time_zone=DENVER,
    )
    assert ok.has_unoffered_times is False

    bad = detect_unoffered_times(
        "You could also come at 16:15 MST.",
        offered_slot_starts=offered_starts,
        offered_slot_ends=offered_ends,
        time_zone=DENVER,
    )
    assert bad.has_unoffered_times is True
    assert bad.unoffered_times == ((16, 15),)


def test_detector_ignores_formatted_office_hours_summary_and_empty_text() -> None:
    """Formatted office-hours summary (24h ranges) and blank text produce zero false positives."""
    summary = (
        "Mon 08:00-17:00; Tue 08:00-17:00; Wed 08:00-17:00; "
        "Thu 08:00-19:00; Fri 08:00-17:00; Sat 09:00-13:00; Sun Closed"
    )
    res = detect_unoffered_times(summary, offered_slot_starts=[], time_zone=DENVER)
    assert res.has_unoffered_times is False
    assert (
        detect_unoffered_times("   ", offered_slot_starts=[], time_zone=DENVER).stated_times == ()
    )
