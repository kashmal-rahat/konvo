"""Unit and Hypothesis property tests for the pure availability algorithm and DST handling."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from riverbend_contracts import AppointmentStatus, AppointmentTypeId, ErrorCode
from scheduling_api.adapters.catalog.seed_catalog import SeedFileClinicCatalog
from scheduling_api.domain.availability import available_slots
from scheduling_api.domain.errors import InvalidDateRangeError, ValidationDomainError
from scheduling_api.domain.models import (
    DEFAULT_RESOURCE_ID,
    SLOT_GRID_MINUTES,
    AppointmentTypeSpec,
    AvailableSlot,
    BookedInterval,
    ClinicSchedule,
    DayHoursSpec,
    OfficeHoursSpec,
)
from scheduling_api.domain.rules import check_conflicts, validate_slot_timing
from scheduling_api.domain.tokens import SlotTokenSigner

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")
SLOT_SIGNER = SlotTokenSigner(b"test-availability-slot-secret-32b")
SEED_SCHEDULE = SeedFileClinicCatalog.from_file(SEED_PATH).get_schedule()


@pytest.mark.unit
def test_thursday_saturday_sunday_and_closed_dates() -> None:
    """Thursday closes at 19:00, Saturday is 09:00-13:00, Sunday and holiday dates have 0 slots."""
    now = datetime(2026, 12, 1, 7, 0, tzinfo=DENVER)

    # Thu Dec 3 (08:00-19:00), Fri Dec 4 (08:00-17:00), Sat Dec 5 (09:00-13:00), Sun Dec 6 (closed)
    page = available_slots(
        type_id=AppointmentTypeId.NEW_PATIENT,  # 60 min
        date_from=date(2026, 12, 3),
        date_to=date(2026, 12, 6),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
        limit=20,
    )
    by_day = {d.local_date: d for d in page.days}
    assert by_day[date(2026, 12, 3)].first_start == datetime(2026, 12, 3, 8, 0, tzinfo=DENVER)
    assert by_day[date(2026, 12, 3)].last_start == datetime(2026, 12, 3, 18, 0, tzinfo=DENVER)
    assert by_day[date(2026, 12, 3)].open_slots == 41  # 08:00..18:00 inclusive every 15m

    assert by_day[date(2026, 12, 4)].last_start == datetime(2026, 12, 4, 16, 0, tzinfo=DENVER)

    assert by_day[date(2026, 12, 5)].first_start == datetime(2026, 12, 5, 9, 0, tzinfo=DENVER)
    assert by_day[date(2026, 12, 5)].last_start == datetime(2026, 12, 5, 12, 0, tzinfo=DENVER)
    assert by_day[date(2026, 12, 5)].open_slots == 13  # 09:00..12:00 inclusive every 15m

    assert by_day[date(2026, 12, 6)].open_slots == 0
    assert by_day[date(2026, 12, 6)].first_start is None
    assert by_day[date(2026, 12, 6)].last_start is None

    # Holiday closures: 2026-12-25 and 2027-01-01
    holiday_page = available_slots(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=date(2026, 12, 24),
        date_to=date(2027, 1, 2),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
    )
    hol_by_day = {d.local_date: d for d in holiday_page.days}
    assert hol_by_day[date(2026, 12, 25)].open_slots == 0
    assert hol_by_day[date(2027, 1, 1)].open_slots == 0
    assert hol_by_day[date(2026, 12, 24)].open_slots > 0
    assert hol_by_day[date(2027, 1, 2)].open_slots > 0


@pytest.mark.unit
def test_dst_spring_forward_2027_03_14_and_fall_back_2027_11_07() -> None:
    """DST transitions emit exact America/Denver offsets (-07:00 MST vs -06:00 MDT)."""
    # 1. Seed schedule across spring-forward weekend (Sat Mar 13 MST -> Mon Mar 15 MDT)
    spring_now = datetime(2027, 3, 12, 9, 0, tzinfo=DENVER)
    spring_page = available_slots(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2027, 3, 13),
        date_to=date(2027, 3, 15),
        now=spring_now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
        limit=20,
    )
    spring_days = {d.local_date: d for d in spring_page.days}
    sat_first = spring_days[date(2027, 3, 13)].first_start
    mon_first = spring_days[date(2027, 3, 15)].first_start
    assert sat_first is not None
    assert sat_first.utcoffset() == timedelta(hours=-7)
    assert spring_days[date(2027, 3, 14)].open_slots == 0
    assert mon_first is not None
    assert mon_first.utcoffset() == timedelta(hours=-6)

    # 2. Seed schedule across fall-back weekend (Sat Nov 6 MDT -> Sun Nov 7 -> Mon Nov 8 MST)
    fall_now = datetime(2027, 11, 5, 9, 0, tzinfo=DENVER)
    fall_page = available_slots(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2027, 11, 6),
        date_to=date(2027, 11, 8),
        now=fall_now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
        limit=20,
    )
    fall_days = {d.local_date: d for d in fall_page.days}
    sat_fall = fall_days[date(2027, 11, 6)].first_start
    mon_fall = fall_days[date(2027, 11, 8)].first_start
    assert sat_fall is not None
    assert sat_fall.utcoffset() == timedelta(hours=-6)
    assert fall_days[date(2027, 11, 7)].open_slots == 0
    assert mon_fall is not None
    assert mon_fall.utcoffset() == timedelta(hours=-7)

    # 3. Direct transition-hour schedule on Sun 2027-03-14 & Sun 2027-11-07 (01:00-04:00)
    sunday_dst_hours = OfficeHoursSpec(
        by_weekday=(None, None, None, None, None, None, DayHoursSpec(time(1, 0), time(4, 0))),
        closed_dates=frozenset(),
        notes="DST test hours",
    )
    dst_schedule = ClinicSchedule(
        time_zone=DENVER,
        office_hours=sunday_dst_hours,
        appointment_types={
            AppointmentTypeId.LAB_WORK: AppointmentTypeSpec(
                id=AppointmentTypeId.LAB_WORK, name="Lab Work", duration_minutes=15
            )
        },
    )

    # Spring-forward: 01:00..01:45 (-07:00) then 03:00..03:45 (-06:00), never 02:xx
    sf_page = available_slots(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=date(2027, 3, 14),
        date_to=date(2027, 3, 14),
        now=datetime(2027, 3, 13, 12, 0, tzinfo=DENVER),
        schedule=dst_schedule,
        bookings=(),
        slot_signer=SLOT_SIGNER,
        limit=20,
    )
    assert len(sf_page.slots) == 8
    assert all(slot.starts_at.hour != 2 for slot in sf_page.slots)
    assert sf_page.slots[3].starts_at.utcoffset() == timedelta(hours=-7)
    assert sf_page.slots[4].starts_at.utcoffset() == timedelta(hours=-6)

    # Fall-back: 01:00..01:45 (-06:00), 01:00..01:45 (-07:00), 02:00..03:45 (-07:00) => 16 slots
    fb_page = available_slots(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=date(2027, 11, 7),
        date_to=date(2027, 11, 7),
        now=datetime(2027, 11, 6, 12, 0, tzinfo=DENVER),
        schedule=dst_schedule,
        bookings=(),
        slot_signer=SLOT_SIGNER,
        limit=20,
    )
    assert len(fb_page.slots) == 16
    assert len({s.starts_at.astimezone(UTC) for s in fb_page.slots}) == 16
    assert fb_page.slots[0].starts_at.utcoffset() == timedelta(hours=-6)
    assert fb_page.slots[4].starts_at.utcoffset() == timedelta(hours=-7)


@pytest.mark.unit
def test_time_filters_preferred_time_pagination_and_for_appointment_id() -> None:
    """Filters, preferred_time, spread pagination, and for_appointment_id behave accurately."""
    now = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
    appt_id = UUID("01930000-0000-7000-8000-000000000777")
    existing = [
        BookedInterval(
            appointment_id=appt_id,
            resource_id=DEFAULT_RESOURCE_ID,
            starts_at=datetime(2026, 12, 2, 10, 0, tzinfo=DENVER).astimezone(UTC),
            ends_at=datetime(2026, 12, 2, 10, 30, tzinfo=DENVER).astimezone(UTC),
            status=AppointmentStatus.BOOKED,
            patient_name_key="alice smith",
            patient_dob=date(1990, 5, 14),
        )
    ]

    # Without for_appointment_id, 10:00 is blocked
    plain = available_slots(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=existing,
        slot_signer=SLOT_SIGNER,
        time_from=time(9, 30),
        time_to=time(10, 30),
        limit=10,
    )
    plain_times = [s.starts_at.time() for s in plain.slots]
    assert time(10, 0) not in plain_times
    assert time(9, 30) in plain_times
    assert time(10, 30) in plain_times

    # With for_appointment_id, 10:00 reappears and slot_id encodes for_appointment_id
    scoped = available_slots(
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=existing,
        slot_signer=SLOT_SIGNER,
        time_from=time(9, 45),
        time_to=time(10, 15),
        for_appointment_id=appt_id,
        limit=10,
    )
    assert [s.starts_at.time() for s in scoped.slots] == [time(9, 45), time(10, 0), time(10, 15)]
    for s in scoped.slots:
        payload = SLOT_SIGNER.verify(s.slot_id, now=now)
        assert payload.for_appointment_id == appt_id

    # preferred_time returns closest slots first
    pref = available_slots(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
        preferred_time=time(14, 0),
        limit=3,
    )
    assert pref.slots[0].starts_at.time() == time(14, 0)
    assert {pref.slots[1].starts_at.time(), pref.slots[2].starts_at.time()} == {
        time(13, 45),
        time(14, 15),
    }

    # Default spread spans morning -> afternoon -> later days, and cursor drains all slots cleanly
    page1 = available_slots(
        type_id=AppointmentTypeId.NEW_PATIENT,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 3),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
        limit=6,
    )
    assert len(page1.slots) == 6
    assert page1.slots[0].starts_at == datetime(2026, 12, 2, 8, 0, tzinfo=DENVER)
    assert page1.slots[-1].starts_at == datetime(2026, 12, 3, 18, 0, tzinfo=DENVER)
    assert page1.next_cursor is not None

    # Limit == 1 spread edge case
    single = available_slots(
        type_id=AppointmentTypeId.NEW_PATIENT,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
        limit=1,
    )
    assert len(single.slots) == 1
    assert single.next_cursor is not None

    # Display label includes timezone abbreviation and readable time (no leading zero on 12h hour)
    assert "MST" in page1.slots[0].display_label
    assert "8:00 AM" in page1.slots[0].display_label


@pytest.mark.unit
def test_availability_validation_errors() -> None:
    """Invalid ranges, horizon, windows, limits, cursors, naive now, and unknown types fail."""
    now = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)

    # date_from > date_to
    with pytest.raises(InvalidDateRangeError) as exc_order:
        available_slots(
            type_id=AppointmentTypeId.FOLLOW_UP,
            date_from=date(2026, 12, 5),
            date_to=date(2026, 12, 4),
            now=now,
            schedule=SEED_SCHEDULE,
            bookings=(),
            slot_signer=SLOT_SIGNER,
        )
    assert exc_order.value.code is ErrorCode.INVALID_DATE_RANGE

    # date_from before today -> invalid_date_range
    with pytest.raises(InvalidDateRangeError) as exc_past_range:
        available_slots(
            type_id=AppointmentTypeId.FOLLOW_UP,
            date_from=date(2026, 11, 30),
            date_to=date(2026, 12, 1),
            now=now,
            schedule=SEED_SCHEDULE,
            bookings=(),
            slot_signer=SLOT_SIGNER,
        )
    assert exc_past_range.value.code is ErrorCode.INVALID_DATE_RANGE

    # > 31 days (32 days inclusive: Dec 1..Jan 1)
    with pytest.raises(InvalidDateRangeError):
        available_slots(
            type_id=AppointmentTypeId.FOLLOW_UP,
            date_from=date(2026, 12, 1),
            date_to=date(2027, 1, 1),
            now=now,
            schedule=SEED_SCHEDULE,
            bookings=(),
            slot_signer=SLOT_SIGNER,
        )

    # 60-day booking window: ending on day 60 (Sat 2027-01-30) is allowed ...
    within_window = available_slots(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=date(2027, 1, 29),
        date_to=date(2027, 1, 30),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
    )
    assert within_window.slots

    # ... ending on day 61 (Sun 2027-01-31) is not.
    with pytest.raises(InvalidDateRangeError):
        available_slots(
            type_id=AppointmentTypeId.FOLLOW_UP,
            date_from=date(2027, 1, 30),
            date_to=date(2027, 1, 31),
            now=now,
            schedule=SEED_SCHEDULE,
            bookings=(),
            slot_signer=SLOT_SIGNER,
        )

    # time_from > time_to
    with pytest.raises(ValidationDomainError):
        available_slots(
            type_id=AppointmentTypeId.FOLLOW_UP,
            date_from=date(2026, 12, 2),
            date_to=date(2026, 12, 2),
            now=now,
            schedule=SEED_SCHEDULE,
            bookings=(),
            slot_signer=SLOT_SIGNER,
            time_from=time(15, 0),
            time_to=time(10, 0),
        )

    # limit bounds
    for bad_limit in (0, 21):
        with pytest.raises(ValidationDomainError):
            available_slots(
                type_id=AppointmentTypeId.FOLLOW_UP,
                date_from=date(2026, 12, 2),
                date_to=date(2026, 12, 2),
                now=now,
                schedule=SEED_SCHEDULE,
                bookings=(),
                slot_signer=SLOT_SIGNER,
                limit=bad_limit,
            )

    # Invalid cursor (malformed, non-ASCII, unsigned, or slot_id reused as cursor)
    valid_page = available_slots(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
        limit=6,
    )
    assert valid_page.next_cursor is not None
    assert len(valid_page.slots) == 6

    # Reusing a page-1 cursor with a different limit or query parameter is rejected
    with pytest.raises(ValidationDomainError):
        available_slots(
            type_id=AppointmentTypeId.FOLLOW_UP,
            date_from=date(2026, 12, 2),
            date_to=date(2026, 12, 2),
            now=now,
            schedule=SEED_SCHEDULE,
            bookings=(),
            slot_signer=SLOT_SIGNER,
            limit=10,
            cursor=valid_page.next_cursor,
        )
    with pytest.raises(ValidationDomainError):
        available_slots(
            type_id=AppointmentTypeId.LAB_WORK,
            date_from=date(2026, 12, 2),
            date_to=date(2026, 12, 2),
            now=now,
            schedule=SEED_SCHEDULE,
            bookings=(),
            slot_signer=SLOT_SIGNER,
            limit=6,
            cursor=valid_page.next_cursor,
        )

    # Forged cursor with v=True or negative offset is rejected
    import base64
    import hashlib
    import hmac
    import json

    def _forge_cursor(payload: dict[str, object]) -> str:
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        p_b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        tag = hmac.new(
            b"test-availability-slot-secret-32b",
            b"cursor:v1:" + p_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        t_b64 = base64.urlsafe_b64encode(tag).rstrip(b"=").decode("ascii")
        return f"{p_b64}.{t_b64}"

    bad_cursors = (
        "not-base64!!!",
        "bm90LWludA",
        "é.abc",
        valid_page.slots[0].slot_id,
        _forge_cursor({"v": True, "o": 6}),
        _forge_cursor({"v": 1, "o": -1}),
        _forge_cursor({"v": 1, "o": True}),
    )
    for bad_cursor in bad_cursors:
        with pytest.raises(ValidationDomainError):
            available_slots(
                type_id=AppointmentTypeId.FOLLOW_UP,
                date_from=date(2026, 12, 2),
                date_to=date(2026, 12, 2),
                now=now,
                schedule=SEED_SCHEDULE,
                bookings=(),
                slot_signer=SLOT_SIGNER,
                limit=6,
                cursor=bad_cursor,
            )

    # Naive now
    with pytest.raises(ValidationDomainError):
        available_slots(
            type_id=AppointmentTypeId.FOLLOW_UP,
            date_from=date(2026, 12, 2),
            date_to=date(2026, 12, 2),
            now=datetime(2026, 12, 1, 9, 0),  # noqa: DTZ001
            schedule=SEED_SCHEDULE,
            bookings=(),
            slot_signer=SLOT_SIGNER,
        )

    # Unknown appointment type in a reduced schedule
    reduced = ClinicSchedule(
        time_zone=DENVER,
        office_hours=SEED_SCHEDULE.office_hours,
        appointment_types={
            AppointmentTypeId.LAB_WORK: SEED_SCHEDULE.appointment_types[AppointmentTypeId.LAB_WORK]
        },
    )
    with pytest.raises(ValidationDomainError):
        available_slots(
            type_id=AppointmentTypeId.NEW_PATIENT,
            date_from=date(2026, 12, 2),
            date_to=date(2026, 12, 2),
            now=now,
            schedule=reduced,
            bookings=(),
            slot_signer=SLOT_SIGNER,
        )

    # Cursor past end of results returns empty page with next_cursor=None
    page_empty = available_slots(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=date(2026, 12, 6),  # Sunday
        date_to=date(2026, 12, 6),
        now=now,
        schedule=SEED_SCHEDULE,
        bookings=(),
        slot_signer=SLOT_SIGNER,
    )
    assert page_empty.slots == ()
    assert page_empty.next_cursor is None


@pytest.mark.unit
@settings(max_examples=50, deadline=None, derandomize=True)
@given(
    base_date=st.sampled_from([date(2026, 12, 1), date(2027, 3, 10), date(2027, 11, 3)]),
    type_id=st.sampled_from(list(AppointmentTypeId)),
    # start + span (max 6) stays within the 60-day booking window
    start_offset_days=st.integers(min_value=0, max_value=54),
    span_days=st.integers(min_value=0, max_value=6),
    now_hour=st.integers(min_value=6, max_value=18),
    now_minute=st.sampled_from([0, 10, 15, 30, 45]),
    booked_indices=st.lists(st.integers(min_value=0, max_value=40), max_size=8, unique=True),
    limit=st.integers(min_value=1, max_value=20),
)
@example(
    base_date=date(2026, 12, 1),
    type_id=AppointmentTypeId.FOLLOW_UP,
    start_offset_days=23,  # covers 2026-12-25
    span_days=3,
    now_hour=9,
    now_minute=0,
    booked_indices=[0, 4, 8],
    limit=6,
)
@example(
    base_date=date(2026, 12, 1),
    type_id=AppointmentTypeId.NEW_PATIENT,
    start_offset_days=30,  # covers 2027-01-01
    span_days=3,
    now_hour=9,
    now_minute=0,
    booked_indices=[2, 6],
    limit=6,
)
@example(
    base_date=date(2027, 3, 10),
    type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
    start_offset_days=3,  # covers 2027-03-14 spring-forward
    span_days=3,
    now_hour=9,
    now_minute=0,
    booked_indices=[1, 5],
    limit=6,
)
@example(
    base_date=date(2027, 11, 3),
    type_id=AppointmentTypeId.LAB_WORK,
    start_offset_days=3,  # covers 2027-11-07 fall-back
    span_days=3,
    now_hour=9,
    now_minute=0,
    booked_indices=[0, 3],
    limit=6,
)
def test_property_all_returned_slots_satisfy_every_invariant(
    base_date: date,
    type_id: AppointmentTypeId,
    start_offset_days: int,
    span_days: int,
    now_hour: int,
    now_minute: int,
    booked_indices: list[int],
    limit: int,
) -> None:
    """Every slot across holidays, DST, and the 60-day window passes timing and conflict checks."""
    now = datetime.combine(base_date, time(now_hour, now_minute), tzinfo=DENVER)
    date_from = base_date + timedelta(days=start_offset_days)
    date_to = date_from + timedelta(days=span_days)
    spec = SEED_SCHEDULE.appointment_types[type_id]

    bookings: list[BookedInterval] = []
    for idx, tick in enumerate(booked_indices):
        b_start = datetime.combine(date_from, time(8, 0), tzinfo=DENVER) + timedelta(
            minutes=tick * SLOT_GRID_MINUTES
        )
        bookings.append(
            BookedInterval(
                appointment_id=UUID(int=idx + 1),
                resource_id=DEFAULT_RESOURCE_ID,
                starts_at=b_start.astimezone(UTC),
                ends_at=(b_start + timedelta(minutes=30)).astimezone(UTC),
                status=AppointmentStatus.BOOKED,
                patient_name_key=f"patient {idx}",
                patient_dob=date(1990, 1, 1),
            )
        )

    # Drain every page via next_cursor
    collected: list[AvailableSlot] = []
    cursor: str | None = None
    first_days = None
    while True:
        page = available_slots(
            type_id=type_id,
            date_from=date_from,
            date_to=date_to,
            now=now,
            schedule=SEED_SCHEDULE,
            bookings=bookings,
            slot_signer=SLOT_SIGNER,
            limit=limit,
            cursor=cursor,
        )
        if first_days is None:
            first_days = page.days
        collected.extend(page.slots)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor

    assert first_days is not None
    # Pagination completeness: no duplicates, exact sum matches per-day summary
    starts = [s.starts_at for s in collected]
    assert len(starts) == len(set(starts))
    assert sum(d.open_slots for d in first_days) == len(collected)

    min_start = now.astimezone(UTC) + timedelta(minutes=SEED_SCHEDULE.min_lead_minutes)
    for slot in collected:
        local_date = slot.starts_at.date()
        assert local_date not in SEED_SCHEDULE.office_hours.closed_dates
        day_hours = SEED_SCHEDULE.office_hours.hours_for_date(local_date)
        assert day_hours is not None
        assert slot.starts_at.astimezone(UTC) >= min_start
        assert slot.ends_at - slot.starts_at == timedelta(minutes=spec.duration_minutes)

        # Every offered slot must pass validate_slot_timing and check_conflicts directly
        validated_end = validate_slot_timing(
            starts_at=slot.starts_at,
            type_spec=spec,
            now=now,
            schedule=SEED_SCHEDULE,
        )
        assert validated_end == slot.ends_at
        check_conflicts(
            resource_id=DEFAULT_RESOURCE_ID,
            starts_at=slot.starts_at,
            ends_at=slot.ends_at,
            patient_name_key="prospective patient",
            patient_dob=date(1995, 6, 15),
            existing=bookings,
        )

        payload = SLOT_SIGNER.verify(slot.slot_id, now=now)
        assert payload.type_id is type_id
        assert payload.starts_at == slot.starts_at.astimezone(UTC)


@pytest.mark.unit
@settings(max_examples=30, deadline=None, derandomize=True)
@given(
    booked_ticks=st.lists(st.integers(min_value=0, max_value=35), max_size=12, unique=True),
)
def test_property_union_of_slots_and_bookings_never_double_counts(booked_ticks: list[int]) -> None:
    """On an open day for 15-min Lab Work, open_slots union booked_ticks partitions the grid."""
    target_day = date(2026, 12, 2)  # Wednesday 08:00-17:00 => 36 ticks of 15 min
    now = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
    open_dt = datetime.combine(target_day, time(8, 0), tzinfo=DENVER)

    bookings = [
        BookedInterval(
            appointment_id=UUID(int=tick + 100),
            resource_id=DEFAULT_RESOURCE_ID,
            starts_at=(open_dt + timedelta(minutes=tick * 15)).astimezone(UTC),
            ends_at=(open_dt + timedelta(minutes=(tick + 1) * 15)).astimezone(UTC),
            status=AppointmentStatus.BOOKED,
            patient_name_key=f"p {tick}",
            patient_dob=date(1990, 1, 1),
        )
        for tick in booked_ticks
    ]

    all_slots: list[AvailableSlot] = []
    cursor: str | None = None
    while True:
        page = available_slots(
            type_id=AppointmentTypeId.LAB_WORK,
            date_from=target_day,
            date_to=target_day,
            now=now,
            schedule=SEED_SCHEDULE,
            bookings=bookings,
            slot_signer=SLOT_SIGNER,
            limit=20,
            cursor=cursor,
        )
        all_slots.extend(page.slots)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor

    open_ticks = {
        int((s.starts_at.astimezone(UTC) - open_dt.astimezone(UTC)).total_seconds() // 900)
        for s in all_slots
    }
    booked_set = set(booked_ticks)

    assert open_ticks.isdisjoint(booked_set)
    assert open_ticks | booked_set == set(range(36))
