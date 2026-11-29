"""Unit tests for shared scheduling, clinic, and chat contract DTOs."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from riverbend_contracts import (
    AppointmentSlot,
    AppointmentStatus,
    AppointmentSummary,
    AppointmentTypeId,
    AppointmentWithToken,
    AvailabilityResponse,
    BookAppointmentRequest,
    ChatActionEventInput,
    ChatActionEventType,
    ChatDoneSsePayload,
    ChatHistoryItem,
    ChatHistoryResponse,
    ChatMessageRequest,
    ChatMessageTextInput,
    ChatSessionCreateRequest,
    ChatSessionResponse,
    ChatSseEventType,
    ClinicInfoResponse,
    CreateHandoffRequest,
    DayAvailabilitySummary,
    DayHours,
    ErrorCode,
    HandoffResponse,
    HandoffStatus,
    HealthResponse,
    HospitalInfo,
    InsuranceCheckResponse,
    InsuranceStatus,
    OfficeHours,
    PatientInput,
    PendingActionSummary,
    PendingActionType,
    ReplaceAppointmentRequest,
    ReplaceAppointmentResponse,
    RescheduleAppointmentRequest,
    SearchAppointmentsRequest,
    SeedData,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"


@pytest.mark.unit
def test_reschedule_request_forbids_type_id() -> None:
    """Invariant #2: PATCH reschedule schema must omit type_id and reject extras."""
    valid = RescheduleAppointmentRequest(slot_id="signed-slot-token")
    assert valid.slot_id == "signed-slot-token"

    with pytest.raises(ValidationError):
        RescheduleAppointmentRequest.model_validate(
            {"slot_id": "signed-slot-token", "type_id": "annual-physical"}
        )


@pytest.mark.unit
def test_patient_input_trims_whitespace_and_rejects_blank_name() -> None:
    patient = PatientInput(name="  Jane Doe  ", dob=date(1985, 4, 12))
    assert patient.name == "Jane Doe"

    with pytest.raises(ValidationError):
        PatientInput(name="   ", dob=date(1985, 4, 12))


@pytest.mark.unit
def test_pii_is_redacted_from_validation_errors_and_repr() -> None:
    """PII values must never echo in ValidationError messages or object repr()."""
    with pytest.raises(ValidationError) as exc_patient:
        PatientInput.model_validate({"name": "Jane Secret", "dob": "1985-99-99"})
    assert "Jane Secret" not in str(exc_patient.value)
    assert "1985-99-99" not in str(exc_patient.value)

    with pytest.raises(ValidationError) as exc_book:
        BookAppointmentRequest.model_validate(
            {
                "slot_id": "",
                "patient": {"name": "Alex Private", "dob": "1990-06-15"},
            }
        )
    assert "Alex Private" not in str(exc_book.value)
    assert "1990-06-15" not in str(exc_book.value)

    with pytest.raises(ValidationError) as exc_search:
        SearchAppointmentsRequest.model_validate(
            {"code": "7KQ4M2XD", "name": "Morgan Hidden", "dob": "1977-03-04"}
        )
    assert "7KQ4M2XD" not in str(exc_search.value)
    assert "Morgan Hidden" not in str(exc_search.value)
    assert "1977-03-04" not in str(exc_search.value)

    patient = PatientInput(name="Jane Secret", dob=date(1985, 4, 12))
    assert "Jane Secret" not in repr(patient)
    assert "1985" not in repr(patient)

    search_code = SearchAppointmentsRequest(code="7KQ4M2XD")
    assert "7KQ4M2XD" not in repr(search_code)

    search_identity = SearchAppointmentsRequest(name="Jane Secret", dob=date(1985, 4, 12))
    assert "Jane Secret" not in repr(search_identity)
    assert "1985" not in repr(search_identity)


@pytest.mark.unit
def test_search_appointments_request_requires_either_code_or_name_and_dob() -> None:
    by_code = SearchAppointmentsRequest(code="7KQ4M2XD")
    assert by_code.code == "7KQ4M2XD"
    assert by_code.name is None
    assert by_code.dob is None

    by_identity = SearchAppointmentsRequest(
        name="Jane Doe",
        dob=date(1985, 4, 12),
        include_recent=True,
    )
    assert by_identity.name == "Jane Doe"
    assert by_identity.include_recent is True

    # Neither provided
    with pytest.raises(ValidationError):
        SearchAppointmentsRequest()

    # Partial identity
    with pytest.raises(ValidationError):
        SearchAppointmentsRequest(name="Jane Doe")

    with pytest.raises(ValidationError):
        SearchAppointmentsRequest(dob=date(1985, 4, 12))

    # Both code and name+dob provided
    with pytest.raises(ValidationError):
        SearchAppointmentsRequest(code="7KQ4M2XD", name="Jane Doe", dob=date(1985, 4, 12))

    # Non-string code value
    with pytest.raises(ValidationError):
        SearchAppointmentsRequest.model_validate({"code": 12345678})


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_code", "normalized"),
    [
        ("7KQ4M2XD", "7KQ4M2XD"),
        ("7kq4-m2xd", "7KQ4M2XD"),
        ("  7kq4 m2xd  ", "7KQ4M2XD"),
        # Crockford decoding of look-alikes a patient may type (F-09): O->0, I/L->1
        ("7KQ4-M2XO", "7KQ4M2X0"),
        ("7kq4m2xi", "7KQ4M2X1"),
        ("7KQ4 M2XL", "7KQ4M2X1"),
    ],
)
def test_confirmation_code_normalizes_crockford_base32_on_search(
    raw_code: str,
    normalized: str,
) -> None:
    req = SearchAppointmentsRequest(code=raw_code)
    assert req.code == normalized


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_code",
    [
        "7KQ4M2X",  # too short (7 chars)
        "7KQ4M2XD9",  # too long (9 chars)
        "7KQ4M2XI",  # 'I' forbidden in Crockford base32
        "7KQ4M2XL",  # 'L' forbidden in Crockford base32
        "7KQ4M2XO",  # 'O' forbidden in Crockford base32
        "7KQ4M2XU",  # 'U' forbidden in Crockford base32
        "7KQ4!2XD",  # punctuation
    ],
)
def test_confirmation_code_rejects_invalid_crockford_base32(bad_code: str) -> None:
    # Patient-typed search input decodes the I/L/O look-alikes; every other bad code is rejected.
    if bad_code[-1] not in "ILO":
        with pytest.raises(ValidationError):
            SearchAppointmentsRequest(code=bad_code)

    # Server-issued codes stay strict: a look-alike letter is never a valid stored code.
    with pytest.raises(ValidationError):
        AppointmentSummary(
            id=uuid4(),
            confirmation_code=bad_code,
            type_id=AppointmentTypeId.FOLLOW_UP,
            type_name="Follow-up Visit",
            duration_minutes=30,
            starts_at=datetime(2026, 12, 8, 17, 0, tzinfo=UTC),
            ends_at=datetime(2026, 12, 8, 17, 30, tzinfo=UTC),
            status=AppointmentStatus.BOOKED,
            is_past=False,
            version=1,
        )


@pytest.mark.unit
def test_slot_and_availability_require_timezone_aware_datetimes() -> None:
    starts = datetime(2026, 12, 8, 17, 0, tzinfo=UTC)
    ends = datetime(2026, 12, 8, 17, 45, tzinfo=UTC)

    slot = AppointmentSlot(
        slot_id="signed-slot-1",
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        starts_at=starts,
        ends_at=ends,
        duration_minutes=45,
        display_label="Tue Dec 8, 10:00 AM MST",
    )
    availability = AvailabilityResponse(
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        time_zone="America/Denver",
        days=[
            DayAvailabilitySummary(
                date=date(2026, 12, 8),
                open_slots=4,
                first_start=starts,
                last_start=starts,
            )
        ],
        slots=[slot],
        next_cursor="cursor-2",
    )

    round_tripped = AvailabilityResponse.model_validate_json(availability.model_dump_json())
    assert round_tripped == availability

    # Naive datetime must be rejected
    with pytest.raises(ValidationError):
        AppointmentSlot(
            slot_id="signed-slot-1",
            type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
            starts_at=datetime(2026, 12, 8, 10, 0),  # noqa: DTZ001
            ends_at=ends,
            duration_minutes=45,
            display_label="Tue Dec 8, 10:00 AM MST",
        )


@pytest.mark.unit
def test_clinic_validation_and_snake_case_api_serialization() -> None:
    """Seed camelCase inputs must validate strictly and serialize as pure snake_case."""
    seed = SeedData.model_validate_json(SEED_PATH.read_bytes())
    clinic_response = ClinicInfoResponse(
        hospital=seed.hospital,
        office_hours=seed.office_hours,
        faq=seed.faq,
    )

    # FastAPI defaults to response_model_by_alias=True; output must still be snake_case.
    dumped = clinic_response.model_dump(mode="json", by_alias=True)
    assert "time_zone" in dumped["hospital"]
    assert "timeZone" not in dumped["hospital"]
    assert "public_transit" in dumped["hospital"]
    assert "publicTransit" not in dumped["hospital"]
    assert "postal_code" in dumped["hospital"]["address"]
    assert "postalCode" not in dumped["hospital"]["address"]
    assert "closed_dates" in dumped["office_hours"]
    assert "closedDates" not in dumped["office_hours"]
    assert dumped["office_hours"]["closed_dates"] == ["2026-12-25", "2027-01-01"]

    # DayHours validation: invalid clock time or open >= close
    with pytest.raises(ValidationError):
        DayHours.model_validate({"open": "25:00", "close": "26:00"})
    with pytest.raises(ValidationError):
        DayHours(open=time(17, 0), close=time(8, 0))
    with pytest.raises(ValidationError):
        DayHours(open=time(8, 0), close=time(8, 0))

    # OfficeHours closed_dates must be valid calendar dates
    with pytest.raises(ValidationError):
        OfficeHours.model_validate({"closedDates": ["2026-02-30"], "notes": "Closed"})

    # HospitalInfo time_zone must be a valid IANA zone
    bad_hospital = seed.hospital.model_dump()
    bad_hospital["time_zone"] = "Mars/Olympus_Mons"
    with pytest.raises(ValidationError):
        HospitalInfo.model_validate(bad_hospital)


@pytest.mark.unit
def test_booking_and_replace_dto_round_trip() -> None:
    book_req = BookAppointmentRequest(
        slot_id="signed-slot-1",
        patient=PatientInput(name="Alex Rivera", dob=date(1990, 6, 15)),
    )
    assert BookAppointmentRequest.model_validate_json(book_req.model_dump_json()) == book_req

    replace_req = ReplaceAppointmentRequest(slot_id="scoped-slot-2")
    assert replace_req.slot_id == "scoped-slot-2"

    now = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
    old_appt = AppointmentSummary(
        id=uuid4(),
        confirmation_code="7KQ4M2XD",
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        duration_minutes=30,
        starts_at=datetime(2026, 12, 8, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 8, 17, 30, tzinfo=UTC),
        status=AppointmentStatus.CANCELLED,
        is_past=False,
        version=2,
    )
    new_appt = AppointmentSummary(
        id=uuid4(),
        confirmation_code="9NP2R4TB",
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        type_name="Annual Physical",
        duration_minutes=45,
        starts_at=datetime(2026, 12, 8, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 8, 17, 45, tzinfo=UTC),
        status=AppointmentStatus.BOOKED,
        is_past=False,
        version=1,
    )
    assert "9NP2R4TB" not in repr(new_appt)

    with_token = AppointmentWithToken(
        appointment=new_appt,
        verification_token="hmac-token",
        verification_token_expires_at=now,
    )
    assert "hmac-token" not in repr(with_token)
    assert AppointmentWithToken.model_validate_json(with_token.model_dump_json()) == with_token

    replaced = ReplaceAppointmentResponse(
        cancelled_appointment=old_appt,
        new_appointment=new_appt,
        verification_token="hmac-token-new",
        verification_token_expires_at=now,
    )
    assert "hmac-token-new" not in repr(replaced)
    assert ReplaceAppointmentResponse.model_validate_json(replaced.model_dump_json()) == replaced


@pytest.mark.unit
def test_insurance_handoff_health_and_chat_dtos() -> None:
    insurance = InsuranceCheckResponse(
        status=InsuranceStatus.AMBIGUOUS,
        query="Medicaid",
        matched_plan=None,
        candidates=["Colorado Medicaid (Health First Colorado)"],
        notes="Only Colorado Medicaid is accepted.",
    )
    assert InsuranceCheckResponse.model_validate_json(insurance.model_dump_json()) == insurance

    handoff_req = CreateHandoffRequest(reason="Coverage verification question")
    assert handoff_req.conversation_ref is None

    handoff_resp = HandoffResponse(
        id=uuid4(),
        reason=handoff_req.reason,
        status=HandoffStatus.RECORDED,
        created_at=datetime(2026, 12, 1, 16, 0, tzinfo=UTC),
        clinic_phone="(303) 555-0142",
        office_hours_summary=(
            "Mon-Wed, Fri 8:00 AM-5:00 PM; Thu 8:00 AM-7:00 PM; Sat 9:00 AM-1:00 PM"
        ),
    )
    assert HandoffResponse.model_validate_json(handoff_resp.model_dump_json()) == handoff_resp

    health = HealthResponse(status="ok", service="scheduling-api")
    assert health.status == "ok"

    class _MessageEnvelope(BaseModel):
        payload: ChatMessageRequest

    text_msg = _MessageEnvelope.model_validate({"payload": {"text": "Do you take Aetna?"}}).payload
    assert isinstance(text_msg, ChatMessageTextInput)
    assert text_msg.text == "Do you take Aetna?"
    assert _MessageEnvelope.model_validate({"payload": text_msg}).payload == text_msg

    action_msg = _MessageEnvelope.model_validate(
        {"payload": {"event": "confirm", "pending_action_id": "pa-123"}}
    ).payload
    assert isinstance(action_msg, ChatActionEventInput)
    assert action_msg.event is ChatActionEventType.CONFIRM
    assert _MessageEnvelope.model_validate({"payload": action_msg}).payload == action_msg

    with pytest.raises(ValidationError):
        _MessageEnvelope.model_validate({"payload": {"unknown": "payload"}})

    with pytest.raises(ValidationError):
        _MessageEnvelope.model_validate(
            {"payload": {"text": "hi", "event": "confirm", "pending_action_id": "pa-123"}}
        )

    with pytest.raises(ValidationError):
        _MessageEnvelope.model_validate({"payload": "not-a-dict"})

    pending = PendingActionSummary(
        pending_action_id="pa-123",
        action_type=PendingActionType.BOOK,
        readback="Book Follow-up Visit on Tue Dec 8 at 10:00 AM MST?",
        expires_at=datetime(2026, 12, 1, 16, 10, tzinfo=UTC),
    )
    with pytest.raises(ValidationError):
        PendingActionSummary.model_validate(
            {
                "pending_action_id": "pa-123",
                "action_type": "arbitrary_unknown_action",
                "readback": "Invalid action",
                "expires_at": "2026-12-01T16:10:00Z",
            }
        )

    history = ChatHistoryResponse(
        messages=[
            ChatHistoryItem(
                role="user",
                text="Hello",
                timestamp=datetime(2026, 12, 1, 16, 0, tzinfo=UTC),
            )
        ],
        pending_action=pending,
    )
    assert ChatHistoryResponse.model_validate_json(history.model_dump_json()) == history

    session = ChatSessionResponse(session_active=True, idle_timeout_seconds=900)
    assert session.idle_timeout_seconds == 900
    assert {e.value for e in ChatSseEventType} == {
        "token",
        "slots",
        "pending_action",
        "handoff",
        "done",
        "error",
    }


@pytest.mark.unit
def test_chat_session_create_request_and_access_code_error_codes() -> None:
    """M8.5: ChatSessionCreateRequest hides code in repr/errors and forbids extras."""
    assert ErrorCode.ACCESS_CODE_REQUIRED.value == "access_code_required"
    assert ErrorCode.ACCESS_CODE_INVALID.value == "access_code_invalid"

    req = ChatSessionCreateRequest(access_code="  TEST-CODE-0000-0000  ")
    assert req.access_code == "TEST-CODE-0000-0000"
    assert "TEST-CODE-0000-0000" not in repr(req)

    with pytest.raises(ValidationError) as exc_extra:
        ChatSessionCreateRequest.model_validate(
            {"access_code": "SECRET-CODE-1234", "extra_field": "nope"}
        )
    assert "SECRET-CODE-1234" not in str(exc_extra.value)

    oversized = "A" * 65
    with pytest.raises(ValidationError) as exc_long:
        ChatSessionCreateRequest.model_validate({"access_code": oversized})
    assert oversized not in str(exc_long.value)

    with pytest.raises(ValidationError):
        ChatSessionCreateRequest.model_validate({"access_code": "   "})


@pytest.mark.unit
def test_chat_done_sse_payload_contract() -> None:
    """ChatDoneSsePayload serializes pending_active, excludes None optionals, forbids extras."""
    minimal = ChatDoneSsePayload()
    assert minimal.degraded is False
    assert minimal.pending_active is False
    assert minimal.banner is None
    assert minimal.outcome is None
    assert minimal.model_dump(mode="json", exclude_none=True) == {
        "degraded": False,
        "pending_active": False,
    }

    rich = ChatDoneSsePayload(
        degraded=True,
        pending_active=True,
        banner="Temporarily unavailable.",
        outcome={"status": "succeeded", "confirmation_code": "7KQ4M2XD"},
    )
    assert rich.model_dump(mode="json", exclude_none=True) == {
        "degraded": True,
        "pending_active": True,
        "banner": "Temporarily unavailable.",
        "outcome": {"status": "succeeded", "confirmation_code": "7KQ4M2XD"},
    }

    with pytest.raises(ValidationError):
        ChatDoneSsePayload.model_validate({"degraded": False, "pending_active": False, "extra": 1})


def test_default_booking_horizon_is_sixty_days() -> None:
    """The shared booking-window default is 60 days (owner decision, 2026-11-29)."""
    from riverbend_contracts import DEFAULT_BOOKING_HORIZON_DAYS

    assert DEFAULT_BOOKING_HORIZON_DAYS == 60
