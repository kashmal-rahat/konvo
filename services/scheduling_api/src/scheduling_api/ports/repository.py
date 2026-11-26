"""Appointment and handoff persistence port."""

from __future__ import annotations

from datetime import date, datetime
from typing import Protocol
from uuid import UUID

from scheduling_api.domain.models import (
    Appointment,
    BookedInterval,
    HandoffRecord,
    IdempotencyCompletion,
)
from scheduling_api.ports.code_generator import CodeGenerator


class AppointmentRepository(Protocol):
    """Async repository port implemented by InMemory (M2) and SQLAlchemy/Postgres (M3)."""

    async def list_bookings_in_range(
        self,
        *,
        resource_id: UUID,
        starts_at: datetime,
        ends_at: datetime,
    ) -> list[BookedInterval]:
        """Return non-cancelled bookings overlapping [starts_at, ends_at) for a resource."""
        ...

    async def get_by_id(self, appointment_id: UUID) -> Appointment | None:
        """Load an appointment by its UUID, or None if not found."""
        ...

    async def find_by_confirmation_code(self, code: str) -> Appointment | None:
        """Find an appointment by normalized confirmation code (any status, past or future)."""
        ...

    async def find_by_patient(
        self,
        *,
        patient_name_key: str,
        patient_dob: date,
        now: datetime,
        include_recent: bool = False,
    ) -> list[Appointment]:
        """Find appointments for a normalized patient name and exact DOB."""
        ...

    async def create(
        self,
        appointment: Appointment,
        *,
        actor: str,
        code_generator: CodeGenerator,
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        """Persist appointment, audit event, and optional idempotency completion atomically."""
        ...

    async def update(
        self,
        appointment: Appointment,
        *,
        expected_version: int,
        event_type: str,
        actor: str,
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        """Atomically update an appointment with version, immutable type, and conflict checks."""
        ...

    async def replace(
        self,
        *,
        cancelled: Appointment,
        expected_version: int,
        replacement: Appointment,
        actor: str,
        code_generator: CodeGenerator,
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> tuple[Appointment, Appointment]:
        """Atomically cancel an appointment and create its replacement in one transaction."""
        ...

    async def create_handoff(self, handoff: HandoffRecord) -> HandoffRecord:
        """Persist a staff handoff record."""
        ...
