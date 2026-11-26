"""Unit tests for M2 application use cases, SeedFileClinicCatalog, Clock, and InMemory repo."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from riverbend_contracts import (
    AppointmentStatus,
    AppointmentTypeId,
    ErrorCode,
    HandoffStatus,
    InsuranceStatus,
)
from scheduling_api.adapters.catalog.seed_catalog import SeedFileClinicCatalog
from scheduling_api.adapters.clock import FixedClock, SystemClock
from scheduling_api.adapters.code_generator import CrockfordCodeGenerator
from scheduling_api.adapters.id_generator import Uuid7IdGenerator
from scheduling_api.adapters.persistence.in_memory import (
    InMemoryAppointmentRepository,
    InMemoryVerificationLockoutStore,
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
    ReplaceAppointment,
    RescheduleAppointment,
    SearchAppointments,
)
from scheduling_api.domain.errors import (
    AppointmentNotFoundError,
    CodeCollisionExhaustedError,
    InvalidStateError,
    PatientConflictError,
    PreconditionFailedError,
    SlotScopeMismatchError,
    SlotUnavailableError,
    TypeChangeNotAllowedError,
    ValidationDomainError,
    VerificationExpiredError,
    VerificationFailedError,
)
from scheduling_api.domain.hashing import DomainSeparatedHasher
from scheduling_api.domain.tokens import (
    AppointmentTokenSigner,
    SlotTokenSigner,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")


class _SequenceCodeGenerator:
    """Deterministic CodeGenerator for testing confirmation-code collision retries."""

    def __init__(self, codes: list[str]) -> None:
        self._codes = list(codes)
        self._index = 0

    def generate(self) -> str:
        code = self._codes[self._index]
        self._index += 1
        return code


@pytest.fixture
def catalog() -> SeedFileClinicCatalog:
    return SeedFileClinicCatalog.from_file(SEED_PATH)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))


@pytest.fixture
def slot_signer() -> SlotTokenSigner:
    return SlotTokenSigner(b"test-usecase-slot-key-32bytes!!!!")


@pytest.fixture
def appt_signer() -> AppointmentTokenSigner:
    return AppointmentTokenSigner(b"test-usecase-appt-key-32bytes!!!!")


@pytest.fixture
def repo() -> InMemoryAppointmentRepository:
    return InMemoryAppointmentRepository()


@pytest.fixture
def id_generator() -> Uuid7IdGenerator:
    return Uuid7IdGenerator()


@pytest.mark.unit
def test_clocks_and_seed_catalog(catalog: SeedFileClinicCatalog) -> None:
    """SystemClock returns aware UTC time; SeedFileClinicCatalog loads all seed facts."""
    sys_now = SystemClock().now()
    assert sys_now.tzinfo is not None

    with pytest.raises(ValidationDomainError):
        FixedClock(datetime(2026, 12, 1, 9, 0))  # noqa: DTZ001

    assert len(catalog.get_appointment_types()) == 4
    assert catalog.get_appointment_type(AppointmentTypeId.ANNUAL_PHYSICAL).duration_minutes == 45
    info = catalog.get_clinic_info()
    assert info.hospital.phone == "(303) 555-0142"
    summary = catalog.get_office_hours_summary()
    assert "Monday" in summary
    assert "Thursday" in summary
    assert "19:00" in summary or "7:00 PM" in summary
    assert "Sunday" in summary


@pytest.mark.unit
async def test_booking_availability_search_confirm_reschedule_cancel_flow(
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    repo: InMemoryAppointmentRepository,
) -> None:
    """Full lifecycle across all use cases works and enforces every invariant."""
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
    get_appt = GetAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)
    hasher = DomainSeparatedHasher(b"test-usecase-hash-key-32bytes!!!!")
    client_ip_hash = hasher.hash_client_ip_prefix("198.51.100.0/24")
    search = SearchAppointments(
        repo=repo,
        clock=clock,
        appointment_signer=appt_signer,
        lockout_store=InMemoryVerificationLockoutStore(),
        hasher=hasher,
    )
    confirm = ConfirmAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)
    reschedule = RescheduleAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    cancel = CancelAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)

    # 1. Availability -> Book
    avail = await find_avail.execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
    )
    chosen_slot = avail.slots[0]
    booked = await book.execute(
        slot_id=chosen_slot.slot_id,
        patient_name="  José  García ",
        patient_dob=date(1988, 3, 21),
    )
    assert booked.appointment.status is AppointmentStatus.BOOKED
    assert booked.appointment.version == 1

    # 2. Double booking by another patient -> SlotUnavailableError
    with pytest.raises(SlotUnavailableError):
        await book.execute(
            slot_id=chosen_slot.slot_id,
            patient_name="Other Patient",
            patient_dob=date(1992, 7, 1),
        )

    # 3. Same patient overlapping -> PatientConflictError
    with pytest.raises(PatientConflictError):
        await book.execute(
            slot_id=chosen_slot.slot_id,
            patient_name="jose garcia",
            patient_dob=date(1988, 3, 21),
        )

    # 4. GetAppointment with valid vs bad token
    fetched = await get_appt.execute(
        appointment_id=booked.appointment.id,
        verification_token=booked.verification_token,
    )
    assert fetched.id == booked.appointment.id
    with pytest.raises(VerificationFailedError):
        await get_appt.execute(appointment_id=booked.appointment.id, verification_token="bad")

    # 5. Search by normalized name+DOB and by code with spaces/hyphens
    by_patient = await search.by_patient(
        name="JOSE GARCIA", dob=date(1988, 3, 21), client_key_hash=client_ip_hash
    )
    assert len(by_patient) == 1
    assert by_patient[0].appointment.id == booked.appointment.id

    formatted_code = (
        f"{booked.appointment.confirmation_code[:4]}-{booked.appointment.confirmation_code[4:]}"
    )
    by_code = await search.by_code(code=formatted_code.lower(), client_key_hash=client_ip_hash)
    assert len(by_code) == 1
    assert by_code[0].appointment.id == booked.appointment.id
    assert await search.by_code(code="ZZZZZZZZ", client_key_hash=client_ip_hash) == []

    # 6. Confirm appointment
    confirmed = await confirm.execute(
        appointment_id=booked.appointment.id,
        verification_token=booked.verification_token,
        expected_version=1,
    )
    assert confirmed.status is AppointmentStatus.CONFIRMED
    assert confirmed.version == 2

    # Lost update check on wrong expected_version
    with pytest.raises(PreconditionFailedError):
        await cancel.execute(
            appointment_id=booked.appointment.id,
            verification_token=booked.verification_token,
            expected_version=1,
        )

    # 7. Scoped availability requires token; plain book rejects scoped slot
    with pytest.raises(VerificationFailedError):
        await find_avail.execute(
            type_id=AppointmentTypeId.FOLLOW_UP,
            date_from=date(2026, 12, 2),
            date_to=date(2026, 12, 2),
            for_appointment_id=booked.appointment.id,
        )

    scoped_avail = await find_avail.execute(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        for_appointment_id=booked.appointment.id,
        verification_token=booked.verification_token,
        limit=20,
    )
    # 08:15 overlaps original 08:00-08:30
    overlapping_slot = next(
        s for s in scoped_avail.slots if s.starts_at.hour == 8 and s.starts_at.minute == 15
    )

    with pytest.raises(SlotScopeMismatchError):
        await book.execute(
            slot_id=overlapping_slot.slot_id,
            patient_name="Other Patient",
            patient_dob=date(1992, 7, 1),
        )

    # 8. Reschedule into overlapping own time succeeds and resets confirmed -> booked
    rescheduled = await reschedule.execute(
        appointment_id=booked.appointment.id,
        slot_id=overlapping_slot.slot_id,
        verification_token=booked.verification_token,
        expected_version=2,
    )
    assert rescheduled.status is AppointmentStatus.BOOKED
    assert rescheduled.confirmation_code == booked.appointment.confirmation_code
    assert rescheduled.version == 3

    # 9. Reschedule with different appointment type fails with TypeChangeNotAllowedError
    phys_avail = await find_avail.execute(
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
        for_appointment_id=booked.appointment.id,
        verification_token=booked.verification_token,
    )
    with pytest.raises(TypeChangeNotAllowedError):
        await reschedule.execute(
            appointment_id=booked.appointment.id,
            slot_id=phys_avail.slots[0].slot_id,
            verification_token=booked.verification_token,
            expected_version=3,
        )

    # 10. Cancel frees slot; code search shows cancelled, patient search needs include_recent
    cancelled = await cancel.execute(
        appointment_id=booked.appointment.id,
        verification_token=booked.verification_token,
        expected_version=3,
    )
    assert cancelled.status is AppointmentStatus.CANCELLED
    assert (
        len(
            await search.by_code(
                code=booked.appointment.confirmation_code, client_key_hash=client_ip_hash
            )
        )
        == 1
    )
    assert (
        await search.by_patient(
            name="Jose Garcia", dob=date(1988, 3, 21), client_key_hash=client_ip_hash
        )
        == []
    )
    assert (
        len(
            await search.by_patient(
                name="Jose Garcia",
                dob=date(1988, 3, 21),
                include_recent=True,
                client_key_hash=client_ip_hash,
            )
        )
        == 1
    )

    # Audit log recorded booked, confirmed, rescheduled, cancelled
    assert [ev.event_type for ev in repo.events] == [
        "booked",
        "confirmed",
        "rescheduled",
        "cancelled",
    ]


@pytest.mark.unit
async def test_replace_appointment_atomic_and_rollback(
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    repo: InMemoryAppointmentRepository,
) -> None:
    """Replace cancels original + books new type atomically, and rolls back cleanly on conflict."""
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
    replace = ReplaceAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )

    # Book Alice at 10:00-10:30 (Follow-up) and Bob at 10:30-11:00 (Follow-up)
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

    # Replace Alice's 10:00 (30m) with a 45m Annual Physical at 10:00 -> overlaps Bob at 10:30.
    # Forge a signed scoped slot simulating a race where Bob booked right after availability search.
    conflicting_slot_id = slot_signer.sign(
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        starts_at=slot_1000.starts_at,
        now=clock.now(),
        for_appointment_id=alice.appointment.id,
    )
    with pytest.raises(SlotUnavailableError):
        await replace.execute(
            appointment_id=alice.appointment.id,
            slot_id=conflicting_slot_id,
            verification_token=alice.verification_token,
            expected_version=1,
        )

    # Original appointment must remain untouched (booked, version 1)!
    still_alice = await repo.get_by_id(alice.appointment.id)
    assert still_alice is not None
    assert still_alice.status is AppointmentStatus.BOOKED
    assert still_alice.version == 1

    # Replace Alice's 10:00 (30m) with 15m Lab Work at 10:00 -> overlaps own freed slot, succeeds.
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

    replaced = await replace.execute(
        appointment_id=alice.appointment.id,
        slot_id=lab_1000.slot_id,
        verification_token=alice.verification_token,
        expected_version=1,
    )
    assert replaced.cancelled_appointment.id == alice.appointment.id
    assert replaced.cancelled_appointment.status is AppointmentStatus.CANCELLED
    assert replaced.new_appointment.id != alice.appointment.id
    assert replaced.new_appointment.confirmation_code != alice.appointment.confirmation_code
    assert replaced.new_appointment.type_id is AppointmentTypeId.LAB_WORK
    assert replaced.new_appointment.status is AppointmentStatus.BOOKED
    assert replaced.verification_token != alice.verification_token


@pytest.mark.unit
async def test_confirmation_code_collision_retry_and_exhaustion(
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    repo: InMemoryAppointmentRepository,
) -> None:
    """Book and Replace retry up to 5 times on code collision and fail cleanly when exhausted."""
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

    # First booking takes code AAAAAAAA
    book1 = BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=_SequenceCodeGenerator(["AAAAAAAA"]),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    first = await book1.execute(
        slot_id=avail.slots[0].slot_id,
        patient_name="First Patient",
        patient_dob=date(1990, 1, 1),
    )
    assert first.appointment.confirmation_code == "AAAAAAAA"

    # Second booking collides twice then succeeds on 3rd attempt
    book2 = BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=_SequenceCodeGenerator(["AAAAAAAA", "AAAAAAAA", "BBBBBBBB"]),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    second = await book2.execute(
        slot_id=avail.slots[1].slot_id,
        patient_name="Second Patient",
        patient_dob=date(1991, 2, 2),
    )
    assert second.appointment.confirmation_code == "BBBBBBBB"

    # Third booking collides 5 times -> CodeCollisionExhaustedError
    book3 = BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=_SequenceCodeGenerator(["AAAAAAAA"] * 5),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    with pytest.raises(CodeCollisionExhaustedError) as exc_info:
        await book3.execute(
            slot_id=avail.slots[2].slot_id,
            patient_name="Third Patient",
            patient_dob=date(1992, 3, 3),
        )
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR

    # Replace also retries on code collision without cancelling original on failed attempts
    replace = ReplaceAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=_SequenceCodeGenerator(["AAAAAAAA", "BBBBBBBB", "CCCCCCCC"]),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    replaced = await replace.execute(
        appointment_id=second.appointment.id,
        slot_id=avail.slots[2].slot_id,
        verification_token=second.verification_token,
        expected_version=1,
    )
    assert replaced.new_appointment.confirmation_code == "CCCCCCCC"

    # Replace exhausting 5 collisions leaves original intact
    replace_fail = ReplaceAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=_SequenceCodeGenerator(["AAAAAAAA"] * 5),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    with pytest.raises(CodeCollisionExhaustedError):
        await replace_fail.execute(
            appointment_id=first.appointment.id,
            slot_id=avail.slots[3].slot_id,
            verification_token=first.verification_token,
            expected_version=1,
        )
    still_first = await repo.get_by_id(first.appointment.id)
    assert still_first is not None
    assert still_first.status is AppointmentStatus.BOOKED


@pytest.mark.unit
async def test_expired_verification_token_future_dob_insurance_clinic_info_handoff(
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    repo: InMemoryAppointmentRepository,
) -> None:
    """Expired tokens raise VerificationExpiredError; insurance, clinic info, and handoff work."""
    book = BookAppointment(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
        code_generator=CrockfordCodeGenerator(),
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    find_avail = FindAvailability(
        repo=repo,
        catalog=catalog,
        clock=clock,
        slot_signer=slot_signer,
        appointment_signer=appt_signer,
    )
    get_appt = GetAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)

    avail = await find_avail.execute(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 2),
    )

    # Future DOB rejected
    with pytest.raises(ValidationDomainError):
        await book.execute(
            slot_id=avail.slots[0].slot_id,
            patient_name="Future Baby",
            patient_dob=date(2026, 12, 2),
        )

    booked = await book.execute(
        slot_id=avail.slots[0].slot_id,
        patient_name="Alice Smith",
        patient_dob=date(1990, 5, 14),
    )

    # Advance clock past 15-min token TTL -> VerificationExpiredError
    clock.advance(timedelta(minutes=16))
    with pytest.raises(VerificationExpiredError) as exp_exc:
        await get_appt.execute(
            appointment_id=booked.appointment.id,
            verification_token=booked.verification_token,
        )
    assert exp_exc.value.code is ErrorCode.VERIFICATION_EXPIRED

    # Not-found check with freshly signed token for nonexistent id
    ghost_id = UUID("01930000-0000-7000-8000-000000009999")
    ghost_token, _ = appt_signer.sign(appointment_id=ghost_id, now=clock.now())
    with pytest.raises(AppointmentNotFoundError):
        await get_appt.execute(appointment_id=ghost_id, verification_token=ghost_token)

    # CheckInsurance, GetClinicInfo, CreateHandoff
    ins = CheckInsurance(catalog=catalog).execute("Anthem BCBS")
    assert ins.status is InsuranceStatus.ACCEPTED
    assert ins.matched_plan == "Anthem Blue Cross Blue Shield"

    info = GetClinicInfo(catalog=catalog).execute()
    assert info.hospital.name == "Riverbend General Hospital"

    handoff_uc = CreateHandoff(
        repo=repo,
        catalog=catalog,
        clock=clock,
        id_generator=Uuid7IdGenerator(),
    )
    handoff = await handoff_uc.execute(
        reason="Patient requested billing specialist", conversation_ref="sess-123"
    )
    assert handoff.record.status is HandoffStatus.RECORDED
    assert handoff.clinic_phone == "(303) 555-0142"
    assert handoff.record.id in repo.handoffs

    with pytest.raises(ValidationDomainError):
        await handoff_uc.execute(reason="   ")


@pytest.mark.unit
async def test_in_memory_repository_defense_in_depth_immutable_type_and_state(
    catalog: SeedFileClinicCatalog,
    clock: FixedClock,
    slot_signer: SlotTokenSigner,
    appt_signer: AppointmentTokenSigner,
    repo: InMemoryAppointmentRepository,
) -> None:
    """InMemoryAppointmentRepository enforces immutable type_id even if called directly."""
    from dataclasses import replace as dc_replace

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

    mutated_type = dc_replace(
        booked.appointment,
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        version=2,
    )
    with pytest.raises(TypeChangeNotAllowedError):
        await repo.update(mutated_type, expected_version=1, event_type="rescheduled", actor="test")

    # Confirming an already-cancelled appointment fails cleanly
    cancel = CancelAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)
    confirm = ConfirmAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)
    await cancel.execute(
        appointment_id=booked.appointment.id,
        verification_token=booked.verification_token,
        expected_version=1,
    )
    with pytest.raises(InvalidStateError):
        await confirm.execute(
            appointment_id=booked.appointment.id,
            verification_token=booked.verification_token,
            expected_version=2,
        )
