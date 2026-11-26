"""Dependency container, wiring factories, FastAPI dependencies, and DTO mappers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import Depends, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from riverbend_contracts import (
    AppointmentSlot,
    AppointmentSummary,
    AvailabilityResponse,
    DayAvailabilitySummary,
    HandoffResponse,
    InsuranceCheckResponse,
)
from scheduling_api.adapters.catalog.seed_catalog import SeedFileClinicCatalog
from scheduling_api.adapters.clock import FixedClock, SystemClock
from scheduling_api.adapters.code_generator import CrockfordCodeGenerator
from scheduling_api.adapters.http.auth import (
    CallerContext,
    GatewayAuthService,
    IdTokenVerifier,
)
from scheduling_api.adapters.id_generator import Uuid7IdGenerator
from scheduling_api.adapters.persistence.engine import (
    DatabaseConfig,
    DatabaseEngineHandle,
    create_database_engine,
)
from scheduling_api.adapters.persistence.in_memory import (
    InMemoryAppointmentRepository,
    InMemoryIdempotencyStore,
    InMemoryVerificationLockoutStore,
)
from scheduling_api.adapters.persistence.repository import (
    SqlAlchemyAppointmentRepository,
    SqlAlchemyIdempotencyStore,
    SqlAlchemyVerificationLockoutStore,
)
from scheduling_api.application.use_cases import (
    BookAppointment,
    CancelAppointment,
    CheckInsurance,
    ConfirmAppointment,
    CreateHandoff,
    FindAvailability,
    GetAppointment,
    GetClinicInfo,
    HandoffCreationResult,
    ReplaceAppointment,
    RescheduleAppointment,
    SearchAppointments,
)
from scheduling_api.config import SchedulingApiSettings
from scheduling_api.domain.hashing import DomainSeparatedHasher
from scheduling_api.domain.models import Appointment, AvailabilityPage, InsuranceMatch
from scheduling_api.domain.tokens import AppointmentTokenSigner, SlotTokenSigner
from scheduling_api.ports.catalog import ClinicCatalog
from scheduling_api.ports.clock import Clock
from scheduling_api.ports.code_generator import CodeGenerator
from scheduling_api.ports.id_generator import IdGenerator
from scheduling_api.ports.idempotency import IdempotencyStore
from scheduling_api.ports.lockout import VerificationLockoutStore
from scheduling_api.ports.repository import AppointmentRepository


@dataclass(slots=True)
class AppContainer:
    """Wired application container held on FastAPI app.state."""

    settings: SchedulingApiSettings
    catalog: ClinicCatalog
    clock: Clock
    repo: AppointmentRepository
    idempotency_store: IdempotencyStore
    lockout_store: VerificationLockoutStore
    hasher: DomainSeparatedHasher
    slot_signer: SlotTokenSigner
    appointment_signer: AppointmentTokenSigner
    code_generator: CodeGenerator
    id_generator: IdGenerator
    auth_service: GatewayAuthService
    health_check: Callable[[], Awaitable[bool]]
    find_availability: FindAvailability
    book_appointment: BookAppointment
    get_appointment: GetAppointment
    search_appointments: SearchAppointments
    reschedule_appointment: RescheduleAppointment
    cancel_appointment: CancelAppointment
    confirm_appointment: ConfirmAppointment
    replace_appointment: ReplaceAppointment
    check_insurance: CheckInsurance
    get_clinic_info: GetClinicInfo
    create_handoff: CreateHandoff
    db_handle: DatabaseEngineHandle | None = None

    async def close(self) -> None:
        """Dispose database engine and Cloud SQL connector resources if owned."""
        if self.db_handle is not None:
            await self.db_handle.dispose()


def _resolve_clock(settings: SchedulingApiSettings, override_clock: Clock | None) -> Clock:
    if override_clock is not None:
        return override_clock
    override_dt = settings.parsed_clock_override()
    if override_dt is not None:
        return FixedClock(override_dt)
    return SystemClock()


def _wire_container(
    *,
    settings: SchedulingApiSettings,
    catalog: ClinicCatalog,
    clock: Clock,
    repo: AppointmentRepository,
    idempotency_store: IdempotencyStore,
    lockout_store: VerificationLockoutStore,
    health_check: Callable[[], Awaitable[bool]],
    code_generator: CodeGenerator | None = None,
    id_generator: IdGenerator | None = None,
    id_token_verifier: IdTokenVerifier | None = None,
    db_handle: DatabaseEngineHandle | None = None,
) -> AppContainer:
    slot_signer = SlotTokenSigner(settings.slot_token_hmac_key.get_secret_value().encode("utf-8"))
    appointment_signer = AppointmentTokenSigner(
        settings.appointment_token_hmac_key.get_secret_value().encode("utf-8")
    )
    hasher = DomainSeparatedHasher(settings.hash_hmac_key.get_secret_value().encode("utf-8"))
    code_gen = code_generator or CrockfordCodeGenerator()
    id_gen = id_generator or Uuid7IdGenerator()
    auth_service = GatewayAuthService(
        settings=settings,
        hasher=hasher,
        id_token_verifier=id_token_verifier,
    )

    return AppContainer(
        settings=settings,
        catalog=catalog,
        clock=clock,
        repo=repo,
        idempotency_store=idempotency_store,
        lockout_store=lockout_store,
        hasher=hasher,
        slot_signer=slot_signer,
        appointment_signer=appointment_signer,
        code_generator=code_gen,
        id_generator=id_gen,
        auth_service=auth_service,
        health_check=health_check,
        find_availability=FindAvailability(
            repo=repo,
            catalog=catalog,
            clock=clock,
            slot_signer=slot_signer,
            appointment_signer=appointment_signer,
        ),
        book_appointment=BookAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            id_generator=id_gen,
            code_generator=code_gen,
            slot_signer=slot_signer,
            appointment_signer=appointment_signer,
        ),
        get_appointment=GetAppointment(
            repo=repo,
            clock=clock,
            appointment_signer=appointment_signer,
        ),
        search_appointments=SearchAppointments(
            repo=repo,
            clock=clock,
            appointment_signer=appointment_signer,
            lockout_store=lockout_store,
            hasher=hasher,
        ),
        reschedule_appointment=RescheduleAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            slot_signer=slot_signer,
            appointment_signer=appointment_signer,
        ),
        cancel_appointment=CancelAppointment(
            repo=repo,
            clock=clock,
            appointment_signer=appointment_signer,
        ),
        confirm_appointment=ConfirmAppointment(
            repo=repo,
            clock=clock,
            appointment_signer=appointment_signer,
        ),
        replace_appointment=ReplaceAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            id_generator=id_gen,
            code_generator=code_gen,
            slot_signer=slot_signer,
            appointment_signer=appointment_signer,
        ),
        check_insurance=CheckInsurance(catalog=catalog),
        get_clinic_info=GetClinicInfo(catalog=catalog),
        create_handoff=CreateHandoff(
            repo=repo,
            catalog=catalog,
            clock=clock,
            id_generator=id_gen,
        ),
        db_handle=db_handle,
    )


def build_in_memory_container(
    *,
    settings: SchedulingApiSettings,
    clock: Clock | None = None,
    code_generator: CodeGenerator | None = None,
    id_generator: IdGenerator | None = None,
    id_token_verifier: IdTokenVerifier | None = None,
    health_check: Callable[[], Awaitable[bool]] | None = None,
) -> AppContainer:
    """Build an in-memory AppContainer for Layer 2 component tests, contract tests, and evals."""
    catalog = SeedFileClinicCatalog.from_file(
        settings.seed_data_path,
        min_lead_minutes=settings.min_lead_minutes,
        max_horizon_days=settings.max_booking_horizon_days,
    )
    idempotency_store = InMemoryIdempotencyStore()
    repo = InMemoryAppointmentRepository(idempotency_store=idempotency_store)
    lockout_store = InMemoryVerificationLockoutStore()

    async def _default_health() -> bool:
        return True

    return _wire_container(
        settings=settings,
        catalog=catalog,
        clock=_resolve_clock(settings, clock),
        repo=repo,
        idempotency_store=idempotency_store,
        lockout_store=lockout_store,
        health_check=health_check or _default_health,
        code_generator=code_generator,
        id_generator=id_generator,
        id_token_verifier=id_token_verifier,
    )


async def build_postgres_container(
    *,
    settings: SchedulingApiSettings,
    clock: Clock | None = None,
) -> AppContainer:
    """Build a PostgreSQL 17-backed AppContainer (Cloud SQL IAM auth or local DATABASE_URL)."""
    catalog = SeedFileClinicCatalog.from_file(
        settings.seed_data_path,
        min_lead_minutes=settings.min_lead_minutes,
        max_horizon_days=settings.max_booking_horizon_days,
    )
    db_config = DatabaseConfig(
        database_url=settings.database_url,
        cloud_sql_instance=settings.cloud_sql_instance,
        db_iam_user=settings.db_iam_user,
        db_name=settings.scheduling_db_name,
        statement_timeout_ms=settings.db_statement_timeout_ms,
    )
    db_handle = await create_database_engine(db_config)
    session_factory = async_sessionmaker(
        db_handle.engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async def _db_health() -> bool:
        try:
            async with db_handle.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    return _wire_container(
        settings=settings,
        catalog=catalog,
        clock=_resolve_clock(settings, clock),
        repo=SqlAlchemyAppointmentRepository(session_factory),
        idempotency_store=SqlAlchemyIdempotencyStore(session_factory),
        lockout_store=SqlAlchemyVerificationLockoutStore(session_factory),
        health_check=_db_health,
        db_handle=db_handle,
    )


def get_container(request: Request) -> AppContainer:
    """FastAPI dependency returning the wired AppContainer from app.state."""
    container: AppContainer = request.app.state.container
    return container


async def get_caller_context(
    request: Request,
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> CallerContext:
    """Authenticate caller and extract trusted or peer-derived HMAC scoping headers."""
    caller = await container.auth_service.authenticate(request)
    request.state.session_ref_hash = caller.session_ref_hash
    return caller


def to_appointment_summary(
    appointment: Appointment,
    *,
    catalog: ClinicCatalog,
    clock: Clock,
) -> AppointmentSummary:
    """Convert a domain Appointment to a clinic-timezone AppointmentSummary DTO."""
    schedule = catalog.get_schedule()
    tz = schedule.time_zone
    type_spec = catalog.get_appointment_type(appointment.type_id)
    now = clock.now()
    return AppointmentSummary(
        id=appointment.id,
        confirmation_code=appointment.confirmation_code,
        type_id=appointment.type_id,
        type_name=type_spec.name,
        duration_minutes=type_spec.duration_minutes,
        starts_at=appointment.starts_at.astimezone(tz),
        ends_at=appointment.ends_at.astimezone(tz),
        status=appointment.status,
        is_past=appointment.is_past(now),
        version=appointment.version,
    )


def to_availability_response(page: AvailabilityPage) -> AvailabilityResponse:
    """Convert a domain AvailabilityPage to an AvailabilityResponse DTO."""
    return AvailabilityResponse(
        type_id=page.type_id,
        time_zone=page.time_zone,
        days=[
            DayAvailabilitySummary(
                date=day.local_date,
                open_slots=day.open_slots,
                first_start=day.first_start,
                last_start=day.last_start,
            )
            for day in page.days
        ],
        slots=[
            AppointmentSlot(
                slot_id=slot.slot_id,
                type_id=slot.type_id,
                starts_at=slot.starts_at,
                ends_at=slot.ends_at,
                duration_minutes=slot.duration_minutes,
                display_label=slot.display_label,
            )
            for slot in page.slots
        ],
        next_cursor=page.next_cursor,
    )


def to_insurance_response(match: InsuranceMatch) -> InsuranceCheckResponse:
    """Convert a domain InsuranceMatch to an InsuranceCheckResponse DTO."""
    return InsuranceCheckResponse(
        status=match.status,
        query=match.query,
        matched_plan=match.matched_plan,
        candidates=list(match.candidates),
        notes=match.notes,
    )


def to_handoff_response(result: HandoffCreationResult) -> HandoffResponse:
    """Convert a HandoffCreationResult to a HandoffResponse DTO."""
    return HandoffResponse(
        id=result.record.id,
        reason=result.record.reason,
        status=result.record.status,
        created_at=result.record.created_at,
        clinic_phone=result.clinic_phone,
        office_hours_summary=result.office_hours_summary,
    )
