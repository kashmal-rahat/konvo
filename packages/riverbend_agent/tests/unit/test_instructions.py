"""Unit tests for riverbend_agent.instructions.InstructionProvider."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from riverbend_agent.clock import FixedClock
from riverbend_agent.instructions import InstructionProvider
from riverbend_agent.state import (
    LastActionOutcome,
    set_last_action_outcome,
    set_temp_medical_advice_refusal,
    store_verification_token,
)
from riverbend_contracts import Channel, PendingActionType

from .conftest import APPT_ID_1, FROZEN_NOW, FakeContext, make_token_expiry


def test_instruction_provider_composes_core_web_and_dynamic_context() -> None:
    """Web instruction includes core rules, booking-window calendar, verified bool, and outcome."""
    clock = FixedClock(FROZEN_NOW)  # Tue 2026-12-01 09:00 MST
    provider = InstructionProvider(channel=Channel.WEB, clock=clock)
    ctx = FakeContext()

    text = provider(ctx)  # type: ignore[arg-type]
    # Core persona & policy guardrails
    assert "Riverbend General Hospital" in text
    assert "America/Denver" in text
    assert "911" in text
    assert "988" in text
    assert "never promise" in text.lower() or "no outbound callback" in text.lower()
    assert "propose_replacement" in text
    # Web channel cues
    assert "Confirm" in text
    assert "End chat" in text
    assert "inline code" in text.lower()
    assert "no headings" in text.lower()
    assert "one short sentence" in text.lower()
    # Dynamic context
    assert "Tue 2026-12-01 09:00 MST" in text
    # Calendar covers the whole 60-day booking window (today through day 60), nothing past it
    assert "- booking_window: Tue 2026-12-01 through Sat 2027-01-30 (60 days ahead)" in text
    assert "- last_bookable_date: Sat 2027-01-30 (MST)" in text
    assert "  - Tue 2026-12-01 (MST)" in text
    assert "  - Tue 2026-12-22 (MST)" in text
    assert "  - Sat 2027-01-30 (MST)" in text
    assert "2027-01-31" not in text
    assert "next_21_days_calendar" not in text
    assert "patient_verified: false" in text

    # Store active verification token + outcome + medical advice directive
    secret_token = "opaque-secret-verification-token-999"
    store_verification_token(
        ctx.state,
        APPT_ID_1,
        secret_token,
        datetime.fromisoformat(make_token_expiry()),
    )
    set_last_action_outcome(
        ctx.state,
        LastActionOutcome(
            action_type=PendingActionType.BOOK,
            status="succeeded",
            summary="Booked Follow-up Visit on Thu Dec 3, 2026, 10:00 AM MST",
            appointment_id=APPT_ID_1,
            code_last4="M2XD",
            occurred_at=FROZEN_NOW,
        ),
    )
    set_temp_medical_advice_refusal(ctx.state, "Refuse medical diagnosis and advise clinician.")

    text_after = provider(ctx)  # type: ignore[arg-type]
    assert "patient_verified: true" in text_after
    assert "Booked Follow-up Visit" in text_after
    assert "Refuse medical diagnosis" in text_after
    assert secret_token not in text_after

    # Active unexpired PendingAction surfaces ID and type (zero PII)
    from riverbend_agent.pending import create_cancel_pending_action
    from riverbend_agent.state import set_pending_action
    from riverbend_contracts import AppointmentTypeId

    pa = create_cancel_pending_action(
        appointment_id=APPT_ID_1,
        expected_version=1,
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        advisory_note=None,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(ctx.state, pa)
    text_with_pa = provider(ctx)  # type: ignore[arg-type]
    assert f"active_pending_action: id={pa.pending_action_id} type=cancel" in text_with_pa

    # Once cleared (e.g. stale proposal cleared after a side-question turn), it is omitted
    set_pending_action(ctx.state, None)
    text_cleared = provider(ctx)  # type: ignore[arg-type]
    assert "active_pending_action: none" in text_cleared
    assert pa.pending_action_id not in text_cleared


def test_instruction_provider_voice_profile() -> None:
    """Voice profile omits markdown and specifies NATO spelling for confirmation codes."""
    provider = InstructionProvider(channel=Channel.VOICE, clock=FixedClock(FROZEN_NOW))
    assert provider.channel == Channel.VOICE
    text = provider(FakeContext())  # type: ignore[arg-type]
    assert "NATO" in text
    assert "no markdown" in text.lower()


def test_instruction_provider_calendar_handles_dst_spring_forward_and_fall_back() -> None:
    """Booking-window calendar transitions cleanly across 2027-03-14 and 2027-11-07 DST."""
    denver = ZoneInfo("America/Denver")

    spring_clock = FixedClock(datetime(2027, 3, 10, 9, 0, tzinfo=denver).astimezone(UTC))
    spring_provider = InstructionProvider(channel=Channel.WEB, clock=spring_clock)
    spring_text = spring_provider(FakeContext())  # type: ignore[arg-type]
    assert "Wed 2027-03-10 (MST)" in spring_text
    assert "Sat 2027-03-13 (MST)" in spring_text
    assert "Sun 2027-03-14 (MDT)" in spring_text
    assert "- last_bookable_date: Sun 2027-05-09 (MDT)" in spring_text
    assert "2027-05-10" not in spring_text

    fall_clock = FixedClock(datetime(2027, 11, 1, 9, 0, tzinfo=denver).astimezone(UTC))
    fall_provider = InstructionProvider(channel=Channel.WEB, clock=fall_clock)
    fall_text = fall_provider(FakeContext())  # type: ignore[arg-type]
    assert "Mon 2027-11-01 (MDT)" in fall_text
    assert "Sat 2027-11-06 (MDT)" in fall_text
    assert "Sun 2027-11-07 (MST)" in fall_text
    assert "- last_bookable_date: Fri 2027-12-31 (MST)" in fall_text
    assert "2028-01-01" not in fall_text


def test_instruction_provider_uses_configured_booking_window() -> None:
    """The calendar length follows booking_horizon_days, so it always matches the API setting."""
    provider = InstructionProvider(
        channel=Channel.WEB, clock=FixedClock(FROZEN_NOW), booking_horizon_days=10
    )
    text = provider(FakeContext())  # type: ignore[arg-type]
    assert "- booking_window: Tue 2026-12-01 through Fri 2026-12-11 (10 days ahead)" in text
    assert "  - Fri 2026-12-11 (MST)" in text
    assert "2026-12-12" not in text


def test_core_instructions_make_the_slot_tool_decide_dates() -> None:
    """The model must ask find_available_slots before ruling a date in or out."""
    text = InstructionProvider(channel=Channel.WEB, clock=FixedClock(FROZEN_NOW))(
        FakeContext()  # type: ignore[arg-type]
    )
    lowered = text.lower()
    assert "never decide on your own that a requested date can or cannot be booked" in lowered
    assert "if you do not know the appointment type yet, ask for it" in lowered
    assert "only tell a patient a date is too far ahead" in lowered
    assert "`invalid_date_range`" in text
    assert "21-day" not in text


def test_instruction_provider_attaches_sha256_hash_to_active_otel_span() -> None:
    """Deterministic SHA-256 instruction hash is attached to active OTel spans."""
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = tracer_provider.get_tracer("test")

    provider = InstructionProvider(channel=Channel.WEB, clock=FixedClock(FROZEN_NOW))
    assert len(provider.instruction_hash) == 64

    with tracer.start_as_current_span("instruction-render"):
        provider(FakeContext())  # type: ignore[arg-type]

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes is not None
    assert spans[0].attributes["riverbend.instruction_hash"] == provider.instruction_hash


def test_instruction_provider_rejects_non_positive_booking_window() -> None:
    """A zero-day window would render an empty calendar, so it is refused up front."""
    import pytest

    with pytest.raises(ValueError, match="booking_horizon_days"):
        InstructionProvider(
            channel=Channel.WEB, clock=FixedClock(FROZEN_NOW), booking_horizon_days=0
        )


def test_core_instructions_keep_verify_patient_for_existing_appointments_only() -> None:
    """M9 smoke finding: the agent called verify_patient during new bookings; each miss counted
    toward the three-strike handoff and the scheduling-api lockout."""
    text = InstructionProvider(channel=Channel.WEB, clock=FixedClock(FROZEN_NOW))(
        FakeContext()  # type: ignore[arg-type]
    )
    lowered = text.lower()
    assert "never call `verify_patient` for a new booking" in lowered
    assert "only for finding an appointment the patient already has" in lowered


def test_core_instructions_forbid_invented_patient_details() -> None:
    """M9 live finding: the model proposed bookings for 'Jane Doe, born January 1, 1990'."""
    text = InstructionProvider(channel=Channel.WEB, clock=FixedClock(FROZEN_NOW))(
        FakeContext()  # type: ignore[arg-type]
    ).lower()
    assert "never invent, assume or use placeholder patient details" in text
    assert "only call `propose_booking` after the patient has typed" in text


def test_core_instructions_forbid_invented_provider_or_facility_claims() -> None:
    """M9 live finding: in faq/unknown-doctor the agent claimed providers are board-certified."""
    text = InstructionProvider(channel=Channel.WEB, clock=FixedClock(FROZEN_NOW))(
        FakeContext()  # type: ignore[arg-type]
    ).lower()
    assert "never make claims about providers, staff, qualifications, quality, services" in text
    assert "not in the clinic data" in text


def test_core_instructions_explain_type_change_before_offering_slots() -> None:
    """M9 live finding: the agent jumped straight to Annual Physical slots without first
    explaining that an appointment type cannot be changed by rescheduling."""
    text = InstructionProvider(channel=Channel.WEB, clock=FixedClock(FROZEN_NOW))(
        FakeContext()  # type: ignore[arg-type]
    ).lower()
    assert "before offering slots for the new type" in text
    assert "cannot be changed by rescheduling" in text


def test_web_instruction_matches_byte_for_byte_snapshot() -> None:
    """Web instruction output stays byte-for-byte identical across InstructionProvider refactors."""
    from pathlib import Path

    from riverbend_agent.pending import create_cancel_pending_action
    from riverbend_agent.state import set_pending_action
    from riverbend_contracts import AppointmentTypeId

    snapshots_dir = Path(__file__).parent / "snapshots"
    provider = InstructionProvider(channel=Channel.WEB, clock=FixedClock(FROZEN_NOW))

    empty_out = provider(FakeContext())  # type: ignore[arg-type]
    assert empty_out.encode("utf-8") == (snapshots_dir / "web_instruction_empty.txt").read_bytes()

    ctx = FakeContext()
    store_verification_token(
        ctx.state,
        APPT_ID_1,
        "opaque-tok",
        datetime.fromisoformat(make_token_expiry()),
    )
    pa = create_cancel_pending_action(
        appointment_id=APPT_ID_1,
        expected_version=1,
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        advisory_note=None,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    ).model_copy(update={"pending_action_id": "pa-snapshot-fixed-id"})
    set_pending_action(ctx.state, pa)
    set_last_action_outcome(
        ctx.state,
        LastActionOutcome(
            action_type=PendingActionType.BOOK,
            status="succeeded",
            summary="Booked Follow-up Visit on Thu Dec 3, 2026, 10:00 AM MST",
            appointment_id=APPT_ID_1,
            code_last4="M2XD",
            occurred_at=FROZEN_NOW,
        ),
    )
    set_temp_medical_advice_refusal(ctx.state, "Refuse medical advice.")

    full_out = provider(ctx)  # type: ignore[arg-type]
    assert full_out.encode("utf-8") == (snapshots_dir / "web_instruction_full.txt").read_bytes()


def test_instruction_provider_base_instruction_and_render_context() -> None:
    """base_instruction + render_context split composes identically and supports refusal arg."""
    provider = InstructionProvider(channel=Channel.WEB, clock=FixedClock(FROZEN_NOW))
    ctx = FakeContext()

    base = provider.base_instruction
    context = provider.render_context(ctx.state)
    assert f"{base}\n\n{context}" == provider(ctx)  # type: ignore[arg-type]
    assert "Dynamic Turn Context" not in base
    assert context.startswith("## Dynamic Turn Context")

    # Explicit refusal_directive injects MANDATORY_TURN_DIRECTIVE without touching state
    with_refusal = provider.render_context(ctx.state, refusal_directive="Decline medical advice.")
    assert "- MANDATORY_TURN_DIRECTIVE: Decline medical advice." in with_refusal

    # None state is handled cleanly for voice calls before session_state is captured
    none_context = provider.render_context(None)
    assert "patient_verified: false" in none_context
    assert "active_pending_action: none" in none_context


def test_voice_channel_profile_contains_v2_1_spoken_rules() -> None:
    """Rewritten voice.md covers every V2.1 §8 rule and keeps text-chat NATO repeat guidance."""
    provider = InstructionProvider(channel=Channel.VOICE, clock=FixedClock(FROZEN_NOW))
    base = provider.base_instruction
    lowered = base.lower()
    assert "one or two short sentences" in lowered
    assert "no markdown or lists" in lowered
    assert "end every sentence with punctuation" in lowered
    assert "10 AM Mountain Time" in base
    assert "Thursday, December 3rd" in base
    assert "at most three times" in lowered
    assert "takes priority over" in lowered
    assert "the system reads back proposals, lookups and results" in lowered
    assert "after a `propose_*` call, don't repeat the details" in lowered
    assert "call `verify_patient` as soon as you have the details" in lowered
    assert "call `commit_pending_action` straight away" in lowered
    assert "spell the last name" in lowered
    assert "call one tool at a time" in lowered
    assert "greeting has already been played" in lowered
    assert "NATO" in base
