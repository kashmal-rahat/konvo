"""Pure scheduling domain entities, value objects, and appointment state machine."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from enum import StrEnum
from uuid import UUID
from zoneinfo import ZoneInfo

from riverbend_contracts import (
    DEFAULT_BOOKING_HORIZON_DAYS,
    AppointmentStatus,
    AppointmentTypeId,
    ErrorCode,
    HandoffStatus,
    InsuranceStatus,
)
from scheduling_api.domain.errors import (
    InvalidStateError,
    PreconditionFailedError,
    ValidationDomainError,
)

DEFAULT_RESOURCE_ID = UUID("01930000-0000-7000-8000-000000000001")
DEFAULT_RESOURCE_NAME = "Outpatient Clinic"
SLOT_GRID_MINUTES = 15
DEFAULT_MIN_LEAD_MINUTES = 60
MAX_BOOKING_HORIZON_DAYS = DEFAULT_BOOKING_HORIZON_DAYS
MAX_AVAILABILITY_RANGE_DAYS = 31
SLOT_TOKEN_TTL_SECONDS = 15 * 60
APPOINTMENT_TOKEN_TTL_SECONDS = 15 * 60
DEFAULT_AVAILABILITY_LIMIT = 6
MAX_AVAILABILITY_LIMIT = 20
MAX_CODE_COLLISION_RETRIES = 5
IDEMPOTENCY_LEASE_SECONDS = 10
IDEMPOTENCY_RETENTION_SECONDS = 24 * 60 * 60
LOCKOUT_WINDOW_SECONDS = 60 * 60
LOCKOUT_DURATION_SECONDS = 15 * 60
LOCKOUT_MAX_TARGET_FAILURES = 5
LOCKOUT_MAX_CLIENT_FAILURES = 20


class IdempotencyStatus(StrEnum):
    """Lifecycle status of an idempotency record."""

    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class AppointmentTypeSpec:
    """Immutable appointment type specification."""

    id: AppointmentTypeId
    name: str
    duration_minutes: int


@dataclass(frozen=True, slots=True)
class DayHoursSpec:
    """Clinic opening and closing local wall-clock times for a weekday."""

    open: time
    close: time

    def __post_init__(self) -> None:
        if self.open >= self.close:
            raise ValidationDomainError("Opening time must be strictly earlier than closing time.")


@dataclass(frozen=True, slots=True)
class OfficeHoursSpec:
    """Weekly clinic schedule indexed Monday=0 .. Sunday=6 plus closed holiday dates."""

    by_weekday: tuple[DayHoursSpec | None, ...]
    closed_dates: frozenset[date]
    notes: str

    def __post_init__(self) -> None:
        if len(self.by_weekday) != 7:
            raise ValidationDomainError("by_weekday must contain exactly 7 weekday entries.")

    def hours_for_date(self, local_date: date) -> DayHoursSpec | None:
        """Return opening hours for local_date, or None when closed (holiday or Sunday)."""
        if local_date in self.closed_dates:
            return None
        return self.by_weekday[local_date.weekday()]


@dataclass(frozen=True, slots=True)
class ClinicSchedule:
    """Complete pure scheduling configuration for the outpatient clinic."""

    time_zone: ZoneInfo
    office_hours: OfficeHoursSpec
    appointment_types: dict[AppointmentTypeId, AppointmentTypeSpec]
    min_lead_minutes: int = DEFAULT_MIN_LEAD_MINUTES
    max_horizon_days: int = MAX_BOOKING_HORIZON_DAYS


@dataclass(frozen=True, slots=True)
class TimeRange:
    """Half-open timezone-aware time interval [starts_at, ends_at)."""

    starts_at: datetime
    ends_at: datetime

    def __post_init__(self) -> None:
        if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
            raise ValidationDomainError("TimeRange bounds must be timezone-aware.")
        if self.starts_at >= self.ends_at:
            raise ValidationDomainError("TimeRange starts_at must be strictly before ends_at.")

    def overlaps(self, other: TimeRange) -> bool:
        """Return True if the half-open intervals [start, end) intersect."""
        return self.starts_at < other.ends_at and other.starts_at < self.ends_at


@dataclass(frozen=True, slots=True)
class BookedInterval:
    """Lightweight projection of an existing booking for availability and conflict checks."""

    appointment_id: UUID
    resource_id: UUID
    starts_at: datetime
    ends_at: datetime
    status: AppointmentStatus
    patient_name_key: str
    patient_dob: date


@dataclass(frozen=True, slots=True)
class SlotPayload:
    """Verified payload decoded from an HMAC-signed slot_id."""

    type_id: AppointmentTypeId
    starts_at: datetime
    expires_at: datetime
    for_appointment_id: UUID | None


@dataclass(frozen=True, slots=True)
class AvailableSlot:
    """Single open appointment slot rendered in hospital local time."""

    slot_id: str
    type_id: AppointmentTypeId
    starts_at: datetime
    ends_at: datetime
    duration_minutes: int
    display_label: str


@dataclass(frozen=True, slots=True)
class DayAvailability:
    """Per-day summary of open slots in a queried date range."""

    local_date: date
    open_slots: int
    first_start: datetime | None
    last_start: datetime | None


@dataclass(frozen=True, slots=True)
class AvailabilityPage:
    """Paginated availability result with per-day summary and next_cursor."""

    type_id: AppointmentTypeId
    time_zone: str
    days: tuple[DayAvailability, ...]
    slots: tuple[AvailableSlot, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class AppointmentTokenPayload:
    """Verified payload decoded from an HMAC-signed X-Appointment-Token."""

    appointment_id: UUID
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Appointment:
    """Outpatient appointment aggregate enforcing the lifecycle state machine."""

    id: UUID
    confirmation_code: str
    type_id: AppointmentTypeId
    resource_id: UUID
    patient_name: str
    patient_name_key: str
    patient_dob: date
    starts_at: datetime
    ends_at: datetime
    status: AppointmentStatus
    version: int
    created_at: datetime
    updated_at: datetime

    def is_past(self, now: datetime) -> bool:
        """Return True if the appointment has already started or passed."""
        return self.starts_at <= now

    def check_version(self, expected_version: int) -> None:
        """Enforce optimistic concurrency version match (If-Match)."""
        if self.version != expected_version:
            raise PreconditionFailedError(
                f"Expected appointment version {expected_version}, found {self.version}."
            )

    def confirm(self, now: datetime) -> Appointment:
        """Transition a future booked appointment to confirmed."""
        if self.status is not AppointmentStatus.BOOKED:
            raise InvalidStateError(
                f"Only booked appointments can be confirmed (current status: {self.status.value})."
            )
        if self.is_past(now):
            raise InvalidStateError("Past appointments cannot be confirmed.")
        return replace(
            self,
            status=AppointmentStatus.CONFIRMED,
            version=self.version + 1,
            updated_at=now.astimezone(UTC),
        )

    def cancel(self, now: datetime) -> Appointment:
        """Transition a future booked or confirmed appointment to cancelled."""
        if self.status is AppointmentStatus.CANCELLED:
            raise InvalidStateError("Appointment is already cancelled.")
        if self.is_past(now):
            raise InvalidStateError("Past appointments cannot be cancelled.")
        return replace(
            self,
            status=AppointmentStatus.CANCELLED,
            version=self.version + 1,
            updated_at=now.astimezone(UTC),
        )

    def reschedule(
        self,
        *,
        new_starts_at: datetime,
        new_ends_at: datetime,
        now: datetime,
    ) -> Appointment:
        """Move a future active appointment to a new time, resetting status to booked."""
        if self.status is AppointmentStatus.CANCELLED:
            raise InvalidStateError("Cancelled appointments cannot be rescheduled.")
        if self.is_past(now):
            raise InvalidStateError("Past appointments cannot be rescheduled.")
        return replace(
            self,
            starts_at=new_starts_at.astimezone(UTC),
            ends_at=new_ends_at.astimezone(UTC),
            status=AppointmentStatus.BOOKED,
            version=self.version + 1,
            updated_at=now.astimezone(UTC),
        )


@dataclass(frozen=True, slots=True)
class HandoffRecord:
    """Recorded staff handoff request."""

    id: UUID
    reason: str
    conversation_ref: str | None
    status: HandoffStatus
    created_at: datetime


@dataclass(frozen=True, slots=True)
class InsuranceMatch:
    """Result of deterministic insurance-plan matching."""

    status: InsuranceStatus
    query: str
    matched_plan: str | None
    candidates: tuple[str, ...]
    notes: str


@dataclass(frozen=True, slots=True)
class IdempotencyScope:
    """Composite primary key identifying an idempotent mutation scope."""

    caller: str
    session_ref_hash: str
    route: str
    key: str


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """PII-free idempotency state stored per (caller, session_ref_hash, route, key)."""

    scope: IdempotencyScope
    status: IdempotencyStatus
    request_hash: str
    lease_token: UUID | None
    in_progress_expires_at: datetime | None
    appointment_id: UUID | None
    replaced_appointment_id: UUID | None
    http_status: int | None
    problem_code: ErrorCode | None
    problem_detail: str | None
    event_type: str | None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class IdempotencyAcquireResult:
    """Result of acquiring an idempotency key: either acquired lease or terminal replay."""

    acquired: bool
    record: IdempotencyRecord
    lease_token: UUID | None = None


@dataclass(frozen=True, slots=True)
class IdempotencyCompletion:
    """Metadata for atomically completing an idempotency lease inside a business write tx."""

    scope: IdempotencyScope
    lease_token: UUID
    http_status: int
    event_type: str
    now: datetime


@dataclass(frozen=True, slots=True)
class LockoutStatus:
    """Evaluation of brute-force lockout state for a target and client IP hash."""

    locked: bool
    locked_until: datetime | None
    retry_after_seconds: int


def appointment_audit_snapshot(appointment: Appointment) -> dict[str, object]:
    """Build a non-PII scheduling state snapshot for append-only appointment_events."""
    return {
        "type_id": appointment.type_id.value,
        "resource_id": str(appointment.resource_id),
        "starts_at": appointment.starts_at.astimezone(UTC).isoformat(),
        "ends_at": appointment.ends_at.astimezone(UTC).isoformat(),
        "status": appointment.status.value,
        "version": appointment.version,
    }
