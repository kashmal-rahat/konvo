"""Pure scheduling validation rules (timing, scope, same-type reschedule, conflicts)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from riverbend_contracts import AppointmentStatus, AppointmentTypeId
from scheduling_api.domain.errors import (
    ClinicClosedError,
    InsufficientLeadTimeError,
    InvalidDateRangeError,
    OutsideOfficeHoursError,
    PatientConflictError,
    SlotInPastError,
    SlotScopeMismatchError,
    SlotUnavailableError,
    TypeChangeNotAllowedError,
    ValidationDomainError,
)
from scheduling_api.domain.models import (
    SLOT_GRID_MINUTES,
    AppointmentTypeSpec,
    BookedInterval,
    ClinicSchedule,
    SlotPayload,
)


def validate_slot_timing(
    *,
    starts_at: datetime,
    type_spec: AppointmentTypeSpec,
    now: datetime,
    schedule: ClinicSchedule,
) -> datetime:
    """Validate slot start against past, lead time, horizon, closed dates, hours, and grid.

    Returns the computed appointment end timestamp in the clinic's local timezone.
    """
    if starts_at.tzinfo is None or now.tzinfo is None:
        raise ValidationDomainError("Slot and current timestamps must be timezone-aware.")

    start_utc = starts_at.astimezone(UTC)
    now_utc = now.astimezone(UTC)

    if start_utc <= now_utc:
        raise SlotInPastError("Appointment time cannot be in the past.")

    min_start_utc = now_utc + timedelta(minutes=schedule.min_lead_minutes)
    if start_utc < min_start_utc:
        raise InsufficientLeadTimeError(
            f"Appointments must be booked at least {schedule.min_lead_minutes} minutes in advance."
        )

    tz = schedule.time_zone
    local_start = start_utc.astimezone(tz)
    local_date = local_start.date()
    today_local = now_utc.astimezone(tz).date()
    max_date = today_local + timedelta(days=schedule.max_horizon_days)
    if local_date > max_date:
        raise InvalidDateRangeError(
            f"Appointments cannot be booked more than {schedule.max_horizon_days} days ahead."
        )

    day_hours = schedule.office_hours.hours_for_date(local_date)
    if day_hours is None:
        raise ClinicClosedError(f"The clinic is closed on {local_date.isoformat()}.")

    open_utc = (
        datetime.combine(local_date, day_hours.open, tzinfo=tz).replace(fold=0).astimezone(UTC)
    )
    close_utc = (
        datetime.combine(local_date, day_hours.close, tzinfo=tz).replace(fold=1).astimezone(UTC)
    )
    end_utc = start_utc + timedelta(minutes=type_spec.duration_minutes)

    if start_utc < open_utc or end_utc > close_utc:
        raise OutsideOfficeHoursError(
            "An appointment must start and end within clinic office hours."
        )

    offset_seconds = int((start_utc - open_utc).total_seconds())
    if offset_seconds % (SLOT_GRID_MINUTES * 60) != 0:
        raise OutsideOfficeHoursError(
            f"Appointments must start on the {SLOT_GRID_MINUTES}-minute clinic grid."
        )

    return end_utc.astimezone(tz)


def validate_slot_scope(*, payload: SlotPayload, target_appointment_id: UUID | None) -> None:
    """Enforce that scoped slots are used only for the specific appointment being changed."""
    if target_appointment_id is None:
        if payload.for_appointment_id is not None:
            raise SlotScopeMismatchError(
                "A slot scoped to an existing appointment cannot be used for a new booking."
            )
        return

    if (
        payload.for_appointment_id is not None
        and payload.for_appointment_id != target_appointment_id
    ):
        raise SlotScopeMismatchError("This slot is scoped to a different appointment.")


def validate_reschedule_same_type(
    *,
    current_type_id: AppointmentTypeId,
    slot_type_id: AppointmentTypeId,
) -> None:
    """Block changing appointment type during reschedule."""
    if current_type_id is not slot_type_id:
        raise TypeChangeNotAllowedError(
            "Rescheduling must keep the same appointment type. "
            "To change appointment types, cancel this appointment and book a new one."
        )


def check_conflicts(
    *,
    resource_id: UUID,
    starts_at: datetime,
    ends_at: datetime,
    patient_name_key: str,
    patient_dob: date,
    existing: Sequence[BookedInterval],
    exclude_appointment_id: UUID | None = None,
) -> None:
    """Reject overlapping patient bookings and clinic resource double-bookings."""
    start_utc = starts_at.astimezone(UTC)
    end_utc = ends_at.astimezone(UTC)
    resource_conflict = False

    for booking in existing:
        if booking.status is AppointmentStatus.CANCELLED:
            continue
        if exclude_appointment_id is not None and booking.appointment_id == exclude_appointment_id:
            continue
        if not (
            start_utc < booking.ends_at.astimezone(UTC)
            and booking.starts_at.astimezone(UTC) < end_utc
        ):
            continue

        if booking.patient_name_key == patient_name_key and booking.patient_dob == patient_dob:
            raise PatientConflictError(
                "The patient already has an overlapping appointment at this time."
            )
        if booking.resource_id == resource_id:
            resource_conflict = True

    if resource_conflict:
        raise SlotUnavailableError("The selected time slot is no longer available.")
