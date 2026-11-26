"""In-memory persistence adapters for fast unit/component tests and local evals."""

from __future__ import annotations

import asyncio
import hmac
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import TypeVar
from uuid import UUID, uuid4

from riverbend_contracts import AppointmentStatus, ErrorCode
from scheduling_api.domain.errors import (
    AppointmentNotFoundError,
    CodeCollisionExhaustedError,
    IdempotencyInProgressError,
    IdempotencyKeyReusedError,
    IdempotencyLeaseLostError,
    TypeChangeNotAllowedError,
    VerificationLockedError,
)
from scheduling_api.domain.models import (
    DEFAULT_RESOURCE_ID,
    DEFAULT_RESOURCE_NAME,
    IDEMPOTENCY_LEASE_SECONDS,
    IDEMPOTENCY_RETENTION_SECONDS,
    LOCKOUT_DURATION_SECONDS,
    LOCKOUT_MAX_CLIENT_FAILURES,
    LOCKOUT_MAX_TARGET_FAILURES,
    LOCKOUT_WINDOW_SECONDS,
    MAX_CODE_COLLISION_RETRIES,
    Appointment,
    BookedInterval,
    HandoffRecord,
    IdempotencyAcquireResult,
    IdempotencyCompletion,
    IdempotencyRecord,
    IdempotencyScope,
    IdempotencyStatus,
    LockoutStatus,
)
from scheduling_api.domain.rules import check_conflicts
from scheduling_api.ports.code_generator import CodeGenerator

_T = TypeVar("_T")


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

    def __init__(
        self,
        *,
        recent_window_days: int = 30,
        idempotency_store: InMemoryIdempotencyStore | None = None,
    ) -> None:
        self._recent_window_days = recent_window_days
        self._idempotency_store = idempotency_store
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

    async def _finalize_idempotency(
        self,
        completion: IdempotencyCompletion | None,
        *,
        appointment_id: UUID,
        replaced_appointment_id: UUID | None,
    ) -> None:
        if completion is None or self._idempotency_store is None:
            return
        await self._idempotency_store.complete(
            scope=completion.scope,
            lease_token=completion.lease_token,
            appointment_id=appointment_id,
            replaced_appointment_id=replaced_appointment_id,
            http_status=completion.http_status,
            event_type=completion.event_type,
            now=completion.now,
        )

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

    async def create(
        self,
        appointment: Appointment,
        *,
        actor: str,
        code_generator: CodeGenerator,
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        """Atomically enforce conflicts, unique code retry, and optional idempotency completion."""
        check_conflicts(
            resource_id=appointment.resource_id,
            starts_at=appointment.starts_at,
            ends_at=appointment.ends_at,
            patient_name_key=appointment.patient_name_key,
            patient_dob=appointment.patient_dob,
            existing=self._to_intervals(),
        )
        candidate = appointment
        for attempt in range(MAX_CODE_COLLISION_RETRIES):
            if attempt > 0:
                candidate = replace(candidate, confirmation_code=code_generator.generate())
            if candidate.confirmation_code not in self._by_code:
                # Validate/complete idempotency before mutating state so lease loss leaves no row
                await self._finalize_idempotency(
                    idempotency_completion,
                    appointment_id=candidate.id,
                    replaced_appointment_id=None,
                )
                self._appointments[candidate.id] = candidate
                self._by_code[candidate.confirmation_code] = candidate.id
                self.events.append(
                    AppointmentEventRecord(
                        appointment_id=candidate.id,
                        event_type="booked",
                        actor=actor,
                        at=candidate.created_at,
                        before_status=None,
                        after_status=candidate.status,
                    )
                )
                return candidate
        raise CodeCollisionExhaustedError(
            "Could not generate a unique confirmation code after multiple attempts."
        )

    async def update(
        self,
        appointment: Appointment,
        *,
        expected_version: int,
        event_type: str,
        actor: str,
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        """Atomically enforce version, immutable type_id, conflicts, and idempotency completion."""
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
        await self._finalize_idempotency(
            idempotency_completion,
            appointment_id=appointment.id,
            replaced_appointment_id=None,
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
        code_generator: CodeGenerator,
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> tuple[Appointment, Appointment]:
        """Atomically validate cancel + new booking before mutating any state (rollback-safe)."""
        current = self._appointments.get(cancelled.id)
        if current is None:
            raise AppointmentNotFoundError("Appointment not found.")
        current.check_version(expected_version)
        check_conflicts(
            resource_id=replacement.resource_id,
            starts_at=replacement.starts_at,
            ends_at=replacement.ends_at,
            patient_name_key=replacement.patient_name_key,
            patient_dob=replacement.patient_dob,
            existing=self._to_intervals(),
            exclude_appointment_id=cancelled.id,
        )

        candidate = replacement
        for attempt in range(MAX_CODE_COLLISION_RETRIES):
            if attempt > 0:
                candidate = replace(candidate, confirmation_code=code_generator.generate())
            if candidate.confirmation_code not in self._by_code:
                await self._finalize_idempotency(
                    idempotency_completion,
                    appointment_id=candidate.id,
                    replaced_appointment_id=cancelled.id,
                )
                self._appointments[cancelled.id] = cancelled
                self._appointments[candidate.id] = candidate
                self._by_code[candidate.confirmation_code] = candidate.id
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
                        appointment_id=candidate.id,
                        event_type="booked",
                        actor=actor,
                        at=candidate.created_at,
                        before_status=None,
                        after_status=candidate.status,
                    )
                )
                return cancelled, candidate
        raise CodeCollisionExhaustedError(
            "Could not generate a unique confirmation code after multiple attempts."
        )

    async def create_handoff(self, handoff: HandoffRecord) -> HandoffRecord:
        """Persist a staff handoff record."""
        self.handoffs[handoff.id] = handoff
        return handoff


class InMemoryIdempotencyStore:
    """In-memory IdempotencyStore mirroring SqlAlchemyIdempotencyStore lease-token semantics."""

    def __init__(self) -> None:
        self._records: dict[IdempotencyScope, IdempotencyRecord] = {}

    async def acquire(
        self,
        *,
        scope: IdempotencyScope,
        request_hash: str,
        now: datetime,
    ) -> IdempotencyAcquireResult:
        """Acquire or take over an expired lease with a fresh lease_token, or replay."""
        now_utc = now.astimezone(UTC)
        lease_until = now_utc + timedelta(seconds=IDEMPOTENCY_LEASE_SECONDS)
        expires_at = now_utc + timedelta(seconds=IDEMPOTENCY_RETENTION_SECONDS)
        new_lease_token = uuid4()

        existing = self._records.get(scope)
        if existing is None:
            record = IdempotencyRecord(
                scope=scope,
                status=IdempotencyStatus.IN_PROGRESS,
                request_hash=request_hash,
                lease_token=new_lease_token,
                in_progress_expires_at=lease_until,
                appointment_id=None,
                replaced_appointment_id=None,
                http_status=None,
                problem_code=None,
                problem_detail=None,
                event_type=None,
                created_at=now_utc,
                updated_at=now_utc,
                expires_at=expires_at,
            )
            self._records[scope] = record
            return IdempotencyAcquireResult(
                acquired=True, record=record, lease_token=new_lease_token
            )

        if not hmac.compare_digest(existing.request_hash, request_hash):
            raise IdempotencyKeyReusedError(
                "Idempotency-Key was already used with a different request payload."
            )

        if existing.status in (IdempotencyStatus.COMPLETED, IdempotencyStatus.FAILED):
            return IdempotencyAcquireResult(acquired=False, record=existing, lease_token=None)

        if (
            existing.in_progress_expires_at is not None
            and existing.in_progress_expires_at > now_utc
        ):
            raise IdempotencyInProgressError(
                "A request with this Idempotency-Key is currently in progress."
            )

        updated = replace(
            existing,
            lease_token=new_lease_token,
            in_progress_expires_at=lease_until,
            updated_at=now_utc,
            expires_at=expires_at,
        )
        self._records[scope] = updated
        return IdempotencyAcquireResult(acquired=True, record=updated, lease_token=new_lease_token)

    async def complete(
        self,
        *,
        scope: IdempotencyScope,
        lease_token: UUID,
        appointment_id: UUID,
        replaced_appointment_id: UUID | None,
        http_status: int,
        event_type: str,
        now: datetime,
    ) -> IdempotencyRecord:
        """Mark an active lease_token completed with non-PII appointment references."""
        existing = self._records.get(scope)
        if (
            existing is None
            or existing.status is not IdempotencyStatus.IN_PROGRESS
            or existing.lease_token != lease_token
        ):
            raise IdempotencyLeaseLostError(
                "Idempotency lease is no longer owned by this worker; mutation aborted."
            )
        updated = replace(
            existing,
            status=IdempotencyStatus.COMPLETED,
            lease_token=None,
            in_progress_expires_at=None,
            appointment_id=appointment_id,
            replaced_appointment_id=replaced_appointment_id,
            http_status=http_status,
            problem_code=None,
            problem_detail=None,
            event_type=event_type,
            updated_at=now.astimezone(UTC),
        )
        self._records[scope] = updated
        return updated

    async def fail(
        self,
        *,
        scope: IdempotencyScope,
        lease_token: UUID,
        http_status: int,
        problem_code: ErrorCode,
        problem_detail: str,
        now: datetime,
    ) -> IdempotencyRecord:
        """Mark an active lease_token failed with deterministic 4xx problem metadata."""
        existing = self._records.get(scope)
        if (
            existing is None
            or existing.status is not IdempotencyStatus.IN_PROGRESS
            or existing.lease_token != lease_token
        ):
            raise IdempotencyLeaseLostError(
                "Idempotency lease is no longer owned by this worker; failure not recorded."
            )
        updated = replace(
            existing,
            status=IdempotencyStatus.FAILED,
            lease_token=None,
            in_progress_expires_at=None,
            appointment_id=None,
            replaced_appointment_id=None,
            http_status=http_status,
            problem_code=problem_code,
            problem_detail=problem_detail,
            event_type=None,
            updated_at=now.astimezone(UTC),
        )
        self._records[scope] = updated
        return updated

    async def release_on_error(self, *, scope: IdempotencyScope, lease_token: UUID) -> None:
        """Delete an active in_progress row owned by lease_token after a 5xx/unhandled failure."""
        existing = self._records.get(scope)
        if (
            existing is None
            or existing.status is not IdempotencyStatus.IN_PROGRESS
            or existing.lease_token != lease_token
        ):
            raise IdempotencyLeaseLostError(
                "Idempotency lease is no longer owned by this worker; release aborted."
            )
        del self._records[scope]


@dataclass(frozen=True, slots=True)
class _AttemptRecord:
    target_key_hash: str
    client_key_hash: str
    at: datetime
    success: bool


class InMemoryVerificationLockoutStore:
    """In-memory VerificationLockoutStore mirroring SqlAlchemyVerificationLockoutStore."""

    def __init__(self) -> None:
        self._attempts: dict[int, _AttemptRecord] = {}
        self._next_attempt_id = 0
        self._lock = asyncio.Lock()

    def attempt_count(self) -> int:
        """Return total recorded verification attempts (test inspection helper)."""
        return len(self._attempts)

    async def check_locked(
        self,
        *,
        target_key_hash: str,
        client_key_hash: str,
        now: datetime,
    ) -> LockoutStatus:
        """Check 1-hour sliding window: 5/hr per target hash or 20/hr per client IP hash."""
        now_utc = now.astimezone(UTC)
        window_start = now_utc - timedelta(seconds=LOCKOUT_WINDOW_SECONDS)

        target_failures = [
            a.at
            for a in self._attempts.values()
            if not a.success
            and a.target_key_hash == target_key_hash
            and window_start <= a.at <= now_utc
        ]
        client_failures = [
            a.at
            for a in self._attempts.values()
            if not a.success
            and a.client_key_hash == client_key_hash
            and window_start <= a.at <= now_utc
        ]

        locked_until: datetime | None = None
        if len(target_failures) >= LOCKOUT_MAX_TARGET_FAILURES:
            candidate = max(target_failures) + timedelta(seconds=LOCKOUT_DURATION_SECONDS)
            if candidate > now_utc:
                locked_until = candidate
        if len(client_failures) >= LOCKOUT_MAX_CLIENT_FAILURES:
            candidate = max(client_failures) + timedelta(seconds=LOCKOUT_DURATION_SECONDS)
            if candidate > now_utc and (locked_until is None or candidate > locked_until):
                locked_until = candidate

        if locked_until is None:
            return LockoutStatus(locked=False, locked_until=None, retry_after_seconds=0)

        retry_after = max(1, math.ceil((locked_until - now_utc).total_seconds()))
        return LockoutStatus(
            locked=True,
            locked_until=locked_until,
            retry_after_seconds=retry_after,
        )

    async def record_attempt(
        self,
        *,
        target_key_hash: str,
        client_key_hash: str,
        success: bool,
        now: datetime,
    ) -> None:
        """Append a hashed verification attempt."""
        self._next_attempt_id += 1
        self._attempts[self._next_attempt_id] = _AttemptRecord(
            target_key_hash=target_key_hash,
            client_key_hash=client_key_hash,
            at=now.astimezone(UTC),
            success=success,
        )

    async def run_with_lockout(
        self,
        *,
        target_key_hash: str,
        client_key_hash: str,
        now: datetime,
        lookup: Callable[[], Awaitable[tuple[bool, _T]]],
    ) -> _T:
        """Reserve failure slot under lock, release during lookup, promote or remove on fault."""
        async with self._lock:
            status = await self.check_locked(
                target_key_hash=target_key_hash,
                client_key_hash=client_key_hash,
                now=now,
            )
            if status.locked:
                raise VerificationLockedError(
                    "Too many failed verification attempts. Please try again later.",
                    retry_after_seconds=status.retry_after_seconds,
                )
            self._next_attempt_id += 1
            attempt_id = self._next_attempt_id
            self._attempts[attempt_id] = _AttemptRecord(
                target_key_hash=target_key_hash,
                client_key_hash=client_key_hash,
                at=now.astimezone(UTC),
                success=False,
            )

        try:
            matched, result = await lookup()
            if matched:
                async with self._lock:
                    existing = self._attempts.get(attempt_id)
                    if existing is not None:
                        self._attempts[attempt_id] = replace(existing, success=True)
        except BaseException:
            async with self._lock:
                self._attempts.pop(attempt_id, None)
            raise

        return result
