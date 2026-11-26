"""Async SQLAlchemy 2 / PostgreSQL 17 adapters for appointments, idempotency, and lockouts."""

from __future__ import annotations

import hmac
import math
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypeVar
from uuid import UUID, uuid4

import structlog
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from riverbend_contracts import AppointmentStatus, AppointmentTypeId, ErrorCode
from scheduling_api.adapters.persistence.models import (
    AppointmentEventRow,
    AppointmentRow,
    HandoffRequestRow,
    IdempotencyKeyRow,
    VerificationAttemptRow,
)
from scheduling_api.domain.errors import (
    AppointmentNotFoundError,
    CodeCollisionExhaustedError,
    IdempotencyInProgressError,
    IdempotencyKeyReusedError,
    IdempotencyLeaseLostError,
    PatientConflictError,
    PreconditionFailedError,
    SlotUnavailableError,
    TypeChangeNotAllowedError,
    VerificationBusyError,
    VerificationLockedError,
)
from scheduling_api.domain.models import (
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
    appointment_audit_snapshot,
)
from scheduling_api.domain.rules import check_conflicts
from scheduling_api.ports.code_generator import CodeGenerator

_T = TypeVar("_T")
_logger = structlog.get_logger(__name__)

_CONSTRAINT_CONFIRMATION_CODE = "uq_appointments_confirmation_code"
_CONSTRAINT_RESOURCE_OVERLAP = "excl_appointments_resource_overlap"
_CONSTRAINT_PATIENT_OVERLAP = "excl_appointments_patient_overlap"


class _CodeCollisionError(Exception):
    """Internal marker for unique confirmation_code collision inside a SAVEPOINT."""


def _extract_pg_error_info(exc: DBAPIError) -> tuple[str | None, str | None, str | None]:
    """Unwrap SQLAlchemy/asyncpg exception to (sqlstate, constraint_name, detail)."""
    orig: Any = exc.orig
    cause: Any = getattr(orig, "__cause__", None)
    pg_exc = cause if cause is not None and hasattr(cause, "sqlstate") else orig
    sqlstate = getattr(pg_exc, "sqlstate", None)
    constraint = getattr(pg_exc, "constraint_name", None)
    detail = getattr(pg_exc, "detail", None)
    return (
        str(sqlstate) if sqlstate is not None else None,
        str(constraint) if constraint is not None else None,
        str(detail) if detail is not None else None,
    )


def _row_to_appointment(row: AppointmentRow) -> Appointment:
    return Appointment(
        id=row.id,
        confirmation_code=row.confirmation_code.strip(),
        type_id=AppointmentTypeId(row.type_id),
        resource_id=row.resource_id,
        patient_name=row.patient_name,
        patient_name_key=row.patient_name_key,
        patient_dob=row.patient_dob,
        starts_at=row.starts_at.astimezone(UTC),
        ends_at=row.ends_at.astimezone(UTC),
        status=row.status,
        version=row.version,
        created_at=row.created_at.astimezone(UTC),
        updated_at=row.updated_at.astimezone(UTC),
    )


def _row_to_interval(row: AppointmentRow) -> BookedInterval:
    return BookedInterval(
        appointment_id=row.id,
        resource_id=row.resource_id,
        starts_at=row.starts_at.astimezone(UTC),
        ends_at=row.ends_at.astimezone(UTC),
        status=row.status,
        patient_name_key=row.patient_name_key,
        patient_dob=row.patient_dob,
    )


def _row_to_idempotency(row: IdempotencyKeyRow) -> IdempotencyRecord:
    return IdempotencyRecord(
        scope=IdempotencyScope(
            caller=row.caller,
            session_ref_hash=row.session_ref_hash,
            route=row.route,
            key=row.key,
        ),
        status=row.status,
        request_hash=row.request_hash,
        lease_token=row.lease_token,
        in_progress_expires_at=(
            row.in_progress_expires_at.astimezone(UTC)
            if row.in_progress_expires_at is not None
            else None
        ),
        appointment_id=row.appointment_id,
        replaced_appointment_id=row.replaced_appointment_id,
        http_status=row.http_status,
        problem_code=ErrorCode(row.problem_code) if row.problem_code is not None else None,
        problem_detail=row.problem_detail,
        event_type=row.event_type,
        created_at=row.created_at.astimezone(UTC),
        updated_at=row.updated_at.astimezone(UTC),
        expires_at=row.expires_at.astimezone(UTC),
    )


def _map_write_integrity_error(exc: IntegrityError) -> Exception | None:
    sqlstate, constraint, _ = _extract_pg_error_info(exc)
    if sqlstate == "23505" and constraint == _CONSTRAINT_CONFIRMATION_CODE:
        return _CodeCollisionError("Confirmation code already exists.")
    if sqlstate == "23P01":
        if constraint == _CONSTRAINT_PATIENT_OVERLAP:
            return PatientConflictError(
                "The patient already has an overlapping appointment at this time."
            )
        if constraint == _CONSTRAINT_RESOURCE_OVERLAP:
            return SlotUnavailableError("The selected time slot is no longer available.")
    return None


async def _complete_idempotency_in_session(
    session: AsyncSession,
    *,
    scope: IdempotencyScope,
    lease_token: UUID,
    appointment_id: UUID,
    replaced_appointment_id: UUID | None,
    http_status: int,
    event_type: str,
    now: datetime,
) -> IdempotencyRecord:
    """Atomically finalize an active idempotency lease owned by lease_token."""
    now_utc = now.astimezone(UTC)
    row = await session.scalar(
        update(IdempotencyKeyRow)
        .where(
            IdempotencyKeyRow.caller == scope.caller,
            IdempotencyKeyRow.session_ref_hash == scope.session_ref_hash,
            IdempotencyKeyRow.route == scope.route,
            IdempotencyKeyRow.key == scope.key,
            IdempotencyKeyRow.status == IdempotencyStatus.IN_PROGRESS,
            IdempotencyKeyRow.lease_token == lease_token,
        )
        .values(
            status=IdempotencyStatus.COMPLETED,
            lease_token=None,
            in_progress_expires_at=None,
            appointment_id=appointment_id,
            replaced_appointment_id=replaced_appointment_id,
            http_status=http_status,
            problem_code=None,
            problem_detail=None,
            event_type=event_type,
            updated_at=now_utc,
        )
        .returning(IdempotencyKeyRow)
    )
    if row is None:
        raise IdempotencyLeaseLostError(
            "Idempotency lease is no longer owned by this worker; mutation aborted."
        )
    return _row_to_idempotency(row)


class SqlAlchemyAppointmentRepository:
    """Async PostgreSQL 17 implementation of AppointmentRepository."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        recent_window_days: int = 30,
    ) -> None:
        self._session_factory = session_factory
        self._recent_window_days = recent_window_days

    async def _check_conflicts_in_tx(
        self,
        session: AsyncSession,
        *,
        resource_id: UUID,
        starts_at: datetime,
        ends_at: datetime,
        patient_name_key: str,
        patient_dob: date,
        exclude_appointment_id: UUID | None = None,
    ) -> None:
        start_utc = starts_at.astimezone(UTC)
        end_utc = ends_at.astimezone(UTC)
        conditions = [
            AppointmentRow.status != AppointmentStatus.CANCELLED,
            AppointmentRow.starts_at < end_utc,
            AppointmentRow.ends_at > start_utc,
            or_(
                AppointmentRow.resource_id == resource_id,
                and_(
                    AppointmentRow.patient_name_key == patient_name_key,
                    AppointmentRow.patient_dob == patient_dob,
                ),
            ),
        ]
        if exclude_appointment_id is not None:
            conditions.append(AppointmentRow.id != exclude_appointment_id)

        rows = (await session.scalars(select(AppointmentRow).where(*conditions))).all()
        check_conflicts(
            resource_id=resource_id,
            starts_at=start_utc,
            ends_at=end_utc,
            patient_name_key=patient_name_key,
            patient_dob=patient_dob,
            existing=[_row_to_interval(row) for row in rows],
            exclude_appointment_id=exclude_appointment_id,
        )

    async def _insert_with_savepoint_retry(
        self,
        session: AsyncSession,
        appointment: Appointment,
        *,
        code_generator: CodeGenerator,
    ) -> Appointment:
        candidate = appointment
        for attempt in range(MAX_CODE_COLLISION_RETRIES):
            if attempt > 0:
                candidate = replace(candidate, confirmation_code=code_generator.generate())
            row = AppointmentRow(
                id=candidate.id,
                confirmation_code=candidate.confirmation_code,
                type_id=candidate.type_id.value,
                resource_id=candidate.resource_id,
                patient_name=candidate.patient_name,
                patient_name_key=candidate.patient_name_key,
                patient_dob=candidate.patient_dob,
                starts_at=candidate.starts_at.astimezone(UTC),
                ends_at=candidate.ends_at.astimezone(UTC),
                status=candidate.status,
                version=candidate.version,
                created_at=candidate.created_at.astimezone(UTC),
                updated_at=candidate.updated_at.astimezone(UTC),
            )
            try:
                async with session.begin_nested():
                    session.add(row)
                    await session.flush()
                return candidate
            except IntegrityError as exc:
                mapped = _map_write_integrity_error(exc)
                if isinstance(mapped, _CodeCollisionError):
                    continue
                if mapped is not None:
                    raise mapped from exc
                raise

        raise CodeCollisionExhaustedError(
            "Could not generate a unique confirmation code after multiple attempts."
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
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(AppointmentRow).where(
                        AppointmentRow.resource_id == resource_id,
                        AppointmentRow.status != AppointmentStatus.CANCELLED,
                        AppointmentRow.starts_at < end_utc,
                        AppointmentRow.ends_at > start_utc,
                    )
                )
            ).all()
            return [_row_to_interval(row) for row in rows]

    async def get_by_id(self, appointment_id: UUID) -> Appointment | None:
        """Load an appointment by UUID, or None."""
        async with self._session_factory() as session:
            row = await session.get(AppointmentRow, appointment_id)
            return _row_to_appointment(row) if row is not None else None

    async def find_by_confirmation_code(self, code: str) -> Appointment | None:
        """Find an appointment by confirmation code regardless of status or date."""
        async with self._session_factory() as session:
            row = await session.scalar(
                select(AppointmentRow).where(AppointmentRow.confirmation_code == code)
            )
            return _row_to_appointment(row) if row is not None else None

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

        upcoming_active = and_(
            AppointmentRow.starts_at > now_utc,
            AppointmentRow.status != AppointmentStatus.CANCELLED,
        )
        time_filter = (
            or_(upcoming_active, AppointmentRow.starts_at >= recent_cutoff)
            if include_recent
            else upcoming_active
        )

        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(AppointmentRow)
                    .where(
                        AppointmentRow.patient_name_key == patient_name_key,
                        AppointmentRow.patient_dob == patient_dob,
                        time_filter,
                    )
                    .order_by(AppointmentRow.starts_at.asc())
                )
            ).all()
            return [_row_to_appointment(row) for row in rows]

    async def create(
        self,
        appointment: Appointment,
        *,
        actor: str,
        code_generator: CodeGenerator,
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        """Atomically persist appointment, audit event, and optional idempotency completion."""
        async with self._session_factory() as session, session.begin():
            await self._check_conflicts_in_tx(
                session,
                resource_id=appointment.resource_id,
                starts_at=appointment.starts_at,
                ends_at=appointment.ends_at,
                patient_name_key=appointment.patient_name_key,
                patient_dob=appointment.patient_dob,
            )
            saved = await self._insert_with_savepoint_retry(
                session, appointment, code_generator=code_generator
            )
            session.add(
                AppointmentEventRow(
                    appointment_id=saved.id,
                    event_type="booked",
                    actor=actor,
                    at=saved.created_at.astimezone(UTC),
                    before_state=None,
                    after_state=appointment_audit_snapshot(saved),
                )
            )
            if idempotency_completion is not None:
                await _complete_idempotency_in_session(
                    session,
                    scope=idempotency_completion.scope,
                    lease_token=idempotency_completion.lease_token,
                    appointment_id=saved.id,
                    replaced_appointment_id=None,
                    http_status=idempotency_completion.http_status,
                    event_type=idempotency_completion.event_type,
                    now=idempotency_completion.now,
                )
            return saved

    async def update(
        self,
        appointment: Appointment,
        *,
        expected_version: int,
        event_type: str,
        actor: str,
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        """Atomically enforce version, immutable type trigger, conflicts, and idempotency."""
        async with self._session_factory() as session, session.begin():
            current_row = await session.scalar(
                select(AppointmentRow).where(AppointmentRow.id == appointment.id).with_for_update()
            )
            if current_row is None:
                raise AppointmentNotFoundError("Appointment not found.")
            current = _row_to_appointment(current_row)
            current.check_version(expected_version)

            if appointment.status is not AppointmentStatus.CANCELLED:
                await self._check_conflicts_in_tx(
                    session,
                    resource_id=appointment.resource_id,
                    starts_at=appointment.starts_at,
                    ends_at=appointment.ends_at,
                    patient_name_key=appointment.patient_name_key,
                    patient_dob=appointment.patient_dob,
                    exclude_appointment_id=appointment.id,
                )

            try:
                updated_id = await session.scalar(
                    update(AppointmentRow)
                    .where(
                        AppointmentRow.id == appointment.id,
                        AppointmentRow.version == expected_version,
                    )
                    .values(
                        type_id=appointment.type_id.value,
                        starts_at=appointment.starts_at.astimezone(UTC),
                        ends_at=appointment.ends_at.astimezone(UTC),
                        status=appointment.status,
                        version=appointment.version,
                        updated_at=appointment.updated_at.astimezone(UTC),
                    )
                    .returning(AppointmentRow.id)
                )
                await session.flush()
            except IntegrityError as exc:
                mapped = _map_write_integrity_error(exc)
                if mapped is not None:
                    raise mapped from exc
                raise
            except DBAPIError as exc:
                sqlstate, _, detail = _extract_pg_error_info(exc)
                if sqlstate == "P0001" and detail == "immutable_type_id":
                    raise TypeChangeNotAllowedError(
                        "Rescheduling must keep the same appointment type. "
                        "To change appointment types, cancel this appointment and book a new one."
                    ) from exc
                raise

            if updated_id is None:  # pragma: no cover - guarded by FOR UPDATE above
                raise PreconditionFailedError(
                    f"Expected appointment version {expected_version}, row changed concurrently."
                )

            session.add(
                AppointmentEventRow(
                    appointment_id=appointment.id,
                    event_type=event_type,
                    actor=actor,
                    at=appointment.updated_at.astimezone(UTC),
                    before_state=appointment_audit_snapshot(current),
                    after_state=appointment_audit_snapshot(appointment),
                )
            )
            if idempotency_completion is not None:
                await _complete_idempotency_in_session(
                    session,
                    scope=idempotency_completion.scope,
                    lease_token=idempotency_completion.lease_token,
                    appointment_id=appointment.id,
                    replaced_appointment_id=None,
                    http_status=idempotency_completion.http_status,
                    event_type=idempotency_completion.event_type,
                    now=idempotency_completion.now,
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
        """Atomically cancel original, insert replacement, and finalize optional idempotency."""
        async with self._session_factory() as session, session.begin():
            current_row = await session.scalar(
                select(AppointmentRow).where(AppointmentRow.id == cancelled.id).with_for_update()
            )
            if current_row is None:
                raise AppointmentNotFoundError("Appointment not found.")
            current = _row_to_appointment(current_row)
            current.check_version(expected_version)

            # Cancel original first so GiST partial index (status <> 'cancelled') frees its range
            await session.execute(
                update(AppointmentRow)
                .where(
                    AppointmentRow.id == cancelled.id,
                    AppointmentRow.version == expected_version,
                )
                .values(
                    status=AppointmentStatus.CANCELLED,
                    version=cancelled.version,
                    updated_at=cancelled.updated_at.astimezone(UTC),
                )
            )
            await session.flush()

            await self._check_conflicts_in_tx(
                session,
                resource_id=replacement.resource_id,
                starts_at=replacement.starts_at,
                ends_at=replacement.ends_at,
                patient_name_key=replacement.patient_name_key,
                patient_dob=replacement.patient_dob,
                exclude_appointment_id=cancelled.id,
            )

            saved_replacement = await self._insert_with_savepoint_retry(
                session, replacement, code_generator=code_generator
            )

            session.add(
                AppointmentEventRow(
                    appointment_id=cancelled.id,
                    event_type="cancelled",
                    actor=actor,
                    at=cancelled.updated_at.astimezone(UTC),
                    before_state=appointment_audit_snapshot(current),
                    after_state=appointment_audit_snapshot(cancelled),
                )
            )
            session.add(
                AppointmentEventRow(
                    appointment_id=saved_replacement.id,
                    event_type="booked",
                    actor=actor,
                    at=saved_replacement.created_at.astimezone(UTC),
                    before_state=None,
                    after_state=appointment_audit_snapshot(saved_replacement),
                )
            )
            if idempotency_completion is not None:
                await _complete_idempotency_in_session(
                    session,
                    scope=idempotency_completion.scope,
                    lease_token=idempotency_completion.lease_token,
                    appointment_id=saved_replacement.id,
                    replaced_appointment_id=cancelled.id,
                    http_status=idempotency_completion.http_status,
                    event_type=idempotency_completion.event_type,
                    now=idempotency_completion.now,
                )
            return cancelled, saved_replacement

    async def create_handoff(self, handoff: HandoffRecord) -> HandoffRecord:
        """Persist a staff handoff request."""
        async with self._session_factory() as session, session.begin():
            session.add(
                HandoffRequestRow(
                    id=handoff.id,
                    reason=handoff.reason,
                    conversation_ref=handoff.conversation_ref,
                    status=handoff.status,
                    created_at=handoff.created_at.astimezone(UTC),
                )
            )
        return handoff


class SqlAlchemyIdempotencyStore:
    """Async PostgreSQL 17 implementation of PII-free, lease-token-checked IdempotencyStore."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def acquire(
        self,
        *,
        scope: IdempotencyScope,
        request_hash: str,
        now: datetime,
    ) -> IdempotencyAcquireResult:
        """Atomically insert an in_progress lease with fresh lease_token, take over, or replay."""
        now_utc = now.astimezone(UTC)
        lease_until = now_utc + timedelta(seconds=IDEMPOTENCY_LEASE_SECONDS)
        expires_at = now_utc + timedelta(seconds=IDEMPOTENCY_RETENTION_SECONDS)
        new_lease_token = uuid4()

        for _ in range(2):
            async with self._session_factory() as session, session.begin():
                insert_stmt = (
                    pg_insert(IdempotencyKeyRow)
                    .values(
                        caller=scope.caller,
                        session_ref_hash=scope.session_ref_hash,
                        route=scope.route,
                        key=scope.key,
                        status=IdempotencyStatus.IN_PROGRESS,
                        lease_token=new_lease_token,
                        in_progress_expires_at=lease_until,
                        request_hash=request_hash,
                        created_at=now_utc,
                        updated_at=now_utc,
                        expires_at=expires_at,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["caller", "session_ref_hash", "route", "key"]
                    )
                    .returning(IdempotencyKeyRow)
                )
                inserted = await session.scalar(insert_stmt)
                if inserted is not None:
                    return IdempotencyAcquireResult(
                        acquired=True,
                        record=_row_to_idempotency(inserted),
                        lease_token=new_lease_token,
                    )

                existing = await session.scalar(
                    select(IdempotencyKeyRow)
                    .where(
                        IdempotencyKeyRow.caller == scope.caller,
                        IdempotencyKeyRow.session_ref_hash == scope.session_ref_hash,
                        IdempotencyKeyRow.route == scope.route,
                        IdempotencyKeyRow.key == scope.key,
                    )
                    .with_for_update()
                )
                if existing is None:  # pragma: no cover - row deleted concurrently on 5xx
                    continue

                if not hmac.compare_digest(existing.request_hash, request_hash):
                    raise IdempotencyKeyReusedError(
                        "Idempotency-Key was already used with a different request payload."
                    )

                if existing.status in (IdempotencyStatus.COMPLETED, IdempotencyStatus.FAILED):
                    return IdempotencyAcquireResult(
                        acquired=False,
                        record=_row_to_idempotency(existing),
                        lease_token=None,
                    )

                # Status is IN_PROGRESS: reject while lease is active; take over if expired
                if (
                    existing.in_progress_expires_at is not None
                    and existing.in_progress_expires_at.astimezone(UTC) > now_utc
                ):
                    raise IdempotencyInProgressError(
                        "A request with this Idempotency-Key is currently in progress."
                    )

                existing.lease_token = new_lease_token
                existing.in_progress_expires_at = lease_until
                existing.updated_at = now_utc
                existing.expires_at = expires_at
                await session.flush()
                return IdempotencyAcquireResult(
                    acquired=True,
                    record=_row_to_idempotency(existing),
                    lease_token=new_lease_token,
                )

        raise IdempotencyInProgressError(  # pragma: no cover
            "Unable to acquire idempotency lock due to concurrent retry."
        )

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
        """Mark an active lease_token completed with non-PII appointment reference metadata."""
        async with self._session_factory() as session, session.begin():
            return await _complete_idempotency_in_session(
                session,
                scope=scope,
                lease_token=lease_token,
                appointment_id=appointment_id,
                replaced_appointment_id=replaced_appointment_id,
                http_status=http_status,
                event_type=event_type,
                now=now,
            )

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
        now_utc = now.astimezone(UTC)
        async with self._session_factory() as session, session.begin():
            row = await session.scalar(
                update(IdempotencyKeyRow)
                .where(
                    IdempotencyKeyRow.caller == scope.caller,
                    IdempotencyKeyRow.session_ref_hash == scope.session_ref_hash,
                    IdempotencyKeyRow.route == scope.route,
                    IdempotencyKeyRow.key == scope.key,
                    IdempotencyKeyRow.status == IdempotencyStatus.IN_PROGRESS,
                    IdempotencyKeyRow.lease_token == lease_token,
                )
                .values(
                    status=IdempotencyStatus.FAILED,
                    lease_token=None,
                    in_progress_expires_at=None,
                    appointment_id=None,
                    replaced_appointment_id=None,
                    http_status=http_status,
                    problem_code=problem_code.value,
                    problem_detail=problem_detail,
                    event_type=None,
                    updated_at=now_utc,
                )
                .returning(IdempotencyKeyRow)
            )
            if row is None:
                raise IdempotencyLeaseLostError(
                    "Idempotency lease is no longer owned by this worker; failure not recorded."
                )
            return _row_to_idempotency(row)

    async def release_on_error(self, *, scope: IdempotencyScope, lease_token: UUID) -> None:
        """Delete an active in_progress row owned by lease_token after a 5xx/unhandled error."""
        async with self._session_factory() as session, session.begin():
            deleted = await session.scalar(
                delete(IdempotencyKeyRow)
                .where(
                    IdempotencyKeyRow.caller == scope.caller,
                    IdempotencyKeyRow.session_ref_hash == scope.session_ref_hash,
                    IdempotencyKeyRow.route == scope.route,
                    IdempotencyKeyRow.key == scope.key,
                    IdempotencyKeyRow.status == IdempotencyStatus.IN_PROGRESS,
                    IdempotencyKeyRow.lease_token == lease_token,
                )
                .returning(IdempotencyKeyRow.key)
            )
            if deleted is None:
                raise IdempotencyLeaseLostError(
                    "Idempotency lease is no longer owned by this worker; release aborted."
                )


class SqlAlchemyVerificationLockoutStore:
    """Async PostgreSQL 17 implementation of server-side VerificationLockoutStore."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        lock_timeout_ms: int = 500,
    ) -> None:
        if lock_timeout_ms <= 0:
            msg = "lock_timeout_ms must be positive."
            raise ValueError(msg)
        self._session_factory = session_factory
        self._lock_timeout_ms = lock_timeout_ms

    async def _check_locked_in_session(
        self,
        session: AsyncSession,
        *,
        target_key_hash: str,
        client_key_hash: str,
        now_utc: datetime,
    ) -> LockoutStatus:
        window_start = now_utc - timedelta(seconds=LOCKOUT_WINDOW_SECONDS)

        target_row = (
            await session.execute(
                select(
                    func.count(VerificationAttemptRow.id),
                    func.max(VerificationAttemptRow.at),
                ).where(
                    VerificationAttemptRow.target_key_hash == target_key_hash,
                    VerificationAttemptRow.success.is_(False),
                    VerificationAttemptRow.at >= window_start,
                    VerificationAttemptRow.at <= now_utc,
                )
            )
        ).one()
        client_row = (
            await session.execute(
                select(
                    func.count(VerificationAttemptRow.id),
                    func.max(VerificationAttemptRow.at),
                ).where(
                    VerificationAttemptRow.client_key_hash == client_key_hash,
                    VerificationAttemptRow.success.is_(False),
                    VerificationAttemptRow.at >= window_start,
                    VerificationAttemptRow.at <= now_utc,
                )
            )
        ).one()

        locked_until: datetime | None = None
        target_count, target_latest = int(target_row[0]), target_row[1]
        client_count, client_latest = int(client_row[0]), client_row[1]

        if target_count >= LOCKOUT_MAX_TARGET_FAILURES and target_latest is not None:
            candidate = target_latest.astimezone(UTC) + timedelta(seconds=LOCKOUT_DURATION_SECONDS)
            if candidate > now_utc:
                locked_until = candidate

        if client_count >= LOCKOUT_MAX_CLIENT_FAILURES and client_latest is not None:
            candidate = client_latest.astimezone(UTC) + timedelta(seconds=LOCKOUT_DURATION_SECONDS)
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

    async def check_locked(
        self,
        *,
        target_key_hash: str,
        client_key_hash: str,
        now: datetime,
    ) -> LockoutStatus:
        """Evaluate 1-hour sliding window: 5/hr per target hash or 20/hr per client IP hash."""
        async with self._session_factory() as session:
            return await self._check_locked_in_session(
                session,
                target_key_hash=target_key_hash,
                client_key_hash=client_key_hash,
                now_utc=now.astimezone(UTC),
            )

    async def record_attempt(
        self,
        *,
        target_key_hash: str,
        client_key_hash: str,
        success: bool,
        now: datetime,
    ) -> None:
        """Persist a hashed verification attempt (never called for expired tokens)."""
        async with self._session_factory() as session, session.begin():
            session.add(
                VerificationAttemptRow(
                    target_key_hash=target_key_hash,
                    client_key_hash=client_key_hash,
                    at=now.astimezone(UTC),
                    success=success,
                )
            )

    async def run_with_lockout(
        self,
        *,
        target_key_hash: str,
        client_key_hash: str,
        now: datetime,
        lookup: Callable[[], Awaitable[tuple[bool, _T]]],
    ) -> _T:
        """Reserve failure row in Tx A, run lookup unlocked, then mark match in Tx B."""
        now_utc = now.astimezone(UTC)

        # Short Transaction A: bounded lock wait, check lockout, reserve attempt (success=False)
        async with self._session_factory() as session, session.begin():
            await session.execute(
                select(func.set_config("lock_timeout", f"{self._lock_timeout_ms}ms", True))
            )
            try:
                # Deterministic order (domain 0 then domain 1) prevents deadlocks
                await session.execute(
                    select(func.pg_advisory_xact_lock(func.hashtextextended(target_key_hash, 0)))
                )
                await session.execute(
                    select(func.pg_advisory_xact_lock(func.hashtextextended(client_key_hash, 1)))
                )
            except DBAPIError as exc:
                sqlstate, _, _ = _extract_pg_error_info(exc)
                if sqlstate in ("55P03", "57014"):
                    raise VerificationBusyError(
                        "Verification is temporarily busy; please try again shortly.",
                        retry_after_seconds=1,
                    ) from exc
                raise

            status = await self._check_locked_in_session(
                session,
                target_key_hash=target_key_hash,
                client_key_hash=client_key_hash,
                now_utc=now_utc,
            )
            if status.locked:
                raise VerificationLockedError(
                    "Too many failed verification attempts. Please try again later.",
                    retry_after_seconds=status.retry_after_seconds,
                )

            attempt = VerificationAttemptRow(
                target_key_hash=target_key_hash,
                client_key_hash=client_key_hash,
                at=now_utc,
                success=False,
            )
            session.add(attempt)
            await session.flush()
            attempt_id = attempt.id

        # Lookup runs with NO lockout transaction or pooled connection held.
        # On unexpected fault/cancellation, delete the reserved row so outages never lock out users.
        try:
            matched, result = await lookup()

            # Short Transaction B: promote reserved attempt row to success=True on match
            if matched:
                async with self._session_factory() as session, session.begin():
                    await session.execute(
                        update(VerificationAttemptRow)
                        .where(VerificationAttemptRow.id == attempt_id)
                        .values(success=True)
                    )
        except BaseException:
            try:
                async with self._session_factory() as session, session.begin():
                    await session.execute(
                        delete(VerificationAttemptRow).where(
                            VerificationAttemptRow.id == attempt_id
                        )
                    )
            except Exception:  # pragma: no cover - best-effort cleanup during fault
                _logger.warning(
                    "verification_attempt_cleanup_failed",
                    attempt_id=attempt_id,
                )
            raise

        return result
