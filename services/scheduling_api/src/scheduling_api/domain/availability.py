"""Pure availability algorithm with America/Denver DST handling and time-spread pagination."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from riverbend_contracts import AppointmentStatus, AppointmentTypeId
from scheduling_api.domain.errors import InvalidDateRangeError, ValidationDomainError
from scheduling_api.domain.models import (
    DEFAULT_AVAILABILITY_LIMIT,
    DEFAULT_RESOURCE_ID,
    MAX_AVAILABILITY_LIMIT,
    MAX_AVAILABILITY_RANGE_DAYS,
    SLOT_GRID_MINUTES,
    AvailabilityPage,
    AvailableSlot,
    BookedInterval,
    ClinicSchedule,
    DayAvailability,
)
from scheduling_api.domain.tokens import SlotTokenSigner


def _format_display_label(local_dt: datetime) -> str:
    """Format a clinic-local datetime like 'Tue Dec 1, 2026, 9:00 AM MST' cross-platform."""
    weekday = local_dt.strftime("%a")
    month = local_dt.strftime("%b")
    hour_12 = local_dt.hour % 12 or 12
    meridiem = "AM" if local_dt.hour < 12 else "PM"
    tz_abbr = local_dt.tzname() or ""
    return (
        f"{weekday} {month} {local_dt.day}, {local_dt.year}, "
        f"{hour_12}:{local_dt.minute:02d} {meridiem} {tz_abbr}"
    ).strip()


def _spread_order(slots: list[datetime], limit: int) -> list[datetime]:
    """Order slots so the first page starts earliest and spreads evenly across the range.

    Remaining slots follow in chronological order so cursor pagination returns every
    open slot exactly once without duplicates.
    """
    n = len(slots)
    if n <= limit:
        return slots

    picked_indices = [0] if limit == 1 else [k * (n - 1) // (limit - 1) for k in range(limit)]

    picked_set = set(picked_indices)
    ordered = [slots[i] for i in picked_indices]
    ordered.extend(slot for i, slot in enumerate(slots) if i not in picked_set)
    return ordered


def _preferred_order(slots: list[datetime], preferred_time: time) -> list[datetime]:
    """Order slots by proximity to preferred_time in local minutes, ties chronological."""
    pref_minutes = preferred_time.hour * 60 + preferred_time.minute
    return sorted(
        slots,
        key=lambda dt: (abs((dt.hour * 60 + dt.minute) - pref_minutes), dt.astimezone(UTC)),
    )


def validate_availability_date_range(
    *,
    date_from: date,
    date_to: date,
    now: datetime,
    schedule: ClinicSchedule,
) -> None:
    """Validate availability date bounds before any date arithmetic or repository query."""
    if now.tzinfo is None:
        raise ValidationDomainError("Current timestamp must be timezone-aware.")
    if date_from > date_to:
        raise InvalidDateRangeError("'from' date must be on or before 'to' date.")

    tz = schedule.time_zone
    today_local = now.astimezone(tz).date()
    if date_from < today_local:
        raise InvalidDateRangeError("Availability cannot be queried for dates in the past.")
    if (date_to - date_from).days + 1 > MAX_AVAILABILITY_RANGE_DAYS:
        raise InvalidDateRangeError(
            f"Availability query cannot exceed {MAX_AVAILABILITY_RANGE_DAYS} days."
        )
    max_date = today_local + timedelta(days=schedule.max_horizon_days)
    if date_to > max_date:
        raise InvalidDateRangeError(
            f"Availability cannot be queried more than {schedule.max_horizon_days} days ahead."
        )


def _active_booking_windows(
    bookings: Sequence[BookedInterval],
    *,
    resource_id: UUID,
    for_appointment_id: UUID | None,
) -> list[tuple[datetime, datetime]]:
    """UTC windows that block new slots: non-cancelled bookings on this resource.

    The appointment being rescheduled or replaced (`for_appointment_id`) does not block,
    so its own time can be chosen again.
    """
    return [
        (b.starts_at.astimezone(UTC), b.ends_at.astimezone(UTC))
        for b in bookings
        if b.status is not AppointmentStatus.CANCELLED
        and b.resource_id == resource_id
        and b.appointment_id != for_appointment_id
    ]


def _open_starts_for_day(
    current_date: date,
    *,
    schedule: ClinicSchedule,
    duration: timedelta,
    min_start_utc: datetime,
    active_bookings: Sequence[tuple[datetime, datetime]],
    time_from: time | None,
    time_to: time | None,
) -> list[datetime]:
    """Open local start times on one day, walking the slot grid in UTC across DST changes."""
    day_hours = schedule.office_hours.hours_for_date(current_date)
    if day_hours is None:
        return []

    tz = schedule.time_zone
    grid_step = timedelta(minutes=SLOT_GRID_MINUTES)
    open_utc = (
        datetime.combine(current_date, day_hours.open, tzinfo=tz).replace(fold=0).astimezone(UTC)
    )
    close_utc = (
        datetime.combine(current_date, day_hours.close, tzinfo=tz).replace(fold=1).astimezone(UTC)
    )

    day_open_local: list[datetime] = []
    candidate_utc = open_utc
    while candidate_utc + duration <= close_utc:
        candidate_end_utc = candidate_utc + duration
        if candidate_utc >= min_start_utc and not any(
            candidate_utc < b_end and b_start < candidate_end_utc
            for b_start, b_end in active_bookings
        ):
            local_dt = candidate_utc.astimezone(tz)
            local_t = local_dt.time()
            if (time_from is None or local_t >= time_from) and (
                time_to is None or local_t <= time_to
            ):
                day_open_local.append(local_dt)
        candidate_utc += grid_step
    return day_open_local


def _day_summary(current_date: date, day_open_local: list[datetime]) -> DayAvailability:
    if day_open_local:
        return DayAvailability(
            local_date=current_date,
            open_slots=len(day_open_local),
            first_start=day_open_local[0],
            last_start=day_open_local[-1],
        )
    return DayAvailability(local_date=current_date, open_slots=0, first_start=None, last_start=None)


def available_slots(
    *,
    type_id: AppointmentTypeId,
    date_from: date,
    date_to: date,
    now: datetime,
    schedule: ClinicSchedule,
    bookings: Sequence[BookedInterval],
    slot_signer: SlotTokenSigner,
    time_from: time | None = None,
    time_to: time | None = None,
    preferred_time: time | None = None,
    limit: int = DEFAULT_AVAILABILITY_LIMIT,
    cursor: str | None = None,
    for_appointment_id: UUID | None = None,
    resource_id: UUID = DEFAULT_RESOURCE_ID,
) -> AvailabilityPage:
    """Compute open slots and per-day summaries in hospital local time (America/Denver)."""
    validate_availability_date_range(
        date_from=date_from,
        date_to=date_to,
        now=now,
        schedule=schedule,
    )
    if type_id not in schedule.appointment_types:
        raise ValidationDomainError(f"Unknown appointment type: {type_id.value}")

    tz = schedule.time_zone
    now_utc = now.astimezone(UTC)
    if time_from is not None and time_to is not None and time_from > time_to:
        raise ValidationDomainError("'time_from' must be on or before 'time_to'.")
    if limit < 1 or limit > MAX_AVAILABILITY_LIMIT:
        raise ValidationDomainError(f"'limit' must be between 1 and {MAX_AVAILABILITY_LIMIT}.")

    offset = (
        0
        if cursor is None
        else slot_signer.verify_cursor(
            cursor,
            type_id=type_id,
            date_from=date_from,
            date_to=date_to,
            time_from=time_from,
            time_to=time_to,
            preferred_time=preferred_time,
            limit=limit,
            for_appointment_id=for_appointment_id,
        )
    )
    spec = schedule.appointment_types[type_id]
    duration = timedelta(minutes=spec.duration_minutes)
    min_start_utc = now_utc + timedelta(minutes=schedule.min_lead_minutes)

    active_bookings = _active_booking_windows(
        bookings, resource_id=resource_id, for_appointment_id=for_appointment_id
    )

    day_summaries: list[DayAvailability] = []
    all_open_local: list[datetime] = []

    current_date = date_from
    while current_date <= date_to:
        day_open_local = _open_starts_for_day(
            current_date,
            schedule=schedule,
            duration=duration,
            min_start_utc=min_start_utc,
            active_bookings=active_bookings,
            time_from=time_from,
            time_to=time_to,
        )
        day_summaries.append(_day_summary(current_date, day_open_local))
        all_open_local.extend(day_open_local)
        current_date += timedelta(days=1)

    if preferred_time is not None:
        ordered = _preferred_order(all_open_local, preferred_time)
    else:
        ordered = _spread_order(all_open_local, limit)

    page_local = ordered[offset : offset + limit]
    next_cursor = (
        slot_signer.sign_cursor(
            offset=offset + limit,
            type_id=type_id,
            date_from=date_from,
            date_to=date_to,
            time_from=time_from,
            time_to=time_to,
            preferred_time=preferred_time,
            limit=limit,
            for_appointment_id=for_appointment_id,
        )
        if offset + limit < len(ordered)
        else None
    )

    slots = tuple(
        AvailableSlot(
            slot_id=slot_signer.sign(
                type_id=type_id,
                starts_at=start_local,
                now=now,
                for_appointment_id=for_appointment_id,
            ),
            type_id=type_id,
            starts_at=start_local,
            ends_at=(start_local.astimezone(UTC) + duration).astimezone(tz),
            duration_minutes=spec.duration_minutes,
            display_label=_format_display_label(start_local),
        )
        for start_local in page_local
    )

    return AvailabilityPage(
        type_id=type_id,
        time_zone=tz.key,
        days=tuple(day_summaries),
        slots=slots,
        next_cursor=next_cursor,
    )
