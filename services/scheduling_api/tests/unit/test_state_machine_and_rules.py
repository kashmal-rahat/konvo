"""Unit tests for the appointment state machine, value objects, and scheduling rules."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from riverbend_contracts import AppointmentStatus, AppointmentTypeId, ErrorCode
from scheduling_api.adapters.catalog.seed_catalog import SeedFileClinicCatalog
from scheduling_api.domain.errors import (
    ClinicClosedError,
    InsufficientLeadTimeError,
    InvalidDateRangeError,
    InvalidStateError,
    OutsideOfficeHoursError,
    PatientConflictError,
    PreconditionFailedError,
    SlotInPastError,
    SlotScopeMismatchError,
    SlotUnavailableError,
    TypeChangeNotAllowedError,
    ValidationDomainError,
)
from scheduling_api.domain.models import (
    DEFAULT_RESOURCE_ID,
    Appointment,
    BookedInterval,
    ClinicSchedule,
    SlotPayload,
    TimeRange,
)
from scheduling_api.domain.rules import (
    check_conflicts,
    validate_reschedule_same_type,
    validate_slot_scope,
    validate_slot_timing,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")


@pytest.fixture
def schedule() -> ClinicSchedule:
    """Loaded ClinicSchedule from immutable seed data."""
    return SeedFileClinicCatalog.from_file(SEED_PATH).get_schedule()


def _make_appointment(
    *,
    starts_at: datetime,
    duration_minutes: int = 30,
    status: AppointmentStatus = AppointmentStatus.BOOKED,
    type_id: AppointmentTypeId = AppointmentTypeId.FOLLOW_UP,
    version: int = 1,
) -> Appointment:
    created = datetime(2026, 12, 1, 8, 0, tzinfo=DENVER).astimezone(UTC)
    return Appointment(
        id=UUID("01930000-0000-7000-8000-000000000101"),
        confirmation_code="7KQ4M2XD",
        type_id=type_id,
        resource_id=DEFAULT_RESOURCE_ID,
        patient_name="Alice Smith",
        patient_name_key="alice smith",
        patient_dob=date(1990, 5, 14),
        starts_at=starts_at.astimezone(UTC),
        ends_at=(starts_at + timedelta(minutes=duration_minutes)).astimezone(UTC),
        status=status,
        version=version,
        created_at=created,
        updated_at=created,
    )


@pytest.mark.unit
def test_time_range_validation_and_overlap() -> None:
    """TimeRange enforces tz-awareness, start < end, and half-open [start, end) overlap."""
    t0 = datetime(2026, 12, 2, 9, 0, tzinfo=DENVER)
    t1 = datetime(2026, 12, 2, 9, 30, tzinfo=DENVER)
    t2 = datetime(2026, 12, 2, 10, 0, tzinfo=DENVER)

    r1 = TimeRange(t0, t1)
    r2 = TimeRange(t1, t2)
    r3 = TimeRange(t0 + timedelta(minutes=15), t2)

    assert r1.overlaps(r2) is False
    assert r2.overlaps(r1) is False
    assert r1.overlaps(r3) is True
    assert r3.overlaps(r1) is True

    with pytest.raises(ValidationDomainError):
        TimeRange(datetime(2026, 12, 2, 9, 0), t1)  # noqa: DTZ001
    with pytest.raises(ValidationDomainError):
        TimeRange(t0, datetime(2026, 12, 2, 9, 30))  # noqa: DTZ001
    with pytest.raises(ValidationDomainError):
        TimeRange(t1, t1)
    with pytest.raises(ValidationDomainError):
        TimeRange(t2, t1)


@pytest.mark.unit
def test_appointment_state_machine_transitions() -> None:
    """State machine supports booked->confirmed, booked/confirmed->cancelled, reschedule->booked."""
    now = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
    future_start = datetime(2026, 12, 2, 10, 0, tzinfo=DENVER)
    appt = _make_appointment(starts_at=future_start, status=AppointmentStatus.BOOKED)

    assert appt.is_past(now) is False
    assert appt.is_past(future_start) is True
    appt.check_version(1)
    with pytest.raises(PreconditionFailedError) as ver_exc:
        appt.check_version(2)
    assert ver_exc.value.code is ErrorCode.PRECONDITION_FAILED

    # booked -> confirmed
    confirmed = appt.confirm(now)
    assert confirmed.status is AppointmentStatus.CONFIRMED
    assert confirmed.version == 2
    assert confirmed.updated_at == now.astimezone(UTC)

    # confirmed -> rescheduled resets to booked and keeps id, code, type_id
    new_start = datetime(2026, 12, 3, 14, 0, tzinfo=DENVER)
    new_end = new_start + timedelta(minutes=30)
    rescheduled = confirmed.reschedule(new_starts_at=new_start, new_ends_at=new_end, now=now)
    assert rescheduled.status is AppointmentStatus.BOOKED
    assert rescheduled.id == appt.id
    assert rescheduled.confirmation_code == appt.confirmation_code
    assert rescheduled.type_id == appt.type_id
    assert rescheduled.version == 3
    assert rescheduled.starts_at == new_start.astimezone(UTC)

    # confirmed -> cancelled
    cancelled = confirmed.cancel(now)
    assert cancelled.status is AppointmentStatus.CANCELLED
    assert cancelled.version == 3

    # booked -> cancelled
    cancelled_from_booked = appt.cancel(now)
    assert cancelled_from_booked.status is AppointmentStatus.CANCELLED


@pytest.mark.unit
def test_appointment_state_machine_rejects_invalid_and_past_transitions() -> None:
    """Cannot confirm non-booked, cannot modify cancelled or past appointments."""
    now = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
    future_start = datetime(2026, 12, 2, 10, 0, tzinfo=DENVER)
    past_start = datetime(2026, 12, 1, 8, 30, tzinfo=DENVER)

    confirmed = _make_appointment(starts_at=future_start, status=AppointmentStatus.CONFIRMED)
    cancelled = _make_appointment(starts_at=future_start, status=AppointmentStatus.CANCELLED)
    past_booked = _make_appointment(starts_at=past_start, status=AppointmentStatus.BOOKED)

    with pytest.raises(InvalidStateError) as exc1:
        confirmed.confirm(now)
    assert exc1.value.code is ErrorCode.INVALID_STATE

    with pytest.raises(InvalidStateError):
        cancelled.confirm(now)
    with pytest.raises(InvalidStateError):
        cancelled.cancel(now)
    with pytest.raises(InvalidStateError):
        cancelled.reschedule(
            new_starts_at=future_start + timedelta(days=1),
            new_ends_at=future_start + timedelta(days=1, minutes=30),
            now=now,
        )

    with pytest.raises(InvalidStateError):
        past_booked.confirm(now)
    with pytest.raises(InvalidStateError):
        past_booked.cancel(now)
    with pytest.raises(InvalidStateError):
        past_booked.reschedule(
            new_starts_at=future_start,
            new_ends_at=future_start + timedelta(minutes=30),
            now=now,
        )


@pytest.mark.unit
def test_validate_slot_timing_distinguishes_all_error_codes(schedule: ClinicSchedule) -> None:
    """Distinct errors for past, lead time, horizon, closed dates/Sunday, and office hours."""
    now = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)  # Tuesday 09:00 MST
    follow_up = schedule.appointment_types[AppointmentTypeId.FOLLOW_UP]
    new_patient = schedule.appointment_types[AppointmentTypeId.NEW_PATIENT]
    lab_work = schedule.appointment_types[AppointmentTypeId.LAB_WORK]

    # 1. Strictly past (and equal to now) -> slot_in_past
    with pytest.raises(SlotInPastError) as past_exc:
        validate_slot_timing(
            starts_at=now - timedelta(minutes=15),
            type_spec=follow_up,
            now=now,
            schedule=schedule,
        )
    assert past_exc.value.code is ErrorCode.SLOT_IN_PAST
    with pytest.raises(SlotInPastError):
        validate_slot_timing(starts_at=now, type_spec=follow_up, now=now, schedule=schedule)

    # 2. Within 60-min lead time -> insufficient_lead_time (distinct from slot_in_past)
    with pytest.raises(InsufficientLeadTimeError) as lead_exc:
        validate_slot_timing(
            starts_at=now + timedelta(minutes=45),
            type_spec=follow_up,
            now=now,
            schedule=schedule,
        )
    assert lead_exc.value.code is ErrorCode.INSUFFICIENT_LEAD_TIME

    # Exact 60-min lead time is allowed
    ends_at = validate_slot_timing(
        starts_at=now + timedelta(minutes=60),
        type_spec=follow_up,
        now=now,
        schedule=schedule,
    )
    assert ends_at == datetime(2026, 12, 1, 10, 30, tzinfo=DENVER)

    # 3. Booking window is 60 days: the 60th day is bookable, the 61st is not.
    last_bookable = datetime(2027, 1, 30, 9, 0, tzinfo=DENVER)  # Sat, 60 days after Dec 1, 2026
    assert validate_slot_timing(
        starts_at=last_bookable,
        type_spec=lab_work,
        now=now,
        schedule=schedule,
    ) == datetime(2027, 1, 30, 9, 15, tzinfo=DENVER)
    # Sun 2027-01-31 is 61 days ahead: the window check runs before the closed-day check.
    beyond_horizon = datetime(2027, 1, 31, 9, 0, tzinfo=DENVER)
    with pytest.raises(InvalidDateRangeError) as horizon_exc:
        validate_slot_timing(
            starts_at=beyond_horizon,
            type_spec=follow_up,
            now=now,
            schedule=schedule,
        )
    assert horizon_exc.value.code is ErrorCode.INVALID_DATE_RANGE

    # 4. Closed dates (2026-12-25, 2027-01-01) and Sunday -> clinic_closed
    for closed_dt in (
        datetime(2026, 12, 6, 10, 0, tzinfo=DENVER),  # Sunday
        datetime(2026, 12, 25, 10, 0, tzinfo=DENVER),  # Christmas
        datetime(2027, 1, 1, 10, 0, tzinfo=DENVER),  # New Year's Day
    ):
        with pytest.raises(ClinicClosedError) as closed_exc:
            validate_slot_timing(
                starts_at=closed_dt,
                type_spec=follow_up,
                now=now,
                schedule=schedule,
            )
        assert closed_exc.value.code is ErrorCode.CLINIC_CLOSED

    # 5. Outside office hours (before open, overrunning close, off 15-min grid)
    for bad_dt, spec in (
        (datetime(2026, 12, 2, 7, 45, tzinfo=DENVER), follow_up),  # before Wed 08:00
        (datetime(2026, 12, 2, 16, 45, tzinfo=DENVER), follow_up),  # ends 17:15 > 17:00
        (datetime(2026, 12, 5, 12, 15, tzinfo=DENVER), new_patient),  # Sat ends 13:15 > 13:00
        (datetime(2026, 12, 3, 18, 15, tzinfo=DENVER), new_patient),  # Thu ends 19:15 > 19:00
        (datetime(2026, 12, 2, 9, 5, tzinfo=DENVER), lab_work),  # off 15-min grid
    ):
        with pytest.raises(OutsideOfficeHoursError) as hours_exc:
            validate_slot_timing(
                starts_at=bad_dt,
                type_spec=spec,
                now=now,
                schedule=schedule,
            )
        assert hours_exc.value.code is ErrorCode.OUTSIDE_OFFICE_HOURS

    # 6. Valid boundary cases: Thu 18:00 (ends 19:00), Sat 12:00 (ends 13:00)
    thu_end = validate_slot_timing(
        starts_at=datetime(2026, 12, 3, 18, 0, tzinfo=DENVER),
        type_spec=new_patient,
        now=now,
        schedule=schedule,
    )
    assert thu_end == datetime(2026, 12, 3, 19, 0, tzinfo=DENVER)

    sat_end = validate_slot_timing(
        starts_at=datetime(2026, 12, 5, 12, 0, tzinfo=DENVER),
        type_spec=new_patient,
        now=now,
        schedule=schedule,
    )
    assert sat_end == datetime(2026, 12, 5, 13, 0, tzinfo=DENVER)

    # Naive datetimes rejected
    with pytest.raises(ValidationDomainError):
        validate_slot_timing(
            starts_at=datetime(2026, 12, 2, 10, 0),  # noqa: DTZ001
            type_spec=follow_up,
            now=now,
            schedule=schedule,
        )
    with pytest.raises(ValidationDomainError):
        validate_slot_timing(
            starts_at=datetime(2026, 12, 2, 10, 0, tzinfo=DENVER),
            type_spec=follow_up,
            now=datetime(2026, 12, 1, 9, 0),  # noqa: DTZ001
            schedule=schedule,
        )


@pytest.mark.unit
def test_slot_scope_and_same_type_rules() -> None:
    """Scoped slots cannot be used for plain booking or another appointment's change."""
    appt_a = UUID("01930000-0000-7000-8000-000000000011")
    appt_b = UUID("01930000-0000-7000-8000-000000000022")
    now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    starts = datetime(2026, 12, 2, 17, 0, tzinfo=UTC)

    unscoped = SlotPayload(
        type_id=AppointmentTypeId.FOLLOW_UP,
        starts_at=starts,
        expires_at=now + timedelta(minutes=15),
        for_appointment_id=None,
    )
    scoped_a = SlotPayload(
        type_id=AppointmentTypeId.FOLLOW_UP,
        starts_at=starts,
        expires_at=now + timedelta(minutes=15),
        for_appointment_id=appt_a,
    )

    # Plain book accepts unscoped, rejects scoped
    validate_slot_scope(payload=unscoped, target_appointment_id=None)
    with pytest.raises(SlotScopeMismatchError) as exc_book:
        validate_slot_scope(payload=scoped_a, target_appointment_id=None)
    assert exc_book.value.code is ErrorCode.SLOT_SCOPE_MISMATCH

    # Reschedule/replace accepts unscoped or matching id, rejects different id
    validate_slot_scope(payload=unscoped, target_appointment_id=appt_a)
    validate_slot_scope(payload=scoped_a, target_appointment_id=appt_a)
    with pytest.raises(SlotScopeMismatchError) as exc_other:
        validate_slot_scope(payload=scoped_a, target_appointment_id=appt_b)
    assert exc_other.value.code is ErrorCode.SLOT_SCOPE_MISMATCH

    # Same-type reschedule check
    validate_reschedule_same_type(
        current_type_id=AppointmentTypeId.FOLLOW_UP,
        slot_type_id=AppointmentTypeId.FOLLOW_UP,
    )
    with pytest.raises(TypeChangeNotAllowedError) as exc_type:
        validate_reschedule_same_type(
            current_type_id=AppointmentTypeId.FOLLOW_UP,
            slot_type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        )
    assert exc_type.value.code is ErrorCode.TYPE_CHANGE_NOT_ALLOWED
    assert "cancel" in exc_type.value.detail.lower()


@pytest.mark.unit
def test_check_conflicts_distinguishes_patient_conflict_and_slot_unavailable() -> None:
    """Overlaps check patient conflict before resource conflict, ignoring cancelled/excluded."""
    appt_id = UUID("01930000-0000-7000-8000-000000000011")
    other_res = UUID("01930000-0000-7000-8000-000000000099")
    t0 = datetime(2026, 12, 2, 10, 0, tzinfo=DENVER).astimezone(UTC)
    t1 = t0 + timedelta(minutes=30)

    existing = [
        BookedInterval(
            appointment_id=appt_id,
            resource_id=DEFAULT_RESOURCE_ID,
            starts_at=t0,
            ends_at=t1,
            status=AppointmentStatus.BOOKED,
            patient_name_key="alice smith",
            patient_dob=date(1990, 5, 14),
        ),
        BookedInterval(
            appointment_id=UUID("01930000-0000-7000-8000-000000000012"),
            resource_id=DEFAULT_RESOURCE_ID,
            starts_at=t1,
            ends_at=t1 + timedelta(minutes=30),
            status=AppointmentStatus.CANCELLED,
            patient_name_key="bob jones",
            patient_dob=date(1985, 1, 2),
        ),
    ]

    # Same patient overlapping -> patient_conflict (even on another resource)
    with pytest.raises(PatientConflictError) as pc_exc:
        check_conflicts(
            resource_id=other_res,
            starts_at=t0 + timedelta(minutes=15),
            ends_at=t1 + timedelta(minutes=15),
            patient_name_key="alice smith",
            patient_dob=date(1990, 5, 14),
            existing=existing,
        )
    assert pc_exc.value.code is ErrorCode.PATIENT_CONFLICT

    # Different patient on same resource -> slot_unavailable
    with pytest.raises(SlotUnavailableError) as su_exc:
        check_conflicts(
            resource_id=DEFAULT_RESOURCE_ID,
            starts_at=t0,
            ends_at=t1,
            patient_name_key="bob jones",
            patient_dob=date(1985, 1, 2),
            existing=existing,
        )
    assert su_exc.value.code is ErrorCode.SLOT_UNAVAILABLE

    # Excluded appointment id and cancelled bookings do not conflict
    check_conflicts(
        resource_id=DEFAULT_RESOURCE_ID,
        starts_at=t0,
        ends_at=t1,
        patient_name_key="alice smith",
        patient_dob=date(1990, 5, 14),
        existing=existing,
        exclude_appointment_id=appt_id,
    )
    check_conflicts(
        resource_id=DEFAULT_RESOURCE_ID,
        starts_at=t1,
        ends_at=t1 + timedelta(minutes=30),
        patient_name_key="bob jones",
        patient_dob=date(1985, 1, 2),
        existing=existing,
    )
    # Different resource & different patient -> no conflict
    check_conflicts(
        resource_id=other_res,
        starts_at=t0,
        ends_at=t1,
        patient_name_key="bob jones",
        patient_dob=date(1985, 1, 2),
        existing=existing,
    )


@pytest.mark.unit
def test_office_hours_spec_validation() -> None:
    """OfficeHoursSpec requires exactly 7 weekday entries and DayHoursSpec open < close."""
    from scheduling_api.domain.models import DayHoursSpec, OfficeHoursSpec

    with pytest.raises(ValidationDomainError):
        DayHoursSpec(open=time(17, 0), close=time(17, 0))
    with pytest.raises(ValidationDomainError):
        OfficeHoursSpec(by_weekday=(None, None), closed_dates=frozenset(), notes="bad")
