"""Unit tests for riverbend_agent.state and riverbend_agent.pending."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest

from riverbend_agent.pending import (
    PendingActionIntegrityError,
    PendingActionSealer,
    create_book_pending_action,
    create_cancel_pending_action,
    create_reschedule_pending_action,
)
from riverbend_agent.state import (
    LastActionOutcome,
    clear_verification_token,
    get_channel,
    get_last_action_outcome,
    get_offered_slot,
    get_offered_slot_ids,
    get_pending_action,
    get_temp_instruction_hash,
    get_temp_last_slots,
    get_temp_medical_advice_refusal,
    get_temp_request_context,
    get_turn_count,
    get_valid_verification_token,
    get_verification_token,
    increment_failed_verifications,
    increment_turn_count,
    mark_handoff_requested,
    read_session_state,
    record_offered_slots,
    reset_failed_verifications,
    set_channel,
    set_last_action_outcome,
    set_pending_action,
    set_temp_instruction_hash,
    set_temp_last_slots,
    set_temp_medical_advice_refusal,
    set_temp_request_context,
    store_verification_token,
)
from riverbend_contracts import AppointmentSlot, AppointmentTypeId, Channel, PendingActionType

from .conftest import APPT_ID_1, FROZEN_NOW, TEST_HMAC_KEY, make_slot_payload


def test_sealer_encrypts_and_binds_aad(sealer: PendingActionSealer) -> None:
    """Sealer encrypts patient PII with AES-256-GCM and rejects wrong AAD or wrong key."""
    aad = "pa-123:slot-abc"
    sealed = sealer.seal_patient(name="  Jane   Doe  ", dob=date(1990, 5, 14), aad=aad)
    assert sealed.startswith("v1.")
    assert "Jane" not in sealed
    assert "Doe" not in sealed
    assert "1990-05-14" not in sealed

    unsealed_name, unsealed_dob = sealer.unseal_patient(sealed, aad=aad)
    assert unsealed_name == "Jane Doe"
    assert unsealed_dob == date(1990, 5, 14)

    with pytest.raises(PendingActionIntegrityError):
        sealer.unseal_patient(sealed, aad="pa-123:different-slot")

    other_sealer = PendingActionSealer("different-secret-key-material-32-bytes!!")
    with pytest.raises(PendingActionIntegrityError):
        other_sealer.unseal_patient(sealed, aad=aad)

    with pytest.raises(PendingActionIntegrityError):
        sealer.unseal_patient("not-a-valid-token", aad=aad)


def test_book_pending_action_stores_zero_raw_pii_and_verifies_hash(
    sealer: PendingActionSealer,
) -> None:
    """Booking PendingAction hashes canonical args, expires after 10 min, and hides PII."""
    pending = create_book_pending_action(
        slot_id="slot-1",
        type_id=AppointmentTypeId.NEW_PATIENT,
        type_name="New Patient Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 18, 0, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        patient_name="Elena Alvarez",
        patient_dob=date(1985, 11, 22),
        sealer=sealer,
        now=FROZEN_NOW,
        proposed_at_turn=2,
        ttl_minutes=10,
    )

    serialized = json.dumps(pending.model_dump(mode="json"))
    assert "Elena" not in serialized
    assert "Alvarez" not in serialized
    assert "1985-11-22" not in serialized
    assert len(pending.args_hash) == 64
    assert pending.idempotency_key == f"pa-{pending.pending_action_id}"
    assert pending.verify_integrity(sealer)
    assert not pending.is_expired(FROZEN_NOW + timedelta(minutes=9, seconds=59))
    assert pending.is_expired(FROZEN_NOW + timedelta(minutes=10))

    summary = pending.to_summary()
    assert summary.pending_action_id == pending.pending_action_id
    assert summary.action_type == PendingActionType.BOOK
    assert "New Patient Visit" in summary.readback

    # Tampering with slot_id invalidates integrity check
    tampered = pending.model_copy(
        update={"args": pending.args.model_copy(update={"slot_id": "slot-999"})}
    )
    assert not tampered.verify_integrity(sealer)

    # Finding 4: args_hash must NOT be unkeyed SHA-256 over plaintext name/DOB
    import hashlib

    plaintext_payload = json.dumps(
        {
            "action_type": "book",
            "appointment_id": None,
            "expected_version": None,
            "patient_dob": "1985-11-22",
            "patient_name": "Elena Alvarez",
            "slot_id": "slot-1",
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    assert pending.args_hash != hashlib.sha256(plaintext_payload).hexdigest()

    # Tampering with sealed_patient_payload fails verify_integrity
    tampered_sealed = pending.model_copy(
        update={
            "args": pending.args.model_copy(
                update={"sealed_patient_payload": "v1.tampered-ciphertext"}
            )
        }
    )
    assert not tampered_sealed.verify_integrity(sealer)


def test_reschedule_and_cancel_pending_action_integrity() -> None:
    """Non-booking PendingActions verify hash without needing a sealer."""
    cancel = create_cancel_pending_action(
        appointment_id=APPT_ID_1,
        expected_version=2,
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 2, 16, 0, tzinfo=UTC),
        display_time="Wed Dec 2, 2026, 9:00 AM MST",
        advisory_note="Please cancel at least 24 hours in advance.",
        now=FROZEN_NOW,
        proposed_at_turn=3,
    )
    assert cancel.verify_integrity()
    assert cancel.advisory_note is not None

    tampered_cancel = cancel.model_copy(
        update={"args": cancel.args.model_copy(update={"expected_version": 99})}
    )
    assert not tampered_cancel.verify_integrity()

    reschedule = create_reschedule_pending_action(
        appointment_id=APPT_ID_1,
        expected_version=1,
        slot_id="slot-2",
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        original_starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        original_display_time="Thu Dec 3, 2026, 10:00 AM MST",
        new_starts_at=datetime(2026, 12, 4, 17, 0, tzinfo=UTC),
        new_ends_at=datetime(2026, 12, 4, 17, 30, tzinfo=UTC),
        new_display_time="Fri Dec 4, 2026, 10:00 AM MST",
        advisory_note=None,
        now=FROZEN_NOW,
        proposed_at_turn=4,
    )
    assert reschedule.verify_integrity()
    assert reschedule.action_type == PendingActionType.RESCHEDULE


def test_typed_session_state_accessors_and_temp_keys(sealer: PendingActionSealer) -> None:
    """All session state fields and temp: keys round-trip cleanly with zero raw PII."""
    raw_state: dict[str, object] = {}

    assert get_channel(raw_state) == Channel.WEB
    set_channel(raw_state, Channel.VOICE)
    assert get_channel(raw_state) == Channel.VOICE

    # Verification token lifecycle
    exp = FROZEN_NOW + timedelta(minutes=15)
    store_verification_token(raw_state, APPT_ID_1, "signed-token-1", exp)
    entry = get_verification_token(raw_state, APPT_ID_1)
    assert entry is not None
    assert entry.token == "signed-token-1"
    assert get_valid_verification_token(raw_state, APPT_ID_1, now=FROZEN_NOW) is not None
    assert (
        get_valid_verification_token(raw_state, APPT_ID_1, now=exp + timedelta(seconds=1)) is None
    )
    assert read_session_state(raw_state).has_active_verification(FROZEN_NOW)
    assert not read_session_state(raw_state).has_active_verification(exp + timedelta(seconds=1))

    clear_verification_token(raw_state, APPT_ID_1)
    assert get_verification_token(raw_state, APPT_ID_1) is None

    # Offered slots
    slot = AppointmentSlot.model_validate(make_slot_payload(slot_id="slot-xyz"))
    record_offered_slots(raw_state, [slot], for_appointment_id=APPT_ID_1)
    assert get_offered_slot_ids(raw_state) == ["slot-xyz"]
    offered = get_offered_slot(raw_state, "slot-xyz")
    assert offered is not None
    assert offered.for_appointment_id == APPT_ID_1

    # Counters & flags
    assert increment_failed_verifications(raw_state) == 1
    assert increment_failed_verifications(raw_state) == 2
    reset_failed_verifications(raw_state)
    assert read_session_state(raw_state).failed_verifications == 0

    assert get_turn_count(raw_state) == 0
    assert increment_turn_count(raw_state) == 1
    assert get_turn_count(raw_state) == 1

    mark_handoff_requested(raw_state)
    assert read_session_state(raw_state).handoff_requested is True

    # Pending action & last action outcome
    pending = create_book_pending_action(
        slot_id="slot-xyz",
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        patient_name="Sam Rivera",
        patient_dob=date(1992, 3, 4),
        sealer=sealer,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(raw_state, pending)
    loaded_pending = get_pending_action(raw_state)
    assert loaded_pending is not None
    assert loaded_pending.pending_action_id == pending.pending_action_id
    assert "Sam Rivera" not in json.dumps(raw_state)
    assert "1992-03-04" not in json.dumps(raw_state)

    set_pending_action(raw_state, None)
    assert get_pending_action(raw_state) is None

    outcome = LastActionOutcome(
        action_type=PendingActionType.BOOK,
        status="succeeded",
        summary="Booked Follow-up Visit on Thu Dec 3, 2026, 10:00 AM MST",
        appointment_id=UUID(str(APPT_ID_1)),
        code_last4="M2XD",
        occurred_at=FROZEN_NOW,
    )
    set_last_action_outcome(raw_state, outcome)
    loaded_outcome = get_last_action_outcome(raw_state)
    assert loaded_outcome == outcome

    # Temp keys use temp: prefix
    set_temp_request_context(raw_state, client_ip_hash="a" * 64, session_ref_hash="b" * 64)
    req_ctx = get_temp_request_context(raw_state)
    assert req_ctx.client_ip_hash == "a" * 64
    assert req_ctx.session_ref_hash == "b" * 64
    assert "temp:client_ip_hash" in raw_state
    assert "temp:session_ref_hash" in raw_state

    set_temp_medical_advice_refusal(raw_state, "Decline medical advice.")
    assert get_temp_medical_advice_refusal(raw_state) == "Decline medical advice."
    assert "temp:medical_advice_refusal" in raw_state

    set_temp_last_slots(raw_state, [make_slot_payload(slot_id="slot-a")])
    set_temp_last_slots(
        raw_state,
        [make_slot_payload(slot_id="slot-a"), make_slot_payload(slot_id="slot-b")],
    )
    temp_slots = get_temp_last_slots(raw_state)
    assert [s["slot_id"] for s in temp_slots] == ["slot-a", "slot-b"]
    assert "temp:last_slots" in raw_state

    set_temp_instruction_hash(raw_state, "c" * 64)
    assert get_temp_instruction_hash(raw_state) == "c" * 64
    assert "temp:instruction_hash" in raw_state

    # Unused TEST_HMAC_KEY reference sanity
    assert len(TEST_HMAC_KEY) >= 32


def test_slot_refs_created_resolved_evicted_and_scoped() -> None:
    """Offered slots get monotonic short slot_refs (S1, S2...) that resolve to signed slot_ids."""
    from riverbend_agent.state import resolve_slot_ref

    raw_state: dict[str, object] = {}
    slot_a = AppointmentSlot.model_validate(make_slot_payload(slot_id="signed-slot-a"))
    slot_b = AppointmentSlot.model_validate(make_slot_payload(slot_id="signed-slot-b"))

    refs = record_offered_slots(raw_state, [slot_a, slot_b])
    assert refs == {"signed-slot-a": "S1", "signed-slot-b": "S2"}

    # Re-offering the same signed slot_id reuses its existing ref.
    again = record_offered_slots(raw_state, [slot_a])
    assert again == {"signed-slot-a": "S1"}

    # Scoped slot gets the next monotonic ref and preserves for_appointment_id.
    slot_c = AppointmentSlot.model_validate(make_slot_payload(slot_id="signed-slot-c"))
    scoped_refs = record_offered_slots(raw_state, [slot_c], for_appointment_id=APPT_ID_1)
    assert scoped_refs == {"signed-slot-c": "S3"}

    resolved_a = resolve_slot_ref(raw_state, " s1 ")
    assert resolved_a is not None
    assert resolved_a.slot_id == "signed-slot-a"
    assert resolved_a.slot_ref == "S1"
    assert resolved_a.for_appointment_id is None

    resolved_c = resolve_slot_ref(raw_state, "S3")
    assert resolved_c is not None
    assert resolved_c.slot_id == "signed-slot-c"
    assert resolved_c.for_appointment_id == APPT_ID_1

    # Raw offered slot_id still resolves (subject to slot gate); unknown ref/id returns None.
    assert resolve_slot_ref(raw_state, "signed-slot-b") is not None
    assert resolve_slot_ref(raw_state, "S999") is None
    assert resolve_slot_ref(raw_state, "   ") is None
    assert resolve_slot_ref(raw_state, "unoffered-raw-slot") is None

    # Evicting past 100 invalidates stale refs without ever reusing old ref numbers.
    batch = [
        AppointmentSlot.model_validate(make_slot_payload(slot_id=f"signed-bulk-{idx}"))
        for idx in range(105)
    ]
    bulk_refs = record_offered_slots(raw_state, batch)
    assert bulk_refs["signed-bulk-0"] == "S4"
    assert bulk_refs["signed-bulk-104"] == "S108"
    assert resolve_slot_ref(raw_state, "S1") is None
    assert resolve_slot_ref(raw_state, "S2") is None
    assert resolve_slot_ref(raw_state, "S108") is not None
    parsed_state = read_session_state(raw_state)
    assert parsed_state.next_slot_ref_seq == 109
    assert "S1" not in parsed_state.slot_refs

    # Evicting a legacy offered slot that had no slot_ref does not fail.
    legacy_state: dict[str, object] = {"offered_slot_ids": ["legacy-no-ref"], "offered_slots": {}}
    record_offered_slots(legacy_state, batch)
    assert "legacy-no-ref" not in get_offered_slot_ids(legacy_state)

    # set_temp_last_slots handles dicts without slot_id or slot_ref cleanly across merges.
    temp_state: dict[str, object] = {}
    set_temp_last_slots(temp_state, [{"display_label": "No Key Slot"}])
    set_temp_last_slots(temp_state, [{"slot_ref": "S1", "display_label": "Keyed Slot"}])
    assert len(get_temp_last_slots(temp_state)) == 2


def test_state_evicts_offered_slots_beyond_cap_and_handles_extra_temp_helpers() -> None:
    """Offered slots cap at 100 entries; temp user message and LLM counter work cleanly."""
    from riverbend_agent.state import (
        get_temp_llm_call_count,
        get_temp_user_message_text,
        increment_temp_llm_call_count,
        set_temp_user_message_text,
    )

    raw_state: dict[str, object] = {}
    clear_verification_token(raw_state, APPT_ID_1)
    assert get_offered_slot(raw_state, "missing") is None
    assert get_offered_slot_ids(raw_state) == []
    assert get_last_action_outcome(raw_state) is None
    assert get_temp_last_slots(raw_state) == []
    assert get_temp_instruction_hash(raw_state) is None
    assert get_temp_medical_advice_refusal(raw_state) is None
    assert get_temp_user_message_text(raw_state) is None
    assert get_temp_llm_call_count(raw_state) == 0

    set_temp_user_message_text(raw_state, "Yes, book it")
    assert get_temp_user_message_text(raw_state) == "Yes, book it"
    assert increment_temp_llm_call_count(raw_state) == 1
    assert increment_temp_llm_call_count(raw_state) == 2

    slots = [
        AppointmentSlot.model_validate(make_slot_payload(slot_id=f"slot-{i:03d}"))
        for i in range(105)
    ]
    record_offered_slots(raw_state, slots)
    ids = get_offered_slot_ids(raw_state)
    assert len(ids) == 100
    assert ids[0] == "slot-005"
    assert ids[-1] == "slot-104"
    assert get_offered_slot(raw_state, "slot-000") is None
    assert get_offered_slot(raw_state, "slot-104") is not None

    # Re-offering an existing slot moves it to most-recent without duplicating
    record_offered_slots(raw_state, [slots[5]])
    ids_after = get_offered_slot_ids(raw_state)
    assert len(ids_after) == 100
    assert ids_after[-1] == "slot-005"


def test_sealer_edge_cases() -> None:
    """Empty master key and malformed/truncated sealed tokens fail safely."""
    with pytest.raises(ValueError, match="non-empty"):
        PendingActionSealer("   ")

    sealer = PendingActionSealer(TEST_HMAC_KEY)
    with pytest.raises(PendingActionIntegrityError):
        sealer.unseal_patient("v1.!!!not-base64!!!", aad="x")
    with pytest.raises(PendingActionIntegrityError):
        sealer.unseal_patient("v1.AAAA", aad="x")
