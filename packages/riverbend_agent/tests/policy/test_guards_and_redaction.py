"""Layer 5 unit tests for pure policy guards, strict affirmation matcher, and redaction."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from riverbend_agent.pending import (
    PendingActionSealer,
    create_book_pending_action,
    create_cancel_pending_action,
)
from riverbend_agent.policy.guards import (
    ConfirmationSignal,
    check_commit_allowed,
    check_llm_call_limit,
    check_slot_offered,
    check_turn_limit,
    check_verified,
    is_strict_affirmation,
    should_clear_stale_pending_action,
)
from riverbend_agent.policy.redaction import (
    StreamingOutputRedactor,
    redact_output,
    redact_pii_for_logs,
)
from riverbend_agent.state import (
    increment_turn_count,
    record_offered_slots,
    set_pending_action,
    store_verification_token,
)
from riverbend_contracts import AppointmentSlot, AppointmentTypeId

FROZEN_NOW = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
APPT_1 = UUID("01930000-0000-7000-8000-000000000101")
APPT_2 = UUID("01930000-0000-7000-8000-000000000202")
SEALER = PendingActionSealer("policy-guard-test-key-32-bytes-min!!")


@pytest.mark.parametrize(
    "text",
    [
        "yes",
        "Yes.",
        "YES!",
        "yeah",
        "yep",
        "yup",
        "sure",
        "ok",
        "okay",
        "correct",
        "Yes please",
        "yes, go ahead",
        "go ahead",
        "sounds good",
        "that works",
        "looks good",
        "yes, that's right",
        "that's right",
        "that is right",
        "ok, go ahead",
        "please do",
        "proceed",
        "confirm",
        "confirmed",
        "confirm it",
        "yes, confirm",
        "yes, confirm it",
        "please confirm",
        "please confirm it",
    ],
)
def test_strict_affirmation_accepts_unqualified_confirmations(text: str) -> None:
    """Clear, unqualified generic confirmations (including 'confirm') pass for every action."""
    from riverbend_contracts import PendingActionType

    assert is_strict_affirmation(text) is True
    for action_type in PendingActionType:
        assert is_strict_affirmation(text, action_type=action_type) is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "thanks",
        "thank you",
        "yes, thanks",
        "yes, thank you",
        "please",
        "right",
        "yes, right",
        "yes, but make it 3pm",
        "yes but can we do Thursday instead?",
        "yes, however I want an Annual Physical",
        "yes, if it is covered by Aetna",
        "yes, unless 10am is open",
        "yes, wait actually change it to Friday",
        "yes?",
        "book it?",
        "no",
        "no thanks",
        "never mind",
        "don't book it",
        "wait, hold on",
        "cancel that",
        "what are your hours?",
        "sure, make it 2:30 PM",
        "yes, tomorrow at 9:00 AM",
        "yes. actually let's pick another day",
        "maybe",
        "I think so?",
    ],
)
def test_strict_affirmation_rejects_qualified_polite_or_non_confirmations(text: str) -> None:
    """Polite filler ('thanks'/'please'/'right'), qualified replies, and negations fail."""
    assert is_strict_affirmation(text) is False


def test_strict_affirmation_bidirectional_action_verb_matching() -> None:
    """Action verbs (book/cancel/reschedule/replace) match ONLY their own PendingActionType."""
    from riverbend_contracts import PendingActionType

    verb_phrases: dict[PendingActionType, tuple[str, ...]] = {
        PendingActionType.BOOK: ("book it", "yes, book it", "please book it"),
        PendingActionType.CANCEL: ("cancel it", "yes, cancel it", "please cancel it"),
        PendingActionType.RESCHEDULE: (
            "reschedule it",
            "yes, reschedule it",
            "please reschedule it",
        ),
        PendingActionType.REPLACE: ("replace it", "yes, replace it", "please replace it"),
    }

    for expected_action, phrases in verb_phrases.items():
        for phrase in phrases:
            for candidate_action in PendingActionType:
                expected_ok = candidate_action == expected_action
                assert is_strict_affirmation(phrase, action_type=candidate_action) is expected_ok, (
                    f"{phrase!r} vs {candidate_action} expected {expected_ok}"
                )


def test_check_verified_handles_missing_expired_and_valid_tokens() -> None:
    """check_verified distinguishes missing, expired (clears token), and valid verification."""
    state: dict[str, Any] = {}

    missing = check_verified(state, APPT_1, now=FROZEN_NOW)
    assert missing.allowed is False
    assert missing.code == "verification_failed"
    assert missing.clear_expired_token is False

    store_verification_token(state, APPT_1, "tok-exp", FROZEN_NOW - timedelta(seconds=1))
    expired = check_verified(state, APPT_1, now=FROZEN_NOW)
    assert expired.allowed is False
    assert expired.code == "verification_expired"
    assert expired.clear_expired_token is True

    store_verification_token(state, APPT_1, "tok-ok", FROZEN_NOW + timedelta(minutes=15))
    ok = check_verified(state, APPT_1, now=FROZEN_NOW)
    assert ok.allowed is True
    assert ok.code is None


def test_check_commit_allowed_enforces_hash_expiry_turn_separation_and_affirmation() -> None:
    """check_commit_allowed enforces pending presence, TTL, hash, next-turn, and strict yes."""
    state: dict[str, Any] = {}
    increment_turn_count(state)  # turn 1

    # No pending action
    no_pa = check_commit_allowed(
        state,
        pending_action_id="missing",
        confirmation=ConfirmationSignal.from_text("yes"),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert no_pa.allowed is False
    assert no_pa.code == "no_pending_action"

    pending = create_book_pending_action(
        slot_id="slot-1",
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        patient_name="Jane Doe",
        patient_dob=date(1990, 5, 14),
        sealer=SEALER,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(state, pending)

    # Same-turn commit attempt (even if turn text said "yes") MUST be blocked, keeping pending
    same_turn = check_commit_allowed(
        state,
        pending_action_id=pending.pending_action_id,
        confirmation=ConfirmationSignal.from_text("yes, book it"),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert same_turn.allowed is False
    assert same_turn.reason == "awaiting_explicit_confirmation"
    assert same_turn.clear_pending is False

    # Next turn (proposed_at_turn + 1) with qualified "yes, but..." MUST be blocked AND clear PA
    increment_turn_count(state)  # turn 2
    qualified = check_commit_allowed(
        state,
        pending_action_id=pending.pending_action_id,
        confirmation=ConfirmationSignal.from_text("yes, but make it 3pm"),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert qualified.allowed is False
    assert qualified.reason == "awaiting_explicit_confirmation"
    assert qualified.clear_pending is True

    # Next turn (proposed_at_turn + 1) with strict affirmation passes
    allowed = check_commit_allowed(
        state,
        pending_action_id=pending.pending_action_id,
        confirmation=ConfirmationSignal.from_text("Yes, book it"),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert allowed.allowed is True

    # Stale later turn (proposed_at_turn + 2) MUST be blocked even on "yes" and clear PA
    increment_turn_count(state)  # turn 3
    stale_yes = check_commit_allowed(
        state,
        pending_action_id=pending.pending_action_id,
        confirmation=ConfirmationSignal.from_text("yes, book it"),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert stale_yes.allowed is False
    assert stale_yes.reason == "awaiting_explicit_confirmation"
    assert stale_yes.clear_pending is True

    # Structured button confirm passes on the proposal turn (turn_count == proposed_at_turn)
    state["turn_count"] = 1
    btn_allowed = check_commit_allowed(
        state,
        pending_action_id=pending.pending_action_id,
        confirmation=ConfirmationSignal.from_button(pending_action_id=pending.pending_action_id),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert btn_allowed.allowed is True

    # Structured button confirm after any later typed turn MUST be rejected and clear pending
    state["turn_count"] = 2
    btn_stale = check_commit_allowed(
        state,
        pending_action_id=pending.pending_action_id,
        confirmation=ConfirmationSignal.from_button(pending_action_id=pending.pending_action_id),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert btn_stale.allowed is False
    assert btn_stale.code == "pending_action_expired"
    assert btn_stale.reason == "pending_action_stale"
    assert btn_stale.clear_pending is True
    assert btn_stale.message is not None
    assert "no longer active" in btn_stale.message.lower()

    # Button confirm with wrong pending_action_id fails
    state["turn_count"] = 1
    btn_mismatch = check_commit_allowed(
        state,
        pending_action_id=pending.pending_action_id,
        confirmation=ConfirmationSignal.from_button(pending_action_id="different-id"),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert btn_mismatch.allowed is False
    assert btn_mismatch.code == "no_pending_action"

    # should_clear_stale_pending_action: false on same turn, true on later turn or expiry
    assert should_clear_stale_pending_action({}, now=FROZEN_NOW) is False
    assert should_clear_stale_pending_action(state, now=FROZEN_NOW) is False
    # A turn that failed before showing its readback clears even its own proposal (F-01).
    assert should_clear_stale_pending_action(state, now=FROZEN_NOW, include_current_turn=True)
    assert should_clear_stale_pending_action({}, now=FROZEN_NOW, include_current_turn=True) is False
    assert should_clear_stale_pending_action(state, now=FROZEN_NOW + timedelta(minutes=11)) is True
    state["turn_count"] = 2
    assert should_clear_stale_pending_action(state, now=FROZEN_NOW) is True

    # Reset state to turn 2 (immediate next turn) for expiry and tampered hash tests
    state["turn_count"] = 2

    # Expired pending action
    expired = check_commit_allowed(
        state,
        pending_action_id=pending.pending_action_id,
        confirmation=ConfirmationSignal.from_text("yes"),
        now=FROZEN_NOW + timedelta(minutes=11),
        sealer=SEALER,
    )
    assert expired.allowed is False
    assert expired.code == "pending_action_expired"
    assert expired.clear_pending is True

    # Tampered args_hash fails integrity check
    tampered = create_cancel_pending_action(
        appointment_id=APPT_1,
        expected_version=1,
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        advisory_note=None,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    ).model_copy(update={"args_hash": "0" * 64})
    set_pending_action(state, tampered)
    bad_hash = check_commit_allowed(
        state,
        pending_action_id=tampered.pending_action_id,
        confirmation=ConfirmationSignal.from_text("yes"),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert bad_hash.allowed is False
    assert bad_hash.code == "pending_action_invalid"
    assert bad_hash.clear_pending is True


def test_check_slot_offered_enforces_offered_and_scoped_rules() -> None:
    """check_slot_offered rejects invented slots and enforces for_appointment_id scope."""
    state: dict[str, Any] = {}
    unscoped_slot = AppointmentSlot(
        slot_id="slot-unscoped",
        type_id=AppointmentTypeId.FOLLOW_UP,
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        duration_minutes=30,
        display_label="Thu Dec 3, 2026, 10:00 AM MST",
    )
    scoped_slot = AppointmentSlot(
        slot_id="slot-scoped-1",
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 45, tzinfo=UTC),
        duration_minutes=45,
        display_label="Thu Dec 3, 2026, 10:00 AM MST",
    )
    record_offered_slots(state, [unscoped_slot])
    record_offered_slots(state, [scoped_slot], for_appointment_id=APPT_1)

    assert check_slot_offered(state, slot_id="invented").code == "invalid_slot_id"
    assert check_slot_offered(state, slot_id="slot-unscoped").allowed is True
    assert check_slot_offered(state, slot_id="slot-scoped-1").code == "slot_scope_mismatch"
    assert (
        check_slot_offered(state, slot_id="slot-scoped-1", for_appointment_id=APPT_1).allowed
        is True
    )
    assert (
        check_slot_offered(state, slot_id="slot-scoped-1", for_appointment_id=APPT_2).code
        == "slot_scope_mismatch"
    )
    assert (
        check_slot_offered(state, slot_id="slot-unscoped", for_appointment_id=APPT_1).allowed
        is True
    )


def test_check_slot_offered_enforces_slot_refs_and_scope() -> None:
    """Short per-session slot_refs pass the same offered/scope gate as raw slot_ids."""
    state: dict[str, object] = {}
    unscoped_slot = AppointmentSlot(
        slot_id="signed-unscoped",
        type_id=AppointmentTypeId.FOLLOW_UP,
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        duration_minutes=30,
        display_label="Thu Dec 3, 2026, 10:00 AM MST",
    )
    scoped_slot = AppointmentSlot(
        slot_id="signed-scoped-1",
        type_id=AppointmentTypeId.ANNUAL_PHYSICAL,
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 45, tzinfo=UTC),
        duration_minutes=45,
        display_label="Thu Dec 3, 2026, 10:00 AM MST",
    )
    unscoped_refs = record_offered_slots(state, [unscoped_slot])
    scoped_refs = record_offered_slots(state, [scoped_slot], for_appointment_id=APPT_1)
    unscoped_ref = unscoped_refs["signed-unscoped"]
    scoped_ref = scoped_refs["signed-scoped-1"]

    assert check_slot_offered(state, slot_id="S999").code == "invalid_slot_id"
    assert check_slot_offered(state, slot_id=unscoped_ref).allowed is True
    assert check_slot_offered(state, slot_id=scoped_ref).code == "slot_scope_mismatch"
    assert check_slot_offered(state, slot_id=scoped_ref, for_appointment_id=APPT_1).allowed is True
    assert (
        check_slot_offered(state, slot_id=scoped_ref, for_appointment_id=APPT_2).code
        == "slot_scope_mismatch"
    )


def test_turn_and_llm_call_abuse_caps() -> None:
    """Session turn cap (40) and per-turn LLM call cap (8) enforce upper bounds."""
    assert check_turn_limit(current_turn_count=39, max_turns=40).allowed is True
    capped_turn = check_turn_limit(current_turn_count=40, max_turns=40)
    assert capped_turn.allowed is False
    assert capped_turn.code == "turn_limit_exceeded"

    assert check_llm_call_limit(current_llm_calls=8, max_llm_calls=8).allowed is True
    capped_llm = check_llm_call_limit(current_llm_calls=9, max_llm_calls=8)
    assert capped_llm.allowed is False
    assert capped_llm.code == "llm_call_limit_exceeded"


def test_redaction_scrubs_pii_for_logs_and_internal_tokens_for_patient_output() -> None:
    """redact_pii_for_logs scrubs DOB/codes/emails/tokens; redact_output preserves clinic phone."""
    raw_handoff = (
        "Patient Jane Doe (DOB 1990-05-14, 05/14/1990) code 7KQ4-M2XD / 8NB5P3YR "
        "lowercase 7kq4-m2xd / 8nb5p3yr email jane@example.com "
        "token slot:v1:abcDEF1234567890 at hospital schedule"
    )
    scrubbed = redact_pii_for_logs(raw_handoff)
    assert "1990-05-14" not in scrubbed
    assert "05/14/1990" not in scrubbed
    assert "7KQ4-M2XD" not in scrubbed
    assert "8NB5P3YR" not in scrubbed
    assert "7kq4-m2xd" not in scrubbed
    assert "8nb5p3yr" not in scrubbed
    assert "jane@example.com" not in scrubbed
    assert "slot:v1:abcDEF1234567890" not in scrubbed
    assert "hospital" in scrubbed
    assert "schedule" in scrubbed
    assert "[REDACTED]" in scrubbed

    patient_msg = (
        "Booked Follow-up Visit. Confirmation code 7KQ4-M2XD. Call (303) 555-0142 for help. "
        "Debug leak: slot:v1:secretToken123456 and appt:v1:secretAppt123456"
    )
    safe_out = redact_output(patient_msg)
    assert "7KQ4-M2XD" in safe_out
    assert "(303) 555-0142" in safe_out
    assert "slot:v1:" not in safe_out
    assert "appt:v1:" not in safe_out

    # redact_output preserves leading/trailing spaces and newlines for streaming safety
    assert redact_output(" would be glad\n\n") == " would be glad\n\n"
    assert redact_output("\n\nWhen would you like to reschedule?") == (
        "\n\nWhen would you like to reschedule?"
    )


def test_streaming_output_redactor_preserves_whitespace_and_realistic_copy() -> None:
    """Chunk-edge spaces, newlines, dates, weekdays, and all-letter codes stay intact."""
    redactor = StreamingOutputRedactor()
    chunks = [
        "I",
        " would be glad to help you reschedule your appointment!\n\n",
        "- ",
        "**Current Date & Time:** Monday, November 30, 2026, at",
        " 8:00 AM MST\n\n",
        "Confirmation code KQMXRTBH (or 7KQ4-M2XD). ",
        "Call (303) 555-0142.\n",
        "When would you like to reschedule this visit for?",
    ]
    out = [redactor.feed(c) for c in chunks]
    out.append(redactor.flush())
    assert "".join(out) == "".join(chunks)
    assert redactor.feed("") == ""
    assert redactor.flush() == ""


def test_streaming_output_redactor_redacts_split_tokens_and_bearer() -> None:
    """Tokens split across 2-3 chunks (including punctuation and Bearer) are redacted."""
    # slot:v1:... split on punctuation (: / + = -)
    r_slot = StreamingOutputRedactor()
    slot_out = (
        r_slot.feed("Use ")
        + r_slot.feed("slot:v1:abc-DEF")
        + r_slot.feed("+123/456=")
        + r_slot.feed(" next.")
        + r_slot.flush()
    )
    assert slot_out == "Use [REDACTED] next."

    # pa-... split across 3 chunks
    r_pa = StreamingOutputRedactor()
    pa_out = (
        r_pa.feed("Pending ")
        + r_pa.feed("pa-abc123")
        + r_pa.feed("DEF456")
        + r_pa.feed("7890")
        + r_pa.flush()
    )
    assert pa_out == "Pending [REDACTED]"

    # JWT split across 3 chunks on dots
    r_jwt = StreamingOutputRedactor()
    jwt_out = (
        r_jwt.feed("Token ")
        + r_jwt.feed("eyJhbGciOiJIUzI1NiJ9.")
        + r_jwt.feed("eyJzdWIiOiIxMjM0NTY3ODkwIn0.")
        + r_jwt.feed("SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c ok")
        + r_jwt.flush()
    )
    assert jwt_out == "Token [REDACTED] ok"

    # Bearer + whitespace + token split across 3 chunks
    r_bearer = StreamingOutputRedactor()
    bearer_out = (
        r_bearer.feed("Header Bearer ")
        + r_bearer.feed("secretTok")
        + r_bearer.feed("en1234567890.")
        + r_bearer.flush()
    )
    assert bearer_out == "Header [REDACTED]."

    # Non-token phrase starting with "Bearer " is preserved intact
    r_phrase = StreamingOutputRedactor()
    phrase_out = r_phrase.feed("Bearer ") + r_phrase.feed("of good news.") + r_phrase.flush()
    assert phrase_out == "Bearer of good news."


def test_streaming_output_redactor_suppresses_mid_stream_traceback_and_resets() -> None:
    """Traceback starting mid-stream (even split across chunks) suppresses the rest of the step."""
    redactor = StreamingOutputRedactor()
    p1 = redactor.feed("Hello! Sorry, Traceback (most ")
    p2 = redactor.feed("recent call last):\n  File 'app.py', line 1\n")
    p3 = redactor.feed("ValueError: boom\nmore lines")
    p4 = redactor.flush()
    assert p1 + p2 + p3 + p4 == "Hello! Sorry, "

    # Reset starts a clean new step
    redactor.reset()
    # Non-traceback text starting with "Traceback " flushes normally
    clean = redactor.feed("Traceback ") + redactor.feed("was mentioned.") + redactor.flush()
    assert clean == "Traceback was mentioned."


def test_cancel_it_rejected_for_non_cancel_pending_action_and_session_limit_copy() -> None:
    """'cancel it' never confirms a BOOK proposal; session-limit copy handles optional contact."""
    from riverbend_agent.policy.messages import format_session_limit_message
    from riverbend_contracts import PendingActionType

    assert is_strict_affirmation("cancel it", action_type=PendingActionType.BOOK) is False
    assert is_strict_affirmation("yes, cancel it", action_type=PendingActionType.BOOK) is False
    assert is_strict_affirmation("yes, cancel it", action_type=PendingActionType.CANCEL) is True

    msg_full = format_session_limit_message(
        clinic_phone="(303) 555-0142",
        office_hours_summary="Mon-Fri 08:00-17:00",
    )
    assert "(303) 555-0142" in msg_full
    assert "Mon-Fri 08:00-17:00" in msg_full

    msg_phone = format_session_limit_message(clinic_phone="(303) 555-0142")
    assert "(303) 555-0142" in msg_phone

    msg_none = format_session_limit_message()
    assert "maximum number of messages" in msg_none.lower()
