"""Unit tests for M3 HMAC subkeys, domain models/errors, engine factory, and in-memory stores."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from google.cloud.sql.connector import IPTypes, RefreshStrategy

from riverbend_contracts import AppointmentStatus, AppointmentTypeId, ErrorCode
from scheduling_api.adapters.catalog.seed_catalog import SeedFileClinicCatalog
from scheduling_api.adapters.clock import FixedClock
from scheduling_api.adapters.code_generator import CrockfordCodeGenerator
from scheduling_api.adapters.id_generator import Uuid7IdGenerator
from scheduling_api.adapters.persistence.engine import DatabaseConfig, create_database_engine
from scheduling_api.adapters.persistence.in_memory import (
    InMemoryAppointmentRepository,
    InMemoryIdempotencyStore,
    InMemoryVerificationLockoutStore,
)
from scheduling_api.application.use_cases import (
    BookAppointment,
    CancelAppointment,
    ConfirmAppointment,
    FindAvailability,
    GetAppointment,
    RescheduleAppointment,
    SearchAppointments,
)
from scheduling_api.domain.errors import (
    IdempotencyInProgressError,
    IdempotencyKeyReusedError,
    IdempotencyLeaseLostError,
    ValidationDomainError,
    VerificationBusyError,
    VerificationExpiredError,
    VerificationLockedError,
)
from scheduling_api.domain.hashing import DomainSeparatedHasher, HmacPurpose
from scheduling_api.domain.models import (
    DEFAULT_RESOURCE_ID,
    IDEMPOTENCY_LEASE_SECONDS,
    LOCKOUT_DURATION_SECONDS,
    LOCKOUT_MAX_CLIENT_FAILURES,
    LOCKOUT_MAX_TARGET_FAILURES,
    LOCKOUT_WINDOW_SECONDS,
    Appointment,
    IdempotencyCompletion,
    IdempotencyScope,
    IdempotencyStatus,
    appointment_audit_snapshot,
)
from scheduling_api.domain.tokens import AppointmentTokenSigner, SlotTokenSigner

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")

# Short real lease used to prove lease expiry without faking time (F-05). 1.5 s leaves margin
# for the "still in progress" checks under heavy CPU load (one unreproduced CI-style failure).
TEST_LEASE_SECONDS = 1.5


@pytest.mark.unit
def test_domain_separated_hasher_subkeys_and_isolation() -> None:
    """Each HmacPurpose derives a distinct 32-byte subkey and distinct digest for the same input."""
    with pytest.raises(ValidationDomainError):
        DomainSeparatedHasher(b"")

    hasher = DomainSeparatedHasher(b"master-hmac-key-for-testing-32b!!")
    other_hasher = DomainSeparatedHasher(b"different-master-key-for-test-32!")

    purposes = list(HmacPurpose)
    assert len(purposes) == 5

    subkeys = {p: hasher.derive_subkey(p) for p in purposes}
    assert all(len(k) == 32 for k in subkeys.values())
    assert len(set(subkeys.values())) == len(purposes)

    digests = {p: hasher.hash_value(p, "same-input") for p in purposes}
    assert all(len(d) == 64 for d in digests.values())
    assert len(set(digests.values())) == len(purposes)

    # Different master keys produce different digests for the same purpose & input
    assert hasher.hash_value(HmacPurpose.SESSION_REF, "sess-1") != other_hasher.hash_value(
        HmacPurpose.SESSION_REF, "sess-1"
    )

    # Constant-time verification
    digest = hasher.hash_session_ref("sess-abc")
    assert hasher.verify_hash(HmacPurpose.SESSION_REF, "sess-abc", digest) is True
    assert hasher.verify_hash(HmacPurpose.SESSION_REF, "sess-xyz", digest) is False


@pytest.mark.unit
def test_domain_separated_hasher_normalization_and_canonical_request() -> None:
    """Name, code, IP prefix, and JSON payload helpers normalize deterministically."""
    hasher = DomainSeparatedHasher(b"master-hmac-key-for-testing-32b!!")

    # Normalized name lockout hash collapses diacritics, case, and whitespace
    h1 = hasher.hash_lockout_name("  José   García ")
    h2 = hasher.hash_lockout_name("jose garcia")
    h3 = hasher.hash_lockout_name("JOSE GARCIA")
    assert h1 == h2 == h3

    # Normalized code lockout hash strips separators and uppercases
    c1 = hasher.hash_lockout_code("7kq4-m2xd")
    c2 = hasher.hash_lockout_code("7KQ4 M2XD")
    c3 = hasher.hash_lockout_code("7KQ4M2XD")
    assert c1 == c2 == c3

    # Client IP prefix hash normalizes whitespace and case (IPv6)
    ip1 = hasher.hash_client_ip_prefix(" 2001:DB8:ABCD::/64 ")
    ip2 = hasher.hash_client_ip_prefix("2001:db8:abcd::/64")
    assert ip1 == ip2
    with pytest.raises(ValidationDomainError):
        hasher.hash_client_ip_prefix("   ")

    # Session ref cannot be empty
    with pytest.raises(ValidationDomainError):
        hasher.hash_session_ref("   ")

    # Request payload canonicalization ignores dict key order, detects value differences
    p1 = hasher.hash_request_payload(
        {"slot_id": "abc", "patient": {"dob": "1990-01-01", "name": "A"}}
    )
    p2 = hasher.hash_request_payload(
        {"patient": {"name": "A", "dob": "1990-01-01"}, "slot_id": "abc"}
    )
    p3 = hasher.hash_request_payload(
        {"slot_id": "def", "patient": {"dob": "1990-01-01", "name": "A"}}
    )
    assert p1 == p2
    assert p1 != p3


@pytest.mark.unit
def test_m3_domain_errors_and_audit_snapshot_zero_pii() -> None:
    """New M3 domain errors carry expected RFC 9457 codes and audit snapshots omit all PII."""
    locked = VerificationLockedError("Too many failed attempts.", retry_after_seconds=900)
    assert locked.code is ErrorCode.VERIFICATION_LOCKED
    assert locked.retry_after_seconds == 900

    busy = VerificationBusyError("Verification temporarily busy.", retry_after_seconds=1)
    assert busy.code is ErrorCode.SERVICE_UNAVAILABLE
    assert busy.retry_after_seconds == 1

    in_prog = IdempotencyInProgressError("Request is currently in progress.")
    assert in_prog.code is ErrorCode.IDEMPOTENCY_IN_PROGRESS

    lease_lost = IdempotencyLeaseLostError("Lease token no longer owns this idempotency key.")
    assert lease_lost.code is ErrorCode.IDEMPOTENCY_IN_PROGRESS

    reused = IdempotencyKeyReusedError("Key reused with different body.")
    assert reused.code is ErrorCode.IDEMPOTENCY_KEY_REUSED

    now = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
    appt = Appointment(
        id=UUID("01930000-0000-7000-8000-000000000100"),
        confirmation_code="7KQ4M2XD",
        type_id=AppointmentTypeId.FOLLOW_UP,
        resource_id=DEFAULT_RESOURCE_ID,
        patient_name="Alice SecretName",
        patient_name_key="alice secretname",
        patient_dob=now.date(),
        starts_at=now + timedelta(hours=2),
        ends_at=now + timedelta(hours=2, minutes=30),
        status=AppointmentStatus.BOOKED,
        version=1,
        created_at=now,
        updated_at=now,
    )
    snap = appointment_audit_snapshot(appt)
    serialized = str(snap)
    assert "Alice" not in serialized
    assert "SecretName" not in serialized
    assert "7KQ4M2XD" not in serialized
    assert snap["status"] == "booked"
    assert snap["type_id"] == "follow-up"
    assert snap["version"] == 1


@pytest.mark.unit
async def test_database_engine_factory_local_and_cloud_sql() -> None:
    """Engine factory validates config and uses LAZY refresh strategy for Cloud SQL on Cloud Run."""
    # Neither DATABASE_URL nor Cloud SQL configured -> ValueError
    with pytest.raises(ValueError, match=r"DATABASE_URL|CLOUD_SQL_INSTANCE"):
        await create_database_engine(DatabaseConfig())

    # Local DATABASE_URL mode
    local_handle = await create_database_engine(
        DatabaseConfig(
            database_url="postgresql+asyncpg://user:pass@127.0.0.1:5432/scheduling",
            statement_timeout_ms=1000,
        )
    )
    assert local_handle.engine is not None
    assert local_handle.connector is None
    await local_handle.dispose()

    # GCP Cloud SQL IAM connector mode (mocked connector, zero network)
    fake_connector = MagicMock()
    fake_connector.connect_async = AsyncMock(return_value="fake-asyncpg-conn")
    fake_connector.close_async = AsyncMock()

    with patch(
        "scheduling_api.adapters.persistence.engine.create_async_connector",
        new=AsyncMock(return_value=fake_connector),
    ) as mock_create_conn:
        cloud_handle = await create_database_engine(
            DatabaseConfig(
                cloud_sql_instance="example-project:us-central1:riverbend-sql",
                db_iam_user="scheduling-api@example-project.iam",
                db_name="scheduling",
                statement_timeout_ms=1000,
            )
        )
        mock_create_conn.assert_awaited_once_with(
            ip_type=IPTypes.PRIVATE,
            enable_iam_auth=True,
            refresh_strategy=RefreshStrategy.LAZY,
        )
        assert cloud_handle.connector is fake_connector
        assert cloud_handle.async_creator is not None

        conn = await cloud_handle.async_creator()
        assert conn == "fake-asyncpg-conn"
        call_kwargs = fake_connector.connect_async.await_args.kwargs
        assert call_kwargs["enable_iam_auth"] is True
        assert call_kwargs["ip_type"] is IPTypes.PRIVATE
        assert call_kwargs["user"] == "scheduling-api@example-project.iam"
        assert call_kwargs["db"] == "scheduling"
        assert call_kwargs["server_settings"] == {"statement_timeout": "1000"}

        await cloud_handle.dispose()
        fake_connector.close_async.assert_awaited_once()


@pytest.mark.unit
async def test_in_memory_idempotency_lease_tokens_and_lockout_enforcement() -> None:
    """InMemory stores enforce lease_token ownership and SearchAppointments enforces lockouts."""
    hasher = DomainSeparatedHasher(b"test-master-hmac-key-32-bytes!!!!")
    now = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
    scope = IdempotencyScope(
        caller="gateway-sa",
        session_ref_hash=hasher.hash_session_ref("sess-1"),
        route="POST /v1/appointments",
        key="idem-key-1",
    )
    req_hash = hasher.hash_request_payload({"slot_id": "slot-1"})
    other_hash = hasher.hash_request_payload({"slot_id": "slot-2"})

    store = InMemoryIdempotencyStore(lease_seconds=TEST_LEASE_SECONDS)

    # Worker A acquires lease and receives lease_token_a
    acq_a = await store.acquire(scope=scope, request_hash=req_hash, now=now)
    assert acq_a.acquired is True
    assert acq_a.record.status is IdempotencyStatus.IN_PROGRESS
    assert acq_a.lease_token is not None
    token_a = acq_a.lease_token

    # Concurrent active acquire -> 409
    with pytest.raises(IdempotencyInProgressError):
        await store.acquire(scope=scope, request_hash=req_hash, now=now + timedelta(seconds=5))

    # Different payload -> 422
    with pytest.raises(IdempotencyKeyReusedError):
        await store.acquire(scope=scope, request_hash=other_hash, now=now + timedelta(seconds=5))

    # Worker B takes over once the lease has really expired and gets a fresh lease_token_b
    await asyncio.sleep(TEST_LEASE_SECONDS + 0.1)
    takeover_b = await store.acquire(
        scope=scope,
        request_hash=req_hash,
        now=now + timedelta(seconds=IDEMPOTENCY_LEASE_SECONDS + 1),
    )
    assert takeover_b.acquired is True
    assert takeover_b.lease_token is not None
    token_b = takeover_b.lease_token
    assert token_b != token_a

    # Stale Worker A's complete(), fail(), and release_on_error() are all rejected!
    appt_id = UUID("01930000-0000-7000-8000-000000000201")
    with pytest.raises(IdempotencyLeaseLostError):
        await store.complete(
            scope=scope,
            lease_token=token_a,
            appointment_id=appt_id,
            replaced_appointment_id=None,
            http_status=201,
            event_type="booked",
            now=now + timedelta(seconds=12),
        )
    with pytest.raises(IdempotencyLeaseLostError):
        await store.fail(
            scope=scope,
            lease_token=token_a,
            http_status=409,
            problem_code=ErrorCode.PATIENT_CONFLICT,
            problem_detail="Stale worker conflict.",
            now=now + timedelta(seconds=12),
        )
    with pytest.raises(IdempotencyLeaseLostError):
        await store.release_on_error(scope=scope, lease_token=token_a)

    # Worker B's release_on_error deletes row -> immediate retry acquires fresh
    await store.release_on_error(scope=scope, lease_token=token_b)
    re_acq = await store.acquire(
        scope=scope, request_hash=req_hash, now=now + timedelta(seconds=12)
    )
    assert re_acq.acquired is True
    assert re_acq.lease_token is not None

    # Complete with active lease_token -> replay returns acquired=False with completed record
    await store.complete(
        scope=scope,
        lease_token=re_acq.lease_token,
        appointment_id=appt_id,
        replaced_appointment_id=None,
        http_status=201,
        event_type="booked",
        now=now + timedelta(seconds=13),
    )
    replay = await store.acquire(
        scope=scope, request_hash=req_hash, now=now + timedelta(seconds=20)
    )
    assert replay.acquired is False
    assert replay.lease_token is None
    assert replay.record.status is IdempotencyStatus.COMPLETED
    assert replay.record.appointment_id == appt_id

    # Stale complete/fail against already-completed record also rejected
    with pytest.raises(IdempotencyLeaseLostError):
        await store.fail(
            scope=scope,
            lease_token=re_acq.lease_token,
            http_status=409,
            problem_code=ErrorCode.PATIENT_CONFLICT,
            problem_detail="Must not overwrite completed record.",
            now=now + timedelta(seconds=21),
        )

    # Fail with valid lease_token -> deterministic 4xx replay
    fail_scope = IdempotencyScope(
        caller="gateway-sa",
        session_ref_hash=hasher.hash_session_ref("sess-1"),
        route="POST /v1/appointments",
        key="idem-key-fail",
    )
    fail_acq = await store.acquire(scope=fail_scope, request_hash=req_hash, now=now)
    assert fail_acq.lease_token is not None
    await store.fail(
        scope=fail_scope,
        lease_token=fail_acq.lease_token,
        http_status=409,
        problem_code=ErrorCode.SLOT_UNAVAILABLE,
        problem_detail="Slot taken.",
        now=now + timedelta(seconds=1),
    )
    fail_replay = await store.acquire(
        scope=fail_scope, request_hash=req_hash, now=now + timedelta(seconds=2)
    )
    assert fail_replay.acquired is False
    assert fail_replay.record.status is IdempotencyStatus.FAILED
    assert fail_replay.record.problem_code is ErrorCode.SLOT_UNAVAILABLE


@pytest.mark.unit
async def test_search_appointments_enforces_lockouts_in_memory_and_ignores_expired_tokens() -> None:
    """SearchAppointments enforces target (5/hr) & IP (20/hr) lockouts; expired tokens do not."""
    catalog = SeedFileClinicCatalog.from_file(SEED_PATH)
    clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))
    slot_signer = SlotTokenSigner(b"lockout-unit-slot-key-32-bytes!!!")
    appt_signer = AppointmentTokenSigner(b"lockout-unit-appt-key-32-bytes!!!")
    hasher = DomainSeparatedHasher(b"lockout-unit-hash-key-32-bytes!!!")
    repo = InMemoryAppointmentRepository()
    lockout = InMemoryVerificationLockoutStore()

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

    # 5 wrong DOB guesses for normalized name variants across 5 distinct IPs
    for idx in range(LOCKOUT_MAX_TARGET_FAILURES):
        res = await search.by_patient(
            name="  JOSE   GARCIA " if idx % 2 else "josé garcía",
            dob=date(1980 + idx, 1, 1),
            client_key_hash=hasher.hash_client_ip_prefix(f"198.51.100.{idx}/24"),
        )
        assert res == []

    # 6th attempt (even with correct DOB and brand-new IP!) raises VerificationLockedError
    with pytest.raises(VerificationLockedError) as lock_exc:
        await search.by_patient(
            name="Jose Garcia",
            dob=date(1988, 3, 21),
            client_key_hash=hasher.hash_client_ip_prefix("203.0.113.0/24"),
        )
    assert lock_exc.value.retry_after_seconds == LOCKOUT_DURATION_SECONDS

    # Expired X-Appointment-Token raises VerificationExpiredError and NEVER records an attempt
    before_attempts = lockout.attempt_count()
    clock.advance(timedelta(minutes=16))
    with pytest.raises(VerificationExpiredError):
        await GetAppointment(repo=repo, clock=clock, appointment_signer=appt_signer).execute(
            appointment_id=booked.appointment.id,
            verification_token=booked.verification_token,
        )
    assert lockout.attempt_count() == before_attempts

    # After 15-min lockout window has elapsed (clock already advanced 16 min), lookup succeeds!
    matches = await search.by_patient(
        name="Jose Garcia",
        dob=date(1988, 3, 21),
        client_key_hash=hasher.hash_client_ip_prefix("203.0.113.0/24"),
    )
    assert len(matches) == 1

    # 20 wrong confirmation codes from one IP lock out that IP
    clock.advance(timedelta(seconds=LOCKOUT_WINDOW_SECONDS + 60))
    sprayer_ip = hasher.hash_client_ip_prefix("192.0.2.0/24")
    for idx in range(LOCKOUT_MAX_CLIENT_FAILURES):
        assert (
            await search.by_code(
                code=f"234567{idx:02d}",
                client_key_hash=sprayer_ip,
            )
            == []
        )
    with pytest.raises(VerificationLockedError):
        await search.by_code(
            code=booked.appointment.confirmation_code,
            client_key_hash=sprayer_ip,
        )

    # Parallel wrong guesses serialize cleanly (at most 5 execute, rest get VerificationLockedError)
    clock.advance(timedelta(seconds=LOCKOUT_WINDOW_SECONDS + 60))

    async def parallel_guess(idx: int) -> str:
        try:
            await search.by_patient(
                name="Parallel Target",
                dob=date(1970 + idx, 2, 2),
                client_key_hash=hasher.hash_client_ip_prefix(f"198.51.102.{idx}/24"),
            )
            return "miss"
        except VerificationLockedError:
            return "locked"

    outcomes = await asyncio.gather(*(parallel_guess(i) for i in range(10)))
    assert outcomes.count("miss") == LOCKOUT_MAX_TARGET_FAILURES
    assert outcomes.count("locked") == 10 - LOCKOUT_MAX_TARGET_FAILURES

    # Repeated correct matches mark success=True and never trigger lockout
    for _ in range(LOCKOUT_MAX_TARGET_FAILURES + 1):
        ok = await search.by_patient(
            name="Jose Garcia",
            dob=date(1988, 3, 21),
            client_key_hash=hasher.hash_client_ip_prefix("198.51.103.0/24"),
        )
        assert len(ok) == 1

    # Unexpected exception in lookup() removes reserved failure row (system fault != failed guess)
    fault_target = hasher.hash_lockout_name("Fault Patient")
    fault_ip = hasher.hash_client_ip_prefix("198.51.104.0/24")
    attempts_before_fault = lockout.attempt_count()

    async def _boom() -> tuple[bool, list[object]]:
        raise RuntimeError("transient backend failure")

    with pytest.raises(RuntimeError, match="transient backend failure"):
        await lockout.run_with_lockout(
            target_key_hash=fault_target,
            client_key_hash=fault_ip,
            now=clock.now(),
            lookup=_boom,
        )
    assert lockout.attempt_count() == attempts_before_fault

    # Normal miss still records one failure
    async def _miss() -> tuple[bool, list[object]]:
        return False, []

    assert (
        await lockout.run_with_lockout(
            target_key_hash=fault_target,
            client_key_hash=fault_ip,
            now=clock.now(),
            lookup=_miss,
        )
        == []
    )
    assert lockout.attempt_count() == attempts_before_fault + 1


@pytest.mark.unit
async def test_in_memory_atomic_idempotency_for_confirm_reschedule_and_cancel() -> None:
    """InMemory repo honors atomic idempotency_completion for confirm, reschedule, and cancel."""
    catalog = SeedFileClinicCatalog.from_file(SEED_PATH)
    clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))
    slot_signer = SlotTokenSigner(b"idem-unit-slot-key-32-bytes!!!!!!")
    appt_signer = AppointmentTokenSigner(b"idem-unit-appt-key-32-bytes!!!!!!")
    hasher = DomainSeparatedHasher(b"idem-unit-hash-key-32-bytes!!!!!!")
    idem = InMemoryIdempotencyStore(lease_seconds=TEST_LEASE_SECONDS)
    repo = InMemoryAppointmentRepository(idempotency_store=idem)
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
        patient_name="Unit Atomic",
        patient_dob=date(1990, 1, 1),
    )
    appt_id = booked.appointment.id
    token = booked.verification_token
    sess = hasher.hash_session_ref("unit-sess")

    for route, key, action in (
        ("POST /v1/appointments/{id}:confirm", "k-confirm", "confirmed"),
        ("PATCH /v1/appointments/{id}", "k-reschedule", "rescheduled"),
        ("POST /v1/appointments/{id}:cancel", "k-cancel", "cancelled"),
    ):
        scope = IdempotencyScope(caller="gw", session_ref_hash=sess, route=route, key=key)
        req_hash = hasher.hash_request_payload({"key": key})
        acq_a = await idem.acquire(scope=scope, request_hash=req_hash, now=now)
        assert acq_a.lease_token is not None
        await asyncio.sleep(TEST_LEASE_SECONDS + 0.1)
        acq_b = await idem.acquire(
            scope=scope,
            request_hash=req_hash,
            now=now + timedelta(seconds=IDEMPOTENCY_LEASE_SECONDS + 1),
        )
        assert acq_b.lease_token is not None
        current = await repo.get_by_id(appt_id)
        assert current is not None
        stale_comp = IdempotencyCompletion(
            scope=scope, lease_token=acq_a.lease_token, http_status=200, event_type=action, now=now
        )
        active_comp = IdempotencyCompletion(
            scope=scope, lease_token=acq_b.lease_token, http_status=200, event_type=action, now=now
        )

        if action == "confirmed":
            uc_c = ConfirmAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)
            with pytest.raises(IdempotencyLeaseLostError):
                await uc_c.execute(
                    appointment_id=appt_id,
                    verification_token=token,
                    expected_version=current.version,
                    idempotency_completion=stale_comp,
                )
            await uc_c.execute(
                appointment_id=appt_id,
                verification_token=token,
                expected_version=current.version,
                idempotency_completion=active_comp,
            )
        elif action == "rescheduled":
            uc_r = RescheduleAppointment(
                repo=repo,
                catalog=catalog,
                clock=clock,
                slot_signer=slot_signer,
                appointment_signer=appt_signer,
            )
            with pytest.raises(IdempotencyLeaseLostError):
                await uc_r.execute(
                    appointment_id=appt_id,
                    slot_id=avail.slots[1].slot_id,
                    verification_token=token,
                    expected_version=current.version,
                    idempotency_completion=stale_comp,
                )
            await uc_r.execute(
                appointment_id=appt_id,
                slot_id=avail.slots[1].slot_id,
                verification_token=token,
                expected_version=current.version,
                idempotency_completion=active_comp,
            )
        else:
            uc_x = CancelAppointment(repo=repo, clock=clock, appointment_signer=appt_signer)
            with pytest.raises(IdempotencyLeaseLostError):
                await uc_x.execute(
                    appointment_id=appt_id,
                    verification_token=token,
                    expected_version=current.version,
                    idempotency_completion=stale_comp,
                )
            await uc_x.execute(
                appointment_id=appt_id,
                verification_token=token,
                expected_version=current.version,
                idempotency_completion=active_comp,
            )

        replay = await idem.acquire(
            scope=scope, request_hash=req_hash, now=now + timedelta(seconds=20)
        )
        assert replay.acquired is False
        assert replay.record.status is IdempotencyStatus.COMPLETED
        assert replay.record.event_type == action


@pytest.mark.unit
async def test_in_memory_idempotency_lease_expires_on_real_time_even_with_a_frozen_clock() -> None:
    """F-05: with CLINIC_CLOCK_OVERRIDE the injected `now` never moves, so the lease must run on
    the store's own clock or a crashed request would block its key forever."""
    hasher = DomainSeparatedHasher(b"test-master-hmac-key-32-bytes!!!!")
    frozen = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
    scope = IdempotencyScope(
        caller="gateway-sa",
        session_ref_hash=hasher.hash_session_ref("sess-frozen"),
        route="POST /v1/appointments",
        key="idem-frozen",
    )
    req_hash = hasher.hash_request_payload({"slot_id": "slot-1"})
    store = InMemoryIdempotencyStore(lease_seconds=TEST_LEASE_SECONDS)

    first = await store.acquire(scope=scope, request_hash=req_hash, now=frozen)
    assert first.acquired is True
    with pytest.raises(IdempotencyInProgressError):
        await store.acquire(scope=scope, request_hash=req_hash, now=frozen)

    await asyncio.sleep(TEST_LEASE_SECONDS + 0.1)
    takeover = await store.acquire(scope=scope, request_hash=req_hash, now=frozen)
    assert takeover.acquired is True
    assert takeover.lease_token != first.lease_token
