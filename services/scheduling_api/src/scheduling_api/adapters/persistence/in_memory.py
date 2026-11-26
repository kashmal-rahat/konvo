"""In-memory AppointmentRepository adapter for fast unit/component tests and local evals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from riverbend_contracts import AppointmentStatus
from scheduling_api.domain.errors import (
    AppointmentNotFoundError,
    TypeChangeNotAllowedError,
)
from scheduling_api.domain.models import (
    DEFAULT_RESOURCE_ID,
    DEFAULT_RESOURCE_NAME,
    Appointment,
    BookedInterval,
    HandoffRecord,
)
from scheduling_api.domain.rules import check_conflicts
from scheduling_api.ports.repository import ConfirmationCodeCollisionError


@dataclass(frozen=True, slots=True)
class AppointmentEventRecord:
    """Append-only audit trail entry mirroring M3's appointment_events table."""

    appointment_id: UUID
    event_type: str
    actor: str
    at: datetime
    before_status: AppointmentStatus | None
    after_status: AppointmentStatus


class InMemoryAppointmentRepository:
    """In-memory repository enforcing all M2/M3 storage invariants for N=1 clinic resource."""

    def __init__(self, *, recent_window_days: int = 30) -> None:
        self._recent_window_days = recent_window_days
        self.resources: dict[UUID, str] = {DEFAULT_RESOURCE_ID: DEFAULT_RESOURCE_NAME}
        self._appointments: dict[UUID, Appointment] = {}
        self._by_code: dict[str, UUID] = {}
        self.events: list[AppointmentEventRecord] = []
        self.handoffs: dict[UUID, HandoffRecord] = {}

    def _to_intervals(self) -> list[BookedInterval]:
        return [
            BookedInterval(
                appointment_id=a.id,
                resource_id=a.resource_id,
                starts_at=a.starts_at,
                ends_at=a.ends_at,
                status=a.status,
                patient_name_key=a.patient_name_key,
                patient_dob=a.patient_dob,
            )
            for a in self._appointments.values()
        ]

    async def list_bookings_in_range(
        self,
        *,
        resource_id: UUID,
        starts_at: datetime,
        ends_at: datetime,
    ) -> list[BookedInterval]:
        """Return non-cancelled bookings overlapping [starts_at, ends_at) on resource_id."""
        start_utc = starts_at.astimezone(UTC)
        end_utc = ends_at.astimezone(UTC)
        return [
            BookedInterval(
                appointment_id=a.id,
                resource_id=a.resource_id,
                starts_at=a.starts_at,
                ends_at=a.ends_at,
                status=a.status,
                patient_name_key=a.patient_name_key,
                patient_dob=a.patient_dob,
            )
            for a in self._appointments.values()
            if a.status is not AppointmentStatus.CANCELLED
            and a.resource_id == resource_id
            and a.starts_at < end_utc
            and start_utc < a.ends_at
        ]

    async def get_by_id(self, appointment_id: UUID) -> Appointment | None:
        """Load an appointment by UUID, or None."""
        return self._appointments.get(appointment_id)

    async def find_by_confirmation_code(self, code: str) -> Appointment | None:
        """Find an appointment by confirmation code regardless of status or date."""
        appt_id = self._by_code.get(code)
        if appt_id is None:
            return None
        return self._appointments[appt_id]

    async def find_by_patient(
        self,
        *,
        patient_name_key: str,
        patient_dob: date,
        now: datetime,
        include_recent: bool = False,
    ) -> list[Appointment]:
        """Find upcoming appointments (or recent past/cancelled if include_recent=True)."""
        now_utc = now.astimezone(UTC)
        recent_cutoff = now_utc - timedelta(days=self._recent_window_days)
        matches: list[Appointment] = []
        for appt in self._appointments.values():
            if appt.patient_name_key != patient_name_key or appt.patient_dob != patient_dob:
                continue
            is_upcoming_active = (
                appt.starts_at > now_utc and appt.status is not AppointmentStatus.CANCELLED
            )
            if is_upcoming_active or (include_recent and appt.starts_at >= recent_cutoff):
                matches.append(appt)
        matches.sort(key=lambda a: a.starts_at)
        return matches

    async def create(self, appointment: Appointment, *, actor: str) -> Appointment:
        """Atomically enforce unique confirmation code and conflict rules, then store."""
        if appointment.confirmation_code in self._by_code:
            raise ConfirmationCodeCollisionError(
                f"Confirmation code {appointment.confirmation_code} already exists."
            )
        check_conflicts(
            resource_id=appointment.resource_id,
            starts_at=appointment.starts_at,
            ends_at=appointment.ends_at,
            patient_name_key=appointment.patient_name_key,
            patient_dob=appointment.patient_dob,
            existing=self._to_intervals(),
        )
        self._appointments[appointment.id] = appointment
        self._by_code[appointment.confirmation_code] = appointment.id
        self.events.append(
            AppointmentEventRecord(
                appointment_id=appointment.id,
                event_type="booked",
                actor=actor,
                at=appointment.created_at,
                before_status=None,
                after_status=appointment.status,
            )
        )
        return appointment

    async def update(
        self,
        appointment: Appointment,
        *,
        expected_version: int,
        event_type: str,
        actor: str,
    ) -> Appointment:
        """Atomically enforce version, immutable type_id, and conflicts before updating."""
        current = self._appointments.get(appointment.id)
        if current is None:
            raise AppointmentNotFoundError("Appointment not found.")
        current.check_version(expected_version)
        if appointment.type_id is not current.type_id:
            raise TypeChangeNotAllowedError(
                "Appointment type cannot be changed in place; cancel and book a new appointment."
            )
        if appointment.status is not AppointmentStatus.CANCELLED:
            check_conflicts(
                resource_id=appointment.resource_id,
                starts_at=appointment.starts_at,
                ends_at=appointment.ends_at,
                patient_name_key=appointment.patient_name_key,
                patient_dob=appointment.patient_dob,
                existing=self._to_intervals(),
                exclude_appointment_id=appointment.id,
            )
        self._appointments[appointment.id] = appointment
        self.events.append(
            AppointmentEventRecord(
                appointment_id=appointment.id,
                event_type=event_type,
                actor=actor,
                at=appointment.updated_at,
                before_status=current.status,
                after_status=appointment.status,
            )
        )
        return appointment

    async def replace(
        self,
        *,
        cancelled: Appointment,
        expected_version: int,
        replacement: Appointment,
        actor: str,
    ) -> tuple[Appointment, Appointment]:
        """Atomically validate cancel + new booking before mutating any state (rollback-safe)."""
        current = self._appointments.get(cancelled.id)
        if current is None:
            raise AppointmentNotFoundError("Appointment not found.")
        current.check_version(expected_version)
        if replacement.confirmation_code in self._by_code:
            raise ConfirmationCodeCollisionError(
                f"Confirmation code {replacement.confirmation_code} already exists."
            )
        # Validate conflicts ignoring the cancelled original appointment (its slot is freed)
        check_conflicts(
            resource_id=replacement.resource_id,
            starts_at=replacement.starts_at,
            ends_at=replacement.ends_at,
            patient_name_key=replacement.patient_name_key,
            patient_dob=replacement.patient_dob,
            existing=self._to_intervals(),
            exclude_appointment_id=cancelled.id,
        )

        # Commit both mutations together
        self._appointments[cancelled.id] = cancelled
        self._appointments[replacement.id] = replacement
        self._by_code[replacement.confirmation_code] = replacement.id
        self.events.append(
            AppointmentEventRecord(
                appointment_id=cancelled.id,
                event_type="cancelled",
                actor=actor,
                at=cancelled.updated_at,
                before_status=current.status,
                after_status=cancelled.status,
            )
        )
        self.events.append(
            AppointmentEventRecord(
                appointment_id=replacement.id,
                event_type="booked",
                actor=actor,
                at=replacement.created_at,
                before_status=None,
                after_status=replacement.status,
            )
        )
        return cancelled, replacement

    async def create_handoff(self, handoff: HandoffRecord) -> HandoffRecord:
        """Persist a staff handoff record."""
        self.handoffs[handoff.id] = handoff
        return handoff
