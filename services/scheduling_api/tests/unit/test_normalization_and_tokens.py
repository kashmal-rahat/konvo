"""Unit tests for patient/code normalization, UUIDv7, confirmation codes, and HMAC tokens."""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from riverbend_contracts import CONFIRMATION_CODE_PATTERN, AppointmentTypeId, ErrorCode
from scheduling_api.adapters.code_generator import (
    CrockfordCodeGenerator,
    generate_confirmation_code,
)
from scheduling_api.adapters.id_generator import Uuid7IdGenerator
from scheduling_api.domain.errors import (
    InvalidSlotIdError,
    SlotExpiredError,
    ValidationDomainError,
    VerificationExpiredError,
    VerificationFailedError,
)
from scheduling_api.domain.normalization import (
    generate_uuid7,
    is_valid_confirmation_code,
    normalize_confirmation_code,
    normalize_patient_name,
)
from scheduling_api.domain.tokens import (
    AppointmentTokenSigner,
    SlotTokenSigner,
)

DENVER = ZoneInfo("America/Denver")
SLOT_SECRET = b"test-slot-hmac-secret-key-32bytes"
APPT_SECRET = b"test-appt-hmac-secret-key-32bytes"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Alice Smith", "alice smith"),
        ("  ALICE   MARIE   SMITH  ", "alice marie smith"),
        ("José  García", "jose garcia"),
        ("Renée Müller-O'Connor", "renee muller-o'connor"),
        ("\tZoë\n  Chloé ", "zoe chloe"),
    ],
)
def test_normalize_patient_name(raw: str, expected: str) -> None:
    """Normalization folds case, strips diacritics, and collapses whitespace."""
    assert normalize_patient_name(raw) == expected


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
def test_normalize_patient_name_rejects_empty(raw: str) -> None:
    """Blank names are rejected with ValidationDomainError."""
    with pytest.raises(ValidationDomainError) as exc_info:
        normalize_patient_name(raw)
    assert exc_info.value.code is ErrorCode.VALIDATION_ERROR


@pytest.mark.unit
def test_confirmation_code_normalization_and_validation() -> None:
    """Confirmation codes strip separators, uppercase, and enforce Crockford Base32."""
    assert normalize_confirmation_code(" 7kq4-m2xd ") == "7KQ4M2XD"
    assert is_valid_confirmation_code("7KQ4M2XD") is True
    assert is_valid_confirmation_code("7KQ4-M2XD") is False  # unnormalized
    assert is_valid_confirmation_code("ILOU1234") is False  # excluded letters
    assert is_valid_confirmation_code("7KQ4M2X") is False  # too short


@pytest.mark.unit
def test_generate_uuid7_is_version_7_and_time_ordered() -> None:
    """UUIDv7 uses version 7, RFC 4122/9562 variant, deterministic bytes, and monotonic time."""
    t1 = datetime(2026, 12, 1, 16, 0, 0, tzinfo=UTC)
    t2 = t1 + timedelta(seconds=1)
    fixed_rand = b"\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a"
    u1 = generate_uuid7(t1, fixed_rand)
    u2 = generate_uuid7(t2, fixed_rand)

    assert u1.version == 7
    assert u2.version == 7
    assert u1 < u2
    assert u1 == generate_uuid7(t1, fixed_rand)

    # Secrets-backed adapter produces valid v7 UUIDs
    adapter = Uuid7IdGenerator()
    a1 = adapter.generate(t1)
    a2 = adapter.generate(t2)
    assert a1.version == 7
    assert a2.version == 7
    assert a1 < a2

    with pytest.raises(ValidationDomainError):
        generate_uuid7(datetime(2026, 12, 1, 16, 0, 0), fixed_rand)  # noqa: DTZ001
    with pytest.raises(ValidationDomainError):
        generate_uuid7(t1, b"short")


@pytest.mark.unit
def test_crockford_code_generator_matches_pattern() -> None:
    """Generated confirmation codes match the 8-char Crockford Base32 pattern."""
    gen = CrockfordCodeGenerator()
    pattern = re.compile(CONFIRMATION_CODE_PATTERN)
    codes = {gen.generate() for _ in range(100)}
    codes.add(generate_confirmation_code())

    assert len(codes) >= 99
    for code in codes:
        assert pattern.match(code) is not None
        assert not any(ch in code for ch in "ILOU")


@pytest.mark.unit
def test_slot_token_signer_roundtrip_unscoped_and_scoped() -> None:
    """SlotTokenSigner signs and verifies both unscoped and appointment-scoped slots."""
    signer = SlotTokenSigner(SLOT_SECRET, ttl_seconds=900)
    now = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
    starts_at = datetime(2026, 12, 2, 10, 0, tzinfo=DENVER)
    appt_id = UUID("01930000-0000-7000-8000-000000000099")

    unscoped = signer.sign(
        type_id=AppointmentTypeId.FOLLOW_UP,
        starts_at=starts_at,
        now=now,
    )
    payload_unscoped = signer.verify(unscoped, now=now + timedelta(minutes=5))
    assert payload_unscoped.type_id is AppointmentTypeId.FOLLOW_UP
    assert payload_unscoped.starts_at == starts_at.astimezone(UTC)
    assert payload_unscoped.for_appointment_id is None

    scoped = signer.sign(
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        starts_at=starts_at,
        now=now,
        for_appointment_id=appt_id,
    )
    payload_scoped = signer.verify(scoped, now=now + timedelta(minutes=14, seconds=59))
    assert payload_scoped.type_id is AppointmentTypeId.ANNUAL_PHYSICAL
    assert payload_scoped.for_appointment_id == appt_id


@pytest.mark.unit
def test_slot_token_signer_rejects_expired_tampered_and_malformed() -> None:
    """Expired slots raise SlotExpiredError; tampered/malformed raise InvalidSlotIdError."""
    signer = SlotTokenSigner(SLOT_SECRET, ttl_seconds=900)
    other_signer = SlotTokenSigner(b"different-secret-key-32-bytes!!!!", ttl_seconds=900)
    now = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
    starts_at = datetime(2026, 12, 2, 10, 0, tzinfo=DENVER)
    token = signer.sign(type_id=AppointmentTypeId.LAB_WORK, starts_at=starts_at, now=now)

    # Exact expiry boundary fails with SlotExpiredError
    with pytest.raises(SlotExpiredError) as exp_exc:
        signer.verify(token, now=now + timedelta(minutes=15))
    assert exp_exc.value.code is ErrorCode.SLOT_EXPIRED

    # Wrong key fails with InvalidSlotIdError
    with pytest.raises(InvalidSlotIdError) as key_exc:
        other_signer.verify(token, now=now)
    assert key_exc.value.code is ErrorCode.INVALID_SLOT_ID

    # Tampered, malformed, non-ASCII, or oversized tokens fail cleanly with InvalidSlotIdError
    payload_b64, sig_b64 = token.split(".")
    tampered_sig = f"{payload_b64}.{sig_b64[:-1]}{'A' if sig_b64[-1] != 'A' else 'B'}"
    for bad in (
        "",
        "no-dot",
        "a.b.c",
        "!!!.!!!",
        tampered_sig,
        "é.abc",
        f"{'a' * 1020}.{'b' * 10}",
    ):
        with pytest.raises(InvalidSlotIdError):
            signer.verify(bad, now=now)

    # Craft a validly signed token with corrupt JSON/schema to prove payload validation
    def _forge(raw_bytes: bytes) -> str:
        import hashlib
        import hmac

        p_b64 = base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")
        tag = hmac.new(SLOT_SECRET, b"slot:v1:" + p_b64.encode("ascii"), hashlib.sha256).digest()
        t_b64 = base64.urlsafe_b64encode(tag).rstrip(b"=").decode("ascii")
        return f"{p_b64}.{t_b64}"

    bad_payloads = [
        b"not-json",
        json.dumps(["not-a-dict"]).encode(),
        json.dumps({"v": 2, "t": "lab-work", "s": starts_at.isoformat(), "e": 9999999999}).encode(),
        json.dumps(
            {"v": True, "t": "lab-work", "s": starts_at.isoformat(), "e": 9999999999}
        ).encode(),
        json.dumps({"v": 1, "t": 123, "s": starts_at.isoformat(), "e": 9999999999}).encode(),
        json.dumps({"v": 1, "t": "unknown", "s": starts_at.isoformat(), "e": 9999999999}).encode(),
        json.dumps({"v": 1, "t": "lab-work", "s": "not-a-date", "e": 9999999999}).encode(),
        json.dumps({"v": 1, "t": "lab-work", "s": "2026-12-02T10:00:00", "e": 9999999999}).encode(),
        json.dumps(
            {"v": 1, "t": "lab-work", "s": starts_at.isoformat(), "e": "not-int", "f": None}
        ).encode(),
        json.dumps(
            {"v": 1, "t": "lab-work", "s": starts_at.isoformat(), "e": 9999999999, "f": "bad-uuid"}
        ).encode(),
    ]
    for raw_payload in bad_payloads:
        with pytest.raises(InvalidSlotIdError):
            signer.verify(_forge(raw_payload), now=now)


@pytest.mark.unit
def test_slot_token_signer_constructor_and_naive_datetime_guards() -> None:
    """Constructor rejects empty keys and non-positive TTL; methods reject naive datetimes."""
    with pytest.raises(ValidationDomainError):
        SlotTokenSigner(b"")
    with pytest.raises(ValidationDomainError):
        SlotTokenSigner(SLOT_SECRET, ttl_seconds=0)

    signer = SlotTokenSigner(SLOT_SECRET)
    aware = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    naive = datetime(2026, 12, 1, 9, 0)  # noqa: DTZ001

    with pytest.raises(ValidationDomainError):
        signer.sign(type_id=AppointmentTypeId.LAB_WORK, starts_at=naive, now=aware)
    with pytest.raises(ValidationDomainError):
        signer.sign(type_id=AppointmentTypeId.LAB_WORK, starts_at=aware, now=naive)
    with pytest.raises(ValidationDomainError):
        signer.verify("a.b", now=naive)


@pytest.mark.unit
def test_appointment_token_signer_distinguishes_expired_vs_failed() -> None:
    """Expired token returns verification_expired; bad/wrong-scope returns verification_failed."""
    signer = AppointmentTokenSigner(APPT_SECRET, ttl_seconds=900)
    other_signer = AppointmentTokenSigner(b"another-secret-key-32-bytes!!!!!!", ttl_seconds=900)
    now = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
    appt_a = UUID("01930000-0000-7000-8000-000000000011")
    appt_b = UUID("01930000-0000-7000-8000-000000000022")

    token, expires_at = signer.sign(appointment_id=appt_a, now=now)
    assert expires_at == now.astimezone(UTC) + timedelta(minutes=15)

    verified = signer.verify(
        token,
        expected_appointment_id=appt_a,
        now=now + timedelta(minutes=14, seconds=59),
    )
    assert verified.appointment_id == appt_a
    assert verified.expires_at == expires_at

    # Expired token for matching appointment -> VerificationExpiredError
    with pytest.raises(VerificationExpiredError) as exp_exc:
        signer.verify(token, expected_appointment_id=appt_a, now=now + timedelta(minutes=15))
    assert exp_exc.value.code is ErrorCode.VERIFICATION_EXPIRED

    # Replay grace (F-03): an expired token is accepted only within the grace, and a wrong
    # scope is still rejected inside it.
    in_grace = signer.verify(
        token,
        expected_appointment_id=appt_a,
        now=now + timedelta(minutes=15, seconds=29),
        expiry_grace=timedelta(seconds=30),
    )
    assert in_grace.appointment_id == appt_a
    with pytest.raises(VerificationExpiredError):
        signer.verify(
            token,
            expected_appointment_id=appt_a,
            now=now + timedelta(minutes=15, seconds=30),
            expiry_grace=timedelta(seconds=30),
        )
    with pytest.raises(VerificationFailedError):
        signer.verify(
            token,
            expected_appointment_id=appt_b,
            now=now + timedelta(minutes=15, seconds=1),
            expiry_grace=timedelta(seconds=30),
        )

    # Wrong appointment scope -> VerificationFailedError even if token is also expired
    with pytest.raises(VerificationFailedError) as scope_exc:
        signer.verify(token, expected_appointment_id=appt_b, now=now + timedelta(minutes=20))
    assert scope_exc.value.code is ErrorCode.VERIFICATION_FAILED

    # Wrong key, malformed, non-ASCII, or oversized token -> VerificationFailedError
    with pytest.raises(VerificationFailedError):
        other_signer.verify(token, expected_appointment_id=appt_a, now=now)
    for bad in ("", "malformed", "a.b.c", "bad.sig", "é.abc", f"{'a' * 1020}.{'b' * 10}"):
        with pytest.raises(VerificationFailedError):
            signer.verify(bad, expected_appointment_id=appt_a, now=now)

    # Validly signed corrupt payloads (including boolean v=True) -> VerificationFailedError
    def _forge(raw_bytes: bytes) -> str:
        import hashlib
        import hmac

        p_b64 = base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")
        tag = hmac.new(APPT_SECRET, b"appt:v1:" + p_b64.encode("ascii"), hashlib.sha256).digest()
        t_b64 = base64.urlsafe_b64encode(tag).rstrip(b"=").decode("ascii")
        return f"{p_b64}.{t_b64}"

    for raw_payload in (
        b"not-json",
        json.dumps(["list"]).encode(),
        json.dumps({"v": 2, "a": str(appt_a), "e": 9999999999}).encode(),
        json.dumps({"v": True, "a": str(appt_a), "e": 9999999999}).encode(),
        json.dumps({"v": 1, "a": "not-uuid", "e": 9999999999}).encode(),
        json.dumps({"v": 1, "a": str(appt_a), "e": True}).encode(),
    ):
        with pytest.raises(VerificationFailedError):
            signer.verify(_forge(raw_payload), expected_appointment_id=appt_a, now=now)


@pytest.mark.unit
def test_appointment_token_signer_constructor_and_naive_guards() -> None:
    """AppointmentTokenSigner validates secret key, TTL, and tz-aware datetimes."""
    with pytest.raises(ValidationDomainError):
        AppointmentTokenSigner(b"")
    with pytest.raises(ValidationDomainError):
        AppointmentTokenSigner(APPT_SECRET, ttl_seconds=-1)

    signer = AppointmentTokenSigner(APPT_SECRET)
    appt_id = UUID("01930000-0000-7000-8000-000000000011")
    naive = datetime(2026, 12, 1, 9, 0)  # noqa: DTZ001

    with pytest.raises(ValidationDomainError):
        signer.sign(appointment_id=appt_id, now=naive)
    with pytest.raises(ValidationDomainError):
        signer.verify("a.b", expected_appointment_id=appt_id, now=naive)
