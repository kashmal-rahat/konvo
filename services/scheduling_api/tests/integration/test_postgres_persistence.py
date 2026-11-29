"""Layer 3 Testcontainers PostgreSQL 17 integration tests for M3 persistence."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from riverbend_contracts import AppointmentStatus, AppointmentTypeId, ErrorCode, HandoffStatus
from scheduling_api.adapters.catalog.seed_catalog import SeedFileClinicCatalog
from scheduling_api.adapters.clock import FixedClock
from scheduling_api.adapters.code_generator import CrockfordCodeGenerator
from scheduling_api.adapters.id_generator import Uuid7IdGenerator
from scheduling_api.adapters.persistence.engine import DatabaseConfig, create_database_engine
from scheduling_api.adapters.persistence.repository import (
    SqlAlchemyAppointmentRepository,
    SqlAlchemyIdempotencyStore,
    SqlAlchemyVerificationLockoutStore,
)
from scheduling_api.application.use_cases import (
    BookAppointment,
    CancelAppointment,
    ConfirmAppointment,
    CreateHandoff,
    FindAvailability,
    GetAppointment,
    ReplaceAppointment,
    RescheduleAppointment,
    SearchAppointments,
)
from scheduling_api.domain.errors import (
    CodeCollisionExhaustedError,
    IdempotencyInProgressError,
    IdempotencyKeyReusedError,
    IdempotencyLeaseLostError,
    PatientConflictError,
    PreconditionFailedError,
    SlotUnavailableError,
    TypeChangeNotAllowedError,
    VerificationBusyError,
    VerificationExpiredError,
    VerificationLockedError,
)
from scheduling_api.domain.hashing import DomainSeparatedHasher
from scheduling_api.domain.models import (
    DEFAULT_RESOURCE_ID,
    DEFAULT_RESOURCE_NAME,
    IDEMPOTENCY_LEASE_SECONDS,
    LOCKOUT_DURATION_SECONDS,
    LOCKOUT_MAX_CLIENT_FAILURES,
    LOCKOUT_MAX_TARGET_FAILURES,
    LOCKOUT_WINDOW_SECONDS,
    Appointment,
    IdempotencyCompletion,
    IdempotencyScope,
    IdempotencyStatus,
)
from scheduling_api.domain.tokens import AppointmentTokenSigner, SlotTokenSigner

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")

# Short real lease used to prove lease expiry without faking time (F-05). 1.5 s leaves margin
# for the "still in progress" checks under heavy CPU load (one unreproduced CI-style failure).
TEST_LEASE_SECONDS = 1.5


class _SequenceCodeGenerator:
    """Deterministic CodeGenerator for proving SAVEPOINT retry on confirmation_code collisions."""

    def __init__(self, codes: list[str]) -> None:
        self._codes = list(codes)
        self.calls = 0

    def generate(self) -> str:
        code = self._codes[self.calls]
        self.calls += 1
        return code


@pytest.fixture
def catalog() -> SeedFileClinicCatalog:
    return SeedFileClinicCatalog.from_file(SEED_PATH)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))


@pytest.fixture
def slot_signer() -> SlotTokenSigner:
    return SlotTokenSigner(b"integration-slot-key-32-bytes!!!!")


@pytest.fixture
def appt_signer() -> AppointmentTokenSigner:
    return AppointmentTokenSigner(b"integration-appt-key-32-bytes!!!!")


@pytest.fixture
def hasher() -> DomainSeparatedHasher:
    return DomainSeparatedHasher(b"integration-hash-hmac-key-32bytes")


@pytest.mark.integration
async def test_alembic_upgrade_check_downgrade_round_trip(
    alembic_config: Config, db_engine: AsyncEngine
) -> None:
    """Migrations upgrade, pass alembic check (zero drift), downgrade cleanly, and re-upgrade."""
    # Verify zero ORM/migration drift via alembic check
    await asyncio.to_thread(command.check, alembic_config)

    # Verify seeded state after initial upgrade
    async with db_engine.connect() as conn:
        ext: object = await conn.scalar(
            text("SELECT extname FROM pg_extension WHERE extname = 'btree_gist'")
        )
        assert ext == "btree_gist"

        types = (
            await conn.execute(
                text("SELECT id, name, duration_minutes FROM appointment_types ORDER BY id")
            )
        ).all()
        assert len(types) == 4
        assert {row[0]: row[2] for row in types} == {
            "annual-physical": 45,
            "follow-up": 30,
            "lab-work": 15,
            "new-patient": 60,
        }

        resources = (await conn.execute(text("SELECT id, name FROM resources"))).all()
        assert [(row[0], row[1]) for row in resources] == [
            (DEFAULT_RESOURCE_ID, DEFAULT_RESOURCE_NAME)
        ]

    # Downgrade to base and verify all schema objects and trigger functions are gone
    await asyncio.to_thread(command.downgrade, alembic_config, "base")
    async with db_engine.connect() as conn:
        tables: list[object] = list(
            (
                await conn.scalars(
                    text(
                        "SELECT tablename FROM pg_tables "
                        "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                    )
                )
            ).all()
        )
        assert tables == []

        funcs: list[object] = list(
            (
                await conn.scalars(
                    text(
                        "SELECT proname FROM pg_proc "
                        "WHERE proname IN "
                        "('prevent_appointment_type_change', 'prevent_appointment_event_mutation')"
                    )
                )
            ).all()
        )
        assert funcs == []

    # Upgrade back to head cleanly and confirm zero drift again
    await asyncio.to_thread(command.upgrade, alembic_config, "head")
    await asyncio.to_thread(command.check, alembic_config)
    async with db_engine.connect() as conn:
        res_count: object = await conn.scalar(text("SELECT count(*) FROM resources"))
        type_count: object = await conn.scalar(text("SELECT count(*) FROM appointment_types"))
        assert res_count == 1
        assert type_count == 4


@pytest.mark.integration
async def test_parallel_booking_race_allows_exactly_one_winner(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    db_engine: AsyncEngine,
) -> None:
    """N-way parallel booking race on one slot produces 1 success and N-1 slot_unavailable."""
    repo = SqlAlchemyAppointmentRepository(session_factory)
    avail = await FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
    )
    target_slot = avail.slots[0]

    parallelism = 12
    barrier = asyncio.Barrier(parallelism)

    async def attempt_book(idx: int) -> str:
        uc = BookAppointment(
            repo=SqlAlchemyAppointmentRepository(session_factory),
            catalog=catalog,
            clock=clock,
            id_generator=Uuid7IdGenerator(),
            code_generator=CrockfordCodeGenerator(),
            slot_signer=slot_signer,
            appointment_signer=appt_signer,
        )
        await barrier.wait()
        try:
            await uc.execute(
                slot_id=target_slot.slot_id,
                patient_name=f"Patient {idx}",
                patient_dob=date(1980 + (idx % 20), 1, 1 + idx),
            )
            return "booked"
        except SlotUnavailableError as exc:
            return exc.code.value

    outcomes = await asyncio.gather(*(attempt_book(i) for i in range(parallelism)))
    assert outcomes.count("booked") == 1
    assert outcomes.count(ErrorCode.SLOT_UNAVAILABLE.value) == parallelism - 1

    async with db_engine.connect() as conn:
        row_count: object = await conn.scalar(text("SELECT count(*) FROM appointments"))
        event_count: object = await conn.scalar(text("SELECT count(*) FROM appointment_events"))
        assert row_count == 1
        assert event_count == 1


@pytest.mark.integration
async def test_gist_constraints_enforced_when_app_precheck_bypassed(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bypassing _check_conflicts_in_tx proves Postgres GiST mappings on create and update."""
    second_resource_id = UUID("01930000-0000-7000-8000-000000000002")
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO resources (id, name) VALUES (:id, 'Clinic Room 2') "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {"id": second_resource_id},
        )

    async def _noop_precheck(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(SqlAlchemyAppointmentRepository, "_check_conflicts_in_tx", _noop_precheck)

    repo = SqlAlchemyAppointmentRepository(session_factory)
    avail = await FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        limit=10,
    )
    slot_0 = avail.slots[0]
    slot_1 = avail.slots[1]

    alice = await BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        slot_id=slot_0.slot_id,
        patient_name="Alice Smith",
        patient_dob=date(1990, 5, 14),
    )

    # 1. Resource overlap on create -> Postgres 23P01 maps to SlotUnavailableError, 0 retries!
    gen_once = _SequenceCodeGenerator(["CCCCCCCC", "DDDDDDDD"])
    with pytest.raises(SlotUnavailableError) as slot_exc:
        await BookAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            id_generator=Uuid7IdGenerator(),
            code_generator=gen_once,
            slot_signer=slot_signer,
            appointment_signer=appt_signer,
        ).execute(
            slot_id=slot_0.slot_id,
            patient_name="Bob Jones",
            patient_dob=date(1985, 2, 2),
        )
    assert slot_exc.value.code is ErrorCode.SLOT_UNAVAILABLE
    assert gen_once.calls == 1

    # 2. Same patient overlapping on a DIFFERENT resource -> 23P01 maps to PatientConflictError!
    gen_patient = _SequenceCodeGenerator(["EEEEEEEE", "FFFFFFFF"])
    with pytest.raises(PatientConflictError) as pat_exc:
        await BookAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            id_generator=Uuid7IdGenerator(),
            code_generator=gen_patient,
            slot_signer=slot_signer,
            appointment_signer=appt_signer,
            resource_id=second_resource_id,
        ).execute(
            slot_id=slot_0.slot_id,
            patient_name="alice smith",
            patient_dob=date(1990, 5, 14),
        )
    assert pat_exc.value.code is ErrorCode.PATIENT_CONFLICT
    assert gen_patient.calls == 1

    # 3. Reschedule (update) into an occupied slot -> Postgres 23P01 maps to SlotUnavailableError!
    bob = await BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        slot_id=slot_1.slot_id,
        patient_name="Bob Jones",
        patient_dob=date(1985, 2, 2),
    )
    occupied_slot = slot_signer.sign(
        type_id=AppointmentTypeId.FOLLOW_UP,
        starts_at=alice.appointment.starts_at,
        now=clock.now(),
        for_appointment_id=bob.appointment.id,
    )
    with pytest.raises(SlotUnavailableError) as upd_exc:
        await RescheduleAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            slot_signer=slot_signer,
            appointment_signer=appt_signer,
        ).execute(
            appointment_id=bob.appointment.id,
            slot_id=occupied_slot,
            verification_token=bob.verification_token,
            expected_version=1,
        )
    assert upd_exc.value.code is ErrorCode.SLOT_UNAVAILABLE

    # Clean up extra test resource
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM resources WHERE id = :id"), {"id": second_resource_id})


@pytest.mark.integration
async def test_db_level_exclusion_immutable_type_and_append_only_audit_triggers(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    db_engine: AsyncEngine,
) -> None:
    """Postgres rejects overlapping inserts, bad ranges, type_id updates, and audit mutations."""
    repo = SqlAlchemyAppointmentRepository(session_factory)
    avail = await FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
    )
    booked = await BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        slot_id=avail.slots[0].slot_id,
        patient_name="Alice Smith",
        patient_dob=date(1990, 5, 14),
    )
    appt = booked.appointment

    # 1. Bypass app logic: raw SQL overlapping INSERT hits GiST exclusion constraint
    with pytest.raises(IntegrityError) as excl_exc:
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO appointments "
                    "(id, confirmation_code, type_id, resource_id, patient_name, patient_name_key, "
                    "patient_dob, starts_at, ends_at, status, version, created_at, updated_at) "
                    "VALUES (:id, '23456789', 'lab-work', :res_id, 'Bob', 'bob', '1985-01-01', "
                    ":starts_at, :ends_at, 'booked', 1, :now, :now)"
                ),
                {
                    "id": UUID("01930000-0000-7000-8000-000000000501"),
                    "res_id": DEFAULT_RESOURCE_ID,
                    "starts_at": appt.starts_at + timedelta(minutes=15),
                    "ends_at": appt.starts_at + timedelta(minutes=30),
                    "now": clock.now().astimezone(UTC),
                },
            )
    assert "excl_appointments_resource_overlap" in str(excl_exc.value)

    # 2. Bypass app logic: raw SQL CHECK (ends_at > starts_at)
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO appointments "
                    "(id, confirmation_code, type_id, resource_id, patient_name, patient_name_key, "
                    "patient_dob, starts_at, ends_at, status, version, created_at, updated_at) "
                    "VALUES (:id, '3456789A', 'lab-work', :res_id, 'Bob', 'bob', '1985-01-01', "
                    ":starts_at, :starts_at, 'booked', 1, :now, :now)"
                ),
                {
                    "id": UUID("01930000-0000-7000-8000-000000000502"),
                    "res_id": DEFAULT_RESOURCE_ID,
                    "starts_at": appt.ends_at + timedelta(hours=1),
                    "now": clock.now().astimezone(UTC),
                },
            )

    # 3. Bypass app logic: raw SQL UPDATE type_id hits BEFORE UPDATE trigger
    with pytest.raises(DBAPIError) as trig_exc:
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE appointments SET type_id = 'annual-physical' WHERE id = :id"),
                {"id": appt.id},
            )
    assert "immutable" in str(trig_exc.value).lower()

    # 4. Repository update with changed type_id maps to TypeChangeNotAllowedError
    from dataclasses import replace as dc_replace

    mutated = dc_replace(appt, type_id=AppointmentTypeId.ANNUAL_PHYSICAL, version=2)
    with pytest.raises(TypeChangeNotAllowedError):
        await repo.update(mutated, expected_version=1, event_type="rescheduled", actor="test")

    # 5. Append-only appointment_events triggers reject raw SQL UPDATE, DELETE, and TRUNCATE
    with pytest.raises(DBAPIError) as upd_audit_exc:
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE appointment_events SET event_type = 'tampered' "
                    "WHERE appointment_id = :id"
                ),
                {"id": appt.id},
            )
    assert "append-only" in str(upd_audit_exc.value).lower()

    with pytest.raises(DBAPIError) as del_audit_exc:
        async with db_engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM appointment_events WHERE appointment_id = :id"),
                {"id": appt.id},
            )
    assert "append-only" in str(del_audit_exc.value).lower()

    with pytest.raises(DBAPIError) as trunc_audit_exc:
        async with db_engine.begin() as conn:
            await conn.execute(text("TRUNCATE TABLE appointment_events"))
    assert "append-only" in str(trunc_audit_exc.value).lower()


@pytest.mark.integration
async def test_atomic_replace_overlapping_original_and_rollback_on_conflict(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    db_engine: AsyncEngine,
) -> None:
    """Atomic :replace frees original slot for overlap and rolls back completely on conflict."""
    repo = SqlAlchemyAppointmentRepository(session_factory)
    find_avail = FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    book = BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    replace_uc = ReplaceAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )

    avail = await find_avail.execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        limit=20,
    )
    slot_1000 = next(s for s in avail.slots if s.starts_at.hour == 10 and s.starts_at.minute == 0)
    slot_1030 = next(s for s in avail.slots if s.starts_at.hour == 10 and s.starts_at.minute == 30)

    alice = await book.execute(
        slot_id=slot_1000.slot_id, patient_name="Alice Smith", patient_dob=date(1990, 5, 14)
    )
    await book.execute(
        slot_id=slot_1030.slot_id, patient_name="Bob Jones", patient_dob=date(1985, 2, 2)
    )

    # Replacing Alice's 10:00 (30m) with 45m Annual Physical at 10:00 collides with Bob at 10:30
    conflicting_slot = slot_signer.sign(
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        starts_at=slot_1000.starts_at,
        now=clock.now(),
        for_appointment_id=alice.appointment.id,
    )
    with pytest.raises(SlotUnavailableError):
        await replace_uc.execute(
            appointment_id=alice.appointment.id,
            slot_id=conflicting_slot,
            verification_token=alice.verification_token,
            expected_version=1,
        )

    # Verify complete rollback: Alice is still booked at version 1, only 2 appointments exist
    still_alice = await repo.get_by_id(alice.appointment.id)
    assert still_alice is not None
    assert still_alice.status is AppointmentStatus.BOOKED
    assert still_alice.version == 1

    # Replacing Alice's 10:00 (30m) with 15m Lab Work at 10:00 overlaps freed slot and succeeds!
    scoped_lab = await find_avail.execute(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        for_appointment_id=alice.appointment.id,
        verification_token=alice.verification_token,
        limit=20,
    )
    lab_1000 = next(
        s for s in scoped_lab.slots if s.starts_at.hour == 10 and s.starts_at.minute == 0
    )
    replaced = await replace_uc.execute(
        appointment_id=alice.appointment.id,
        slot_id=lab_1000.slot_id,
        verification_token=alice.verification_token,
        expected_version=1,
    )
    assert replaced.cancelled_appointment.status is AppointmentStatus.CANCELLED
    assert replaced.cancelled_appointment.version == 2
    assert replaced.new_appointment.type_id is AppointmentTypeId.LAB_WORK
    assert replaced.new_appointment.starts_at == alice.appointment.starts_at
    assert replaced.new_appointment.confirmation_code != alice.appointment.confirmation_code

    # Audit events contain zero PII
    async with db_engine.connect() as conn:
        events = (
            await conn.execute(
                text(
                    "SELECT event_type, before_state::text, after_state::text "
                    "FROM appointment_events ORDER BY id"
                )
            )
        ).all()
        assert len(events) == 4
        for _, before_txt, after_txt in events:
            combined = f"{before_txt or ''} {after_txt}"
            assert "Alice" not in combined
            assert "Bob" not in combined
            assert "1990-05-14" not in combined


@pytest.mark.integration
async def test_confirmation_code_savepoint_collision_retry_and_no_retry_on_gist_conflict(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
) -> None:
    """Unique code collisions retry up to 5x via SAVEPOINT; GiST conflicts are never retried."""
    repo = SqlAlchemyAppointmentRepository(session_factory)
    avail = await FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        limit=10,
    )

    first = await BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=_SequenceCodeGenerator(["AAAAAAAA"]),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        slot_id=avail.slots[0].slot_id,
        patient_name="First Patient",
        patient_dob=date(1990, 1, 1),
    )
    assert first.appointment.confirmation_code == "AAAAAAAA"

    # Collide twice on confirmation_code, succeed on 3rd inside SAVEPOINT
    gen_retry = _SequenceCodeGenerator(["AAAAAAAA", "AAAAAAAA", "BBBBBBBB"])
    second = await BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=gen_retry,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        slot_id=avail.slots[1].slot_id,
        patient_name="Second Patient",
        patient_dob=date(1991, 2, 2),
    )
    assert second.appointment.confirmation_code == "BBBBBBBB"
    assert gen_retry.calls == 3

    # GiST slot conflict MUST NOT retry code generation!
    gen_conflict = _SequenceCodeGenerator(["CCCCCCCC", "DDDDDDDD"])
    with pytest.raises(SlotUnavailableError):
        await BookAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            id_generator=Uuid7IdGenerator(),
            code_generator=gen_conflict,
            slot_signer=slot_signer,
            appointment_signer=appt_signer,
        ).execute(
            slot_id=avail.slots[0].slot_id,
            patient_name="Conflict Patient",
            patient_dob=date(1992, 3, 3),
        )
    assert gen_conflict.calls == 1

    # Exhaust 5 collisions on Book -> CodeCollisionExhaustedError
    with pytest.raises(CodeCollisionExhaustedError):
        await BookAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            id_generator=Uuid7IdGenerator(),
            code_generator=_SequenceCodeGenerator(["AAAAAAAA"] * 5),
            slot_signer=slot_signer,
            appointment_signer=appt_signer,
        ).execute(
            slot_id=avail.slots[2].slot_id,
            patient_name="Exhausted Patient",
            patient_dob=date(1993, 4, 4),
        )

    # Replace retries confirmation_code inside SAVEPOINT after cancelling original in same tx
    gen_replace = _SequenceCodeGenerator(["AAAAAAAA", "BBBBBBBB", "EEEEEEEE"])
    replaced = await ReplaceAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=gen_replace,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        appointment_id=second.appointment.id,
        slot_id=avail.slots[2].slot_id,
        verification_token=second.verification_token,
        expected_version=1,
    )
    assert replaced.new_appointment.confirmation_code == "EEEEEEEE"
    assert gen_replace.calls == 3

    # Replace exhausting 5 collisions rolls back the cancel so original stays booked
    with pytest.raises(CodeCollisionExhaustedError):
        await ReplaceAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            id_generator=Uuid7IdGenerator(),
            code_generator=_SequenceCodeGenerator(["AAAAAAAA"] * 5),
            slot_signer=slot_signer,
            appointment_signer=appt_signer,
        ).execute(
            appointment_id=first.appointment.id,
            slot_id=avail.slots[3].slot_id,
            verification_token=first.verification_token,
            expected_version=1,
        )
    still_first = await repo.get_by_id(first.appointment.id)
    assert still_first is not None
    assert still_first.status is AppointmentStatus.BOOKED
    assert still_first.version == 1


@pytest.mark.integration
async def test_optimistic_concurrency_if_match_lost_update_and_queries(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    hasher: DomainSeparatedHasher,
) -> None:
    """If-Match version enforcement prevents lost updates; search and handoffs persist cleanly."""
    repo = SqlAlchemyAppointmentRepository(session_factory)
    lockout = SqlAlchemyVerificationLockoutStore(session_factory)
    client_ip_hash = hasher.hash_client_ip_prefix("198.51.100.0/24")

    find_avail = FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    avail = await find_avail.execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        limit=10,
    )
    booked = await BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        slot_id=avail.slots[0].slot_id,
        patient_name="José García",
        patient_dob=date(1988, 3, 21),
    )

    # Concurrent Confirm vs Cancel with same expected_version=1 -> 1 succeeds, 1 gets 412
    barrier = asyncio.Barrier(2)

    async def run_confirm() -> str:
        await barrier.wait()
        try:
            await ConfirmAppointment(
                repo=SqlAlchemyAppointmentRepository(session_factory),
                clock=clock,
                appointment_signer=appt_signer,
            ).execute(
                appointment_id=booked.appointment.id,
                verification_token=booked.verification_token,
                expected_version=1,
            )
            return "confirmed"
        except PreconditionFailedError:
            return "precondition_failed"

    async def run_cancel() -> str:
        await barrier.wait()
        try:
            await CancelAppointment(
                repo=SqlAlchemyAppointmentRepository(session_factory),
                clock=clock,
                appointment_signer=appt_signer,
            ).execute(
                appointment_id=booked.appointment.id,
                verification_token=booked.verification_token,
                expected_version=1,
            )
            return "cancelled"
        except PreconditionFailedError:
            return "precondition_failed"

    results = await asyncio.gather(run_confirm(), run_cancel())
    assert "precondition_failed" in results
    assert len([r for r in results if r != "precondition_failed"]) == 1

    # Reschedule if confirmed, or book fresh to verify reschedule + search + handoff
    current = await repo.get_by_id(booked.appointment.id)
    assert current is not None
    if current.status is AppointmentStatus.CONFIRMED:
        rescheduled = await RescheduleAppointment(
            repo=repo,
            catalog=catalog,
            clock=clock,
            slot_signer=slot_signer,
            appointment_signer=appt_signer,
        ).execute(
            appointment_id=current.id,
            slot_id=avail.slots[1].slot_id,
            verification_token=booked.verification_token,
            expected_version=current.version,
        )
        assert rescheduled.status is AppointmentStatus.BOOKED
        assert rescheduled.version == current.version + 1
        await CancelAppointment(repo=repo, clock=clock, appointment_signer=appt_signer).execute(
            appointment_id=rescheduled.id,
            verification_token=booked.verification_token,
            expected_version=rescheduled.version,
        )

    # Search by code returns cancelled; search by patient hides cancelled unless include_recent=True
    search = SearchAppointments(
        repo=repo,
        clock=clock,
        appointment_signer=appt_signer,
        lockout_store=lockout,
        hasher=hasher,
    )
    by_code = await search.by_code(
        code=booked.appointment.confirmation_code, client_key_hash=client_ip_hash
    )
    assert len(by_code) == 1
    assert by_code[0].appointment.status is AppointmentStatus.CANCELLED
    assert (
        await search.by_patient(
            name="jose garcia", dob=date(1988, 3, 21), client_key_hash=client_ip_hash
        )
        == []
    )
    assert (
        len(
            await search.by_patient(
                name="jose garcia",
                dob=date(1988, 3, 21),
                include_recent=True,
                client_key_hash=client_ip_hash,
            )
        )
        == 1
    )

    # Handoff persists cleanly
    handoff = await CreateHandoff(
        repo=repo, catalog=catalog, clock=clock, id_generator=Uuid7IdGenerator()
    ).execute(reason="Patient asked about copay", conversation_ref="sess-hash-1")
    assert handoff.record.status is HandoffStatus.RECORDED


@pytest.mark.integration
async def test_idempotency_lease_uses_database_time_not_the_frozen_clock(
    session_factory: async_sessionmaker[AsyncSession],
    clock: FixedClock,
    hasher: DomainSeparatedHasher,
) -> None:
    """F-05 / AGENTS.md §9: the lease is shared across instances, so it must be measured with
    PostgreSQL now(). A frozen injected clock must not keep an expired lease alive."""
    frozen = clock.now().astimezone(UTC)
    scope = IdempotencyScope(
        caller="conversation-gateway",
        session_ref_hash=hasher.hash_session_ref("session-frozen"),
        route="POST /v1/appointments",
        key="frozen-lease",
    )
    req_hash = hasher.hash_request_payload({"slot_id": "s-1"})
    store = SqlAlchemyIdempotencyStore(session_factory, lease_seconds=TEST_LEASE_SECONDS)

    first = await store.acquire(scope=scope, request_hash=req_hash, now=frozen)
    assert first.acquired is True
    with pytest.raises(IdempotencyInProgressError):
        await store.acquire(scope=scope, request_hash=req_hash, now=frozen)

    await asyncio.sleep(TEST_LEASE_SECONDS + 0.1)
    takeover = await store.acquire(scope=scope, request_hash=req_hash, now=frozen)
    assert takeover.acquired is True
    assert takeover.lease_token != first.lease_token


@pytest.mark.integration
async def test_idempotency_keys_lease_tokens_atomic_write_and_full_lifecycle(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    hasher: DomainSeparatedHasher,
    db_engine: AsyncEngine,
) -> None:
    """Verify lease_token ownership, atomic write completion, replay, 4xx, 409, takeover, 5xx."""
    repo = SqlAlchemyAppointmentRepository(session_factory)
    idem = SqlAlchemyIdempotencyStore(session_factory, lease_seconds=TEST_LEASE_SECONDS)
    now = clock.now().astimezone(UTC)

    avail = await FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        limit=10,
    )

    scope = IdempotencyScope(
        caller="conversation-gateway",
        session_ref_hash=hasher.hash_session_ref("session-alpha"),
        route="POST /v1/appointments",
        key="req-001",
    )
    req_hash = hasher.hash_request_payload({"slot_id": avail.slots[0].slot_id, "name": "Alice"})
    wrong_hash = hasher.hash_request_payload({"slot_id": avail.slots[1].slot_id, "name": "Alice"})

    # 1. Worker A acquires in_progress lease and gets lease_token_a
    acq_a = await idem.acquire(scope=scope, request_hash=req_hash, now=now)
    assert acq_a.acquired is True
    assert acq_a.record.status is IdempotencyStatus.IN_PROGRESS
    assert acq_a.lease_token is not None
    token_a = acq_a.lease_token

    # 2. Active in-flight concurrent request -> 409 idempotency_in_progress
    with pytest.raises(IdempotencyInProgressError) as in_prog_exc:
        await idem.acquire(scope=scope, request_hash=req_hash, now=now + timedelta(seconds=3))
    assert in_prog_exc.value.code is ErrorCode.IDEMPOTENCY_IN_PROGRESS

    # 3. Request hash mismatch -> 422 idempotency_key_reused
    with pytest.raises(IdempotencyKeyReusedError) as reused_exc:
        await idem.acquire(scope=scope, request_hash=wrong_hash, now=now + timedelta(seconds=3))
    assert reused_exc.value.code is ErrorCode.IDEMPOTENCY_KEY_REUSED

    # 4. Simulated Worker A crash -> once the lease has really expired (database time),
    #    a 4-way takeover race has exactly 1 winner (B)
    after_lease = now + timedelta(seconds=IDEMPOTENCY_LEASE_SECONDS + 1)
    await asyncio.sleep(TEST_LEASE_SECONDS + 0.1)
    barrier = asyncio.Barrier(4)
    winner_tokens: list[UUID] = []

    async def compete_takeover() -> str:
        local_store = SqlAlchemyIdempotencyStore(session_factory, lease_seconds=TEST_LEASE_SECONDS)
        await barrier.wait()
        try:
            res = await local_store.acquire(scope=scope, request_hash=req_hash, now=after_lease)
            if res.acquired and res.lease_token is not None:
                winner_tokens.append(res.lease_token)
                return "acquired"
            return "replayed"
        except IdempotencyInProgressError:
            return "in_progress"

    takeover_outcomes = await asyncio.gather(*(compete_takeover() for _ in range(4)))
    assert takeover_outcomes.count("acquired") == 1
    assert takeover_outcomes.count("in_progress") == 3
    token_b = winner_tokens[0]
    assert token_b != token_a

    # 5. Stale Worker A cannot overwrite Worker B's lease via complete/fail/release_on_error,
    #    nor via atomic repo.create(..., idempotency_completion=...) (which rolls back booking!)
    stale_appt = Appointment(
        id=Uuid7IdGenerator().generate(after_lease),
        confirmation_code="23456789",
        type_id=AppointmentTypeId.FOLLOW_UP,
        resource_id=DEFAULT_RESOURCE_ID,
        patient_name="Stale Worker",
        patient_name_key="stale worker",
        patient_dob=date(1990, 5, 14),
        starts_at=avail.slots[0].starts_at.astimezone(UTC),
        ends_at=avail.slots[0].ends_at.astimezone(UTC),
        status=AppointmentStatus.BOOKED,
        version=1,
        created_at=after_lease,
        updated_at=after_lease,
    )
    with pytest.raises(IdempotencyLeaseLostError):
        await repo.create(
            stale_appt,
            actor="patient",
            code_generator=CrockfordCodeGenerator(),
            idempotency_completion=IdempotencyCompletion(
                scope=scope,
                lease_token=token_a,
                http_status=201,
                event_type="booked",
                now=after_lease + timedelta(seconds=1),
            ),
        )
    # Stale appointment was rolled back completely; zero rows in appointments!
    assert await repo.get_by_id(stale_appt.id) is None

    with pytest.raises(IdempotencyLeaseLostError):
        await idem.complete(
            scope=scope,
            lease_token=token_a,
            appointment_id=stale_appt.id,
            replaced_appointment_id=None,
            http_status=201,
            event_type="booked",
            now=after_lease + timedelta(seconds=1),
        )
    with pytest.raises(IdempotencyLeaseLostError):
        await idem.fail(
            scope=scope,
            lease_token=token_a,
            http_status=409,
            problem_code=ErrorCode.PATIENT_CONFLICT,
            problem_detail="Stale worker must not overwrite.",
            now=after_lease + timedelta(seconds=1),
        )
    with pytest.raises(IdempotencyLeaseLostError):
        await idem.release_on_error(scope=scope, lease_token=token_a)

    # 6. Worker B releases on 5xx -> deletes in_progress row -> immediate retry succeeds
    await idem.release_on_error(scope=scope, lease_token=token_b)
    re_acq = await idem.acquire(
        scope=scope, request_hash=req_hash, now=after_lease + timedelta(seconds=1)
    )
    assert re_acq.acquired is True
    assert re_acq.lease_token is not None
    token_c = re_acq.lease_token

    # 7. Atomic booking + idempotency completion in ONE transaction
    alice_candidate = Appointment(
        id=Uuid7IdGenerator().generate(after_lease + timedelta(seconds=2)),
        confirmation_code=CrockfordCodeGenerator().generate(),
        type_id=AppointmentTypeId.FOLLOW_UP,
        resource_id=DEFAULT_RESOURCE_ID,
        patient_name="Alice PrivateName",
        patient_name_key="alice privatename",
        patient_dob=date(1990, 5, 14),
        starts_at=avail.slots[0].starts_at.astimezone(UTC),
        ends_at=avail.slots[0].ends_at.astimezone(UTC),
        status=AppointmentStatus.BOOKED,
        version=1,
        created_at=after_lease + timedelta(seconds=2),
        updated_at=after_lease + timedelta(seconds=2),
    )
    booked_appt = await repo.create(
        alice_candidate,
        actor="patient",
        code_generator=CrockfordCodeGenerator(),
        idempotency_completion=IdempotencyCompletion(
            scope=scope,
            lease_token=token_c,
            http_status=201,
            event_type="booked",
            now=after_lease + timedelta(seconds=2),
        ),
    )
    initial_token, _ = appt_signer.sign(
        appointment_id=booked_appt.id, now=after_lease + timedelta(seconds=2)
    )

    # Stale fail() after completion is rejected and CANNOT overwrite completed record!
    with pytest.raises(IdempotencyLeaseLostError):
        await idem.fail(
            scope=scope,
            lease_token=token_c,
            http_status=409,
            problem_code=ErrorCode.PATIENT_CONFLICT,
            problem_detail="Must not clobber completed booking.",
            now=after_lease + timedelta(seconds=3),
        )

    # Confirm appointment (version 1 -> 2, booked -> confirmed) and advance clock
    clock.advance(timedelta(minutes=2))
    await ConfirmAppointment(repo=repo, clock=clock, appointment_signer=appt_signer).execute(
        appointment_id=booked_appt.id,
        verification_token=initial_token,
        expected_version=1,
    )

    # Replay returns stored metadata; hydrating fetches CURRENT appointment state + fresh token
    replay = await idem.acquire(scope=scope, request_hash=req_hash, now=clock.now().astimezone(UTC))
    assert replay.acquired is False
    assert replay.lease_token is None
    assert replay.record.status is IdempotencyStatus.COMPLETED
    assert replay.record.http_status == 201
    assert replay.record.appointment_id == booked_appt.id

    hydrated = await repo.get_by_id(replay.record.appointment_id)
    assert hydrated is not None
    assert hydrated.status is AppointmentStatus.CONFIRMED
    assert hydrated.version == 2
    fresh_token, _ = appt_signer.sign(appointment_id=hydrated.id, now=clock.now().astimezone(UTC))
    assert fresh_token != initial_token

    # Verify idempotency_keys row contains zero PII and zero tokens
    async with db_engine.connect() as conn:
        raw_row = str(
            await conn.scalar(
                text("SELECT row_to_json(idempotency_keys)::text FROM idempotency_keys")
            )
        )
        assert "Alice" not in raw_row
        assert "PrivateName" not in raw_row
        assert "1990-05-14" not in raw_row
        assert booked_appt.confirmation_code not in raw_row
        assert initial_token not in raw_row

    # 8. Deterministic 4xx replay
    fail_scope = IdempotencyScope(
        caller="conversation-gateway",
        session_ref_hash=hasher.hash_session_ref("session-alpha"),
        route="POST /v1/appointments",
        key="req-4xx",
    )
    fail_acq = await idem.acquire(scope=fail_scope, request_hash=req_hash, now=now)
    assert fail_acq.acquired is True
    assert fail_acq.lease_token is not None
    await idem.fail(
        scope=fail_scope,
        lease_token=fail_acq.lease_token,
        http_status=409,
        problem_code=ErrorCode.SLOT_UNAVAILABLE,
        problem_detail="The selected time slot is no longer available.",
        now=now + timedelta(seconds=1),
    )
    fail_replay = await idem.acquire(
        scope=fail_scope, request_hash=req_hash, now=now + timedelta(seconds=5)
    )
    assert fail_replay.acquired is False
    assert fail_replay.record.status is IdempotencyStatus.FAILED
    assert fail_replay.record.http_status == 409
    assert fail_replay.record.problem_code is ErrorCode.SLOT_UNAVAILABLE

    # 9. Different session_ref_hash does NOT collide on same key
    other_session_scope = IdempotencyScope(
        caller="conversation-gateway",
        session_ref_hash=hasher.hash_session_ref("session-beta"),
        route="POST /v1/appointments",
        key="req-001",
    )
    other_acq = await idem.acquire(scope=other_session_scope, request_hash=wrong_hash, now=now)
    assert other_acq.acquired is True


@pytest.mark.integration
async def test_search_appointments_enforces_lockout_and_serializes_parallel_guesses(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    hasher: DomainSeparatedHasher,
    db_engine: AsyncEngine,
) -> None:
    """SearchAppointments enforces target (5/hr) & IP (20/hr) lockouts even under parallel races."""
    repo = SqlAlchemyAppointmentRepository(session_factory)
    lockout = SqlAlchemyVerificationLockoutStore(session_factory)
    avail = await FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
    )
    booked = await BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        slot_id=avail.slots[0].slot_id,
        patient_name="José García",
        patient_dob=date(1988, 3, 21),
    )

    search = SearchAppointments(
        repo=repo,
        clock=clock,
        appointment_signer=appt_signer,
        lockout_store=lockout,
        hasher=hasher,
    )

    # 1. 5 different wrong DOBs for normalized name variants across 5 different client IP hashes
    name_variants = [
        "José García",
        "jose garcia",
        "JOSE  GARCIA",
        "Jose\tGarcia",
        "josé garcía",
    ]
    for idx, variant in enumerate(name_variants):
        res = await search.by_patient(
            name=variant,
            dob=date(1980 + idx, 1, 1),
            client_key_hash=hasher.hash_client_ip_prefix(f"198.51.100.{idx}/24"),
        )
        assert res == []
        clock.advance(timedelta(seconds=10))

    # 6th attempt from a brand-new IP (even with the RIGHT DOB!) raises VerificationLockedError!
    with pytest.raises(VerificationLockedError) as lock_exc:
        await search.by_patient(
            name="Jose Garcia",
            dob=date(1988, 3, 21),
            client_key_hash=hasher.hash_client_ip_prefix("203.0.113.0/24"),
        )
    assert lock_exc.value.code is ErrorCode.VERIFICATION_LOCKED
    assert lock_exc.value.retry_after_seconds == LOCKOUT_DURATION_SECONDS - 10

    # 2. Expired X-Appointment-Token raises VerificationExpiredError and NEVER inserts an attempt
    async with db_engine.connect() as conn:
        attempts_before: object = await conn.scalar(
            text("SELECT count(*) FROM verification_attempts")
        )
    clock.advance(timedelta(minutes=16))
    with pytest.raises(VerificationExpiredError):
        await GetAppointment(repo=repo, clock=clock, appointment_signer=appt_signer).execute(
            appointment_id=booked.appointment.id,
            verification_token=booked.verification_token,
        )
    async with db_engine.connect() as conn:
        attempts_after: object = await conn.scalar(
            text("SELECT count(*) FROM verification_attempts")
        )
    assert attempts_after == attempts_before

    # Lockout has expired after 16 min -> correct DOB now succeeds and records success=true
    found = await search.by_patient(
        name="Jose Garcia",
        dob=date(1988, 3, 21),
        client_key_hash=hasher.hash_client_ip_prefix("203.0.113.0/24"),
    )
    assert len(found) == 1

    # 3. 20 wrong confirmation codes from ONE client IP lock out that IP
    clock.advance(timedelta(seconds=LOCKOUT_WINDOW_SECONDS + 120))
    sprayer_ip = hasher.hash_client_ip_prefix("192.0.2.0/24")
    for idx in range(LOCKOUT_MAX_CLIENT_FAILURES):
        assert (
            await search.by_code(
                code=f"234567{idx:02d}",
                client_key_hash=sprayer_ip,
            )
            == []
        )
    with pytest.raises(VerificationLockedError) as ip_exc:
        await search.by_code(
            code=booked.appointment.confirmation_code,
            client_key_hash=sprayer_ip,
        )
    assert ip_exc.value.retry_after_seconds > 0

    # 4. Parallel wrong-DOB race: 10 concurrent guesses against the same normalized name serialize
    #    under pg_advisory_xact_lock so exactly 5 execute and 5 raise VerificationLockedError!
    clock.advance(timedelta(seconds=LOCKOUT_WINDOW_SECONDS + 120))
    parallel_count = 10
    barrier = asyncio.Barrier(parallel_count)

    async def parallel_guess(idx: int) -> str:
        local_search = SearchAppointments(
            repo=SqlAlchemyAppointmentRepository(session_factory),
            clock=clock,
            appointment_signer=appt_signer,
            lockout_store=SqlAlchemyVerificationLockoutStore(session_factory),
            hasher=hasher,
        )
        await barrier.wait()
        try:
            await local_search.by_patient(
                name="Concurrent Target",
                dob=date(1975 + idx, 4, 4),
                client_key_hash=hasher.hash_client_ip_prefix(f"198.51.105.{idx}/24"),
            )
            return "miss"
        except VerificationLockedError:
            return "locked"

    race_outcomes = await asyncio.gather(*(parallel_guess(i) for i in range(parallel_count)))
    assert race_outcomes.count("miss") == LOCKOUT_MAX_TARGET_FAILURES
    assert race_outcomes.count("locked") == parallel_count - LOCKOUT_MAX_TARGET_FAILURES


@pytest.mark.integration
async def test_lockout_never_exhausts_small_connection_pool_and_marks_matches_success(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    hasher: DomainSeparatedHasher,
    db_engine: AsyncEngine,
) -> None:
    """run_with_lockout uses short non-nested transactions so small pools never deadlock."""
    repo = SqlAlchemyAppointmentRepository(session_factory)
    avail = await FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
    )
    booked = await BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        slot_id=avail.slots[0].slot_id,
        patient_name="Maria Lopez",
        patient_dob=date(1991, 7, 15),
    )

    # Tiny pool (pool_size=2, max_overflow=0, pool_timeout=3) with 8 concurrent verifications
    small_handle = await create_database_engine(
        DatabaseConfig(
            database_url=postgres_url,
            pool_size=2,
            max_overflow=0,
            pool_timeout=3.0,
            statement_timeout_ms=5000,
        )
    )
    try:
        small_sf = async_sessionmaker(small_handle.engine, expire_on_commit=False)
        parallel_count = 8
        barrier = asyncio.Barrier(parallel_count)

        async def distinct_lookup(idx: int) -> int:
            search = SearchAppointments(
                repo=SqlAlchemyAppointmentRepository(small_sf),
                clock=clock,
                appointment_signer=appt_signer,
                lockout_store=SqlAlchemyVerificationLockoutStore(small_sf),
                hasher=hasher,
            )
            await barrier.wait()
            if idx == 0:
                res = await search.by_patient(
                    name="Maria Lopez",
                    dob=date(1991, 7, 15),
                    client_key_hash=hasher.hash_client_ip_prefix("198.51.110.0/24"),
                )
                return len(res)
            res = await search.by_patient(
                name=f"Distinct Person {idx}",
                dob=date(1980 + idx, 1, 1),
                client_key_hash=hasher.hash_client_ip_prefix(f"198.51.110.{idx}/24"),
            )
            return len(res)

        counts = await asyncio.gather(*(distinct_lookup(i) for i in range(parallel_count)))
        assert counts[0] == 1
        assert counts[1:] == [0] * (parallel_count - 1)
    finally:
        await small_handle.dispose()

    # Verify Maria's match was updated to success=true and 6 repeated matches never lock out
    maria_target = hasher.hash_lockout_name("Maria Lopez")
    async with db_engine.connect() as conn:
        success_flags = list(
            (
                await conn.scalars(
                    text(
                        "SELECT success FROM verification_attempts WHERE target_key_hash = :target"
                    ),
                    {"target": maria_target},
                )
            ).all()
        )
    assert success_flags == [True]

    search_main = SearchAppointments(
        repo=repo,
        clock=clock,
        appointment_signer=appt_signer,
        lockout_store=SqlAlchemyVerificationLockoutStore(session_factory),
        hasher=hasher,
    )
    for _ in range(LOCKOUT_MAX_TARGET_FAILURES + 1):
        matched = await search_main.by_patient(
            name="Maria Lopez",
            dob=date(1991, 7, 15),
            client_key_hash=hasher.hash_client_ip_prefix("198.51.111.0/24"),
        )
        assert len(matched) == 1
        assert matched[0].appointment.id == booked.appointment.id


@pytest.mark.integration
async def test_lockout_advisory_lock_timeout_maps_to_retryable_busy_error(
    session_factory: async_sessionmaker[AsyncSession],
    clock: FixedClock,
    hasher: DomainSeparatedHasher,
    db_engine: AsyncEngine,
) -> None:
    """Advisory-lock wait timeout in Tx A maps to retryable VerificationBusyError (503)."""
    target_hash = hasher.hash_lockout_name("Contended Target")
    client_hash = hasher.hash_client_ip_prefix("203.0.113.5/24")
    short_lockout = SqlAlchemyVerificationLockoutStore(session_factory, lock_timeout_ms=100)

    async def _never_called() -> tuple[bool, list[object]]:
        raise AssertionError("lookup must not run when lock acquisition times out")

    # Hold the exact same advisory lock on another connection
    async with db_engine.begin() as holder_conn:
        await holder_conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:target, 0))"),
            {"target": target_hash},
        )
        with pytest.raises(VerificationBusyError) as busy_exc:
            await short_lockout.run_with_lockout(
                target_key_hash=target_hash,
                client_key_hash=client_hash,
                now=clock.now().astimezone(UTC),
                lookup=_never_called,
            )
    assert busy_exc.value.code is ErrorCode.SERVICE_UNAVAILABLE
    assert busy_exc.value.retry_after_seconds == 1


@pytest.mark.integration
async def test_lockout_cleans_up_reserved_attempt_on_lookup_exception(
    session_factory: async_sessionmaker[AsyncSession],
    clock: FixedClock,
    hasher: DomainSeparatedHasher,
    db_engine: AsyncEngine,
) -> None:
    """Unexpected lookup exception deletes reserved failure row so faults never lock out users."""
    lockout = SqlAlchemyVerificationLockoutStore(session_factory)
    target_hash = hasher.hash_lockout_name("Outage Victim")
    client_hash = hasher.hash_client_ip_prefix("203.0.113.9/24")
    now = clock.now().astimezone(UTC)

    async def _boom() -> tuple[bool, list[object]]:
        raise RuntimeError("simulated database outage")

    with pytest.raises(RuntimeError, match="simulated database outage"):
        await lockout.run_with_lockout(
            target_key_hash=target_hash,
            client_key_hash=client_hash,
            now=now,
            lookup=_boom,
        )

    async with db_engine.connect() as conn:
        count_after_fault: object = await conn.scalar(
            text("SELECT count(*) FROM verification_attempts WHERE target_key_hash = :target"),
            {"target": target_hash},
        )
    assert count_after_fault == 0

    # Normal miss still records exactly one failure row
    async def _miss() -> tuple[bool, list[object]]:
        return False, []

    assert (
        await lockout.run_with_lockout(
            target_key_hash=target_hash,
            client_key_hash=client_hash,
            now=now,
            lookup=_miss,
        )
        == []
    )
    async with db_engine.connect() as conn:
        rows = list(
            (
                await conn.scalars(
                    text(
                        "SELECT success FROM verification_attempts WHERE target_key_hash = :target"
                    ),
                    {"target": target_hash},
                )
            ).all()
        )
    assert rows == [False]


@pytest.mark.integration
async def test_atomic_idempotency_for_confirm_reschedule_and_cancel(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    hasher: DomainSeparatedHasher,
    db_engine: AsyncEngine,
) -> None:
    """Confirm, Reschedule, and Cancel finalize idempotency atomically and roll back on loss."""
    repo = SqlAlchemyAppointmentRepository(session_factory)
    idem = SqlAlchemyIdempotencyStore(session_factory, lease_seconds=TEST_LEASE_SECONDS)
    now = clock.now().astimezone(UTC)

    avail = await FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        limit=10,
    )
    booked = await BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    ).execute(
        slot_id=avail.slots[0].slot_id,
        patient_name="Atomic Patient",
        patient_dob=date(1989, 8, 12),
    )
    appt_id = booked.appointment.id
    token = booked.verification_token
    sess_hash = hasher.hash_session_ref("atomic-session")

    async def _event_count() -> int:
        async with db_engine.connect() as conn:
            val = await conn.scalar(
                text("SELECT count(*) FROM appointment_events WHERE appointment_id = :id"),
                {"id": appt_id},
            )
            return int(val or 0)

    # Helper: acquire stale token A, expire lease, acquire active token B
    async def _acquire_stale_and_active(
        route: str, key: str
    ) -> tuple[IdempotencyScope, UUID, UUID]:
        scope = IdempotencyScope(
            caller="conversation-gateway", session_ref_hash=sess_hash, route=route, key=key
        )
        req_hash = hasher.hash_request_payload({"route": route, "key": key})
        acq_a = await idem.acquire(scope=scope, request_hash=req_hash, now=now)
        assert acq_a.lease_token is not None
        await asyncio.sleep(TEST_LEASE_SECONDS + 0.1)
        acq_b = await idem.acquire(
            scope=scope,
            request_hash=req_hash,
            now=now + timedelta(seconds=IDEMPOTENCY_LEASE_SECONDS + 1),
        )
        assert acq_b.lease_token is not None
        return scope, acq_a.lease_token, acq_b.lease_token

    # 1. ConfirmAppointment: stale lease rolls back; valid lease commits + marks completed
    confirm_uc = ConfirmAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)
    c_scope, c_stale, c_active = await _acquire_stale_and_active(
        "POST /v1/appointments/{id}:confirm", "confirm-1"
    )
    events_before = await _event_count()
    with pytest.raises(IdempotencyLeaseLostError):
        await confirm_uc.execute(
            appointment_id=appt_id,
            verification_token=token,
            expected_version=1,
            idempotency_completion=IdempotencyCompletion(
                scope=c_scope, lease_token=c_stale, http_status=200, event_type="confirmed", now=now
            ),
        )
    unchanged = await repo.get_by_id(appt_id)
    assert unchanged is not None
    assert unchanged.status is AppointmentStatus.BOOKED
    assert unchanged.version == 1
    assert await _event_count() == events_before

    confirmed = await confirm_uc.execute(
        appointment_id=appt_id,
        verification_token=token,
        expected_version=1,
        idempotency_completion=IdempotencyCompletion(
            scope=c_scope, lease_token=c_active, http_status=200, event_type="confirmed", now=now
        ),
    )
    assert confirmed.status is AppointmentStatus.CONFIRMED
    assert confirmed.version == 2
    c_replay = await idem.acquire(
        scope=c_scope,
        request_hash=hasher.hash_request_payload({"route": c_scope.route, "key": c_scope.key}),
        now=now + timedelta(seconds=20),
    )
    assert c_replay.acquired is False
    assert c_replay.record.status is IdempotencyStatus.COMPLETED
    assert c_replay.record.http_status == 200
    assert c_replay.record.event_type == "confirmed"
    assert c_replay.record.appointment_id == appt_id

    # 2. RescheduleAppointment: stale lease rolls back; valid lease commits + marks completed
    reschedule_uc = RescheduleAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    r_scope, r_stale, r_active = await _acquire_stale_and_active(
        "PATCH /v1/appointments/{id}", "reschedule-1"
    )
    events_before = await _event_count()
    with pytest.raises(IdempotencyLeaseLostError):
        await reschedule_uc.execute(
            appointment_id=appt_id,
            slot_id=avail.slots[1].slot_id,
            verification_token=token,
            expected_version=2,
            idempotency_completion=IdempotencyCompletion(
                scope=r_scope,
                lease_token=r_stale,
                http_status=200,
                event_type="rescheduled",
                now=now,
            ),
        )
    unchanged = await repo.get_by_id(appt_id)
    assert unchanged is not None
    assert unchanged.status is AppointmentStatus.CONFIRMED
    assert unchanged.starts_at == booked.appointment.starts_at
    assert unchanged.version == 2
    assert await _event_count() == events_before

    rescheduled = await reschedule_uc.execute(
        appointment_id=appt_id,
        slot_id=avail.slots[1].slot_id,
        verification_token=token,
        expected_version=2,
        idempotency_completion=IdempotencyCompletion(
            scope=r_scope,
            lease_token=r_active,
            http_status=200,
            event_type="rescheduled",
            now=now,
        ),
    )
    assert rescheduled.status is AppointmentStatus.BOOKED
    assert rescheduled.version == 3
    r_replay = await idem.acquire(
        scope=r_scope,
        request_hash=hasher.hash_request_payload({"route": r_scope.route, "key": r_scope.key}),
        now=now + timedelta(seconds=20),
    )
    assert r_replay.acquired is False
    assert r_replay.record.status is IdempotencyStatus.COMPLETED
    assert r_replay.record.http_status == 200
    assert r_replay.record.event_type == "rescheduled"
    assert r_replay.record.appointment_id == appt_id

    # 3. CancelAppointment: stale lease rolls back; valid lease commits + marks completed
    cancel_uc = CancelAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)
    x_scope, x_stale, x_active = await _acquire_stale_and_active(
        "POST /v1/appointments/{id}:cancel", "cancel-1"
    )
    events_before = await _event_count()
    with pytest.raises(IdempotencyLeaseLostError):
        await cancel_uc.execute(
            appointment_id=appt_id,
            verification_token=token,
            expected_version=3,
            idempotency_completion=IdempotencyCompletion(
                scope=x_scope,
                lease_token=x_stale,
                http_status=200,
                event_type="cancelled",
                now=now,
            ),
        )
    unchanged = await repo.get_by_id(appt_id)
    assert unchanged is not None
    assert unchanged.status is AppointmentStatus.BOOKED
    assert unchanged.version == 3
    assert await _event_count() == events_before

    cancelled = await cancel_uc.execute(
        appointment_id=appt_id,
        verification_token=token,
        expected_version=3,
        idempotency_completion=IdempotencyCompletion(
            scope=x_scope,
            lease_token=x_active,
            http_status=200,
            event_type="cancelled",
            now=now,
        ),
    )
    assert cancelled.status is AppointmentStatus.CANCELLED
    assert cancelled.version == 4
    x_replay = await idem.acquire(
        scope=x_scope,
        request_hash=hasher.hash_request_payload({"route": x_scope.route, "key": x_scope.key}),
        now=now + timedelta(seconds=20),
    )
    assert x_replay.acquired is False
    assert x_replay.record.status is IdempotencyStatus.COMPLETED
    assert x_replay.record.http_status == 200
    assert x_replay.record.event_type == "cancelled"
    assert x_replay.record.appointment_id == appt_id


@pytest.mark.integration
async def test_bootstrap_grants_enforces_least_privilege_and_revokes_audit_mutations(
    postgres_url: str,
    db_engine: AsyncEngine,
) -> None:
    """S2 + M7: PG17 non-owner role gets SELECT-only catalog and REVOKE on appointment_events."""
    from scheduling_api.adapters.persistence.bootstrap_grants import apply_scheduling_grants

    runtime_role = "riverbend_app_runtime"
    async with db_engine.begin() as conn:
        db_name = str(await conn.scalar(text("SELECT current_database()")))
        await conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles WHERE rolname = 'riverbend_app_runtime'
                    ) THEN
                        CREATE ROLE "riverbend_app_runtime"
                            NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
                    END IF;
                END
                $$;
                """
            )
        )

    await apply_scheduling_grants(
        db_config=DatabaseConfig(database_url=postgres_url, statement_timeout_ms=5000),
        db_name=db_name,
        app_iam_user=runtime_role,
    )

    appt_id = UUID("01930000-0000-7000-8000-000000009001")
    handoff_id = UUID("01930000-0000-7000-8000-000000009003")

    async with db_engine.begin() as conn:
        await conn.execute(text('SET LOCAL ROLE "riverbend_app_runtime"'))

        # 1. Seeded catalog tables: SELECT works; INSERT/UPDATE/DELETE fail
        types_count = await conn.scalar(text("SELECT count(*) FROM appointment_types"))
        resources_count = await conn.scalar(text("SELECT count(*) FROM resources"))
        assert types_count == 4
        assert resources_count == 1

        for bad_catalog_sql in (
            "INSERT INTO appointment_types (id, name, duration_minutes) VALUES ('x', 'X', 10)",
            "UPDATE appointment_types SET duration_minutes = 99 WHERE id = 'lab-work'",
            "DELETE FROM appointment_types WHERE id = 'lab-work'",
            (
                "UPDATE resources SET name = 'Tampered' "
                "WHERE id = '01930000-0000-7000-8000-000000000001'"
            ),
        ):
            with pytest.raises(DBAPIError, match="permission denied"):
                async with conn.begin_nested():
                    await conn.execute(text(bad_catalog_sql))

        # 2. Mutable tables CRUD + INSERT/SELECT on appointment_events succeed
        await conn.execute(
            text(
                """
                INSERT INTO appointments (
                    id, resource_id, type_id, starts_at, ends_at,
                    patient_name, patient_name_key, patient_dob,
                    confirmation_code, status, version, created_at, updated_at
                ) VALUES (
                    :id, :rid, 'follow-up',
                    '2026-12-02T16:00:00Z'::timestamptz, '2026-12-02T16:30:00Z'::timestamptz,
                    'Jane Doe', 'jane doe', '1985-04-12'::date,
                    '23456789', 'booked', 1, now(), now()
                )
                """
            ),
            {"id": appt_id, "rid": DEFAULT_RESOURCE_ID},
        )
        await conn.execute(
            text("UPDATE appointments SET status = 'confirmed', version = 2 WHERE id = :id"),
            {"id": appt_id},
        )
        status_val = await conn.scalar(
            text("SELECT status FROM appointments WHERE id = :id"),
            {"id": appt_id},
        )
        assert status_val == "confirmed"

        await conn.execute(
            text(
                """
                INSERT INTO handoff_requests (id, reason, conversation_ref, status, created_at)
                VALUES (:id, 'billing question', 'sess-hash', :status, now())
                """
            ),
            {"id": handoff_id, "status": HandoffStatus.RECORDED.value},
        )

        event_id = int(
            await conn.scalar(
                text(
                    """
                    INSERT INTO appointment_events (
                        appointment_id, event_type, actor, at, before_state, after_state
                    ) VALUES (
                        :aid, 'created', 'gateway', now(), NULL, '{}'::jsonb
                    ) RETURNING id
                    """
                ),
                {"aid": appt_id},
            )
        )
        ev_count = await conn.scalar(
            text("SELECT count(*) FROM appointment_events WHERE id = :eid"),
            {"eid": event_id},
        )
        assert ev_count == 1

        # 3. UPDATE, DELETE, and TRUNCATE on appointment_events fail at PostgreSQL privilege check
        for bad_audit_sql, params in (
            (
                "UPDATE appointment_events SET event_type = 'tampered' WHERE id = :eid",
                {"eid": event_id},
            ),
            ("DELETE FROM appointment_events WHERE id = :eid", {"eid": event_id}),
            ("TRUNCATE TABLE appointment_events", {}),
        ):
            with pytest.raises(DBAPIError, match="permission denied"):
                async with conn.begin_nested():
                    await conn.execute(text(bad_audit_sql), params)
