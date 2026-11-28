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
    """Web instruction includes core rules, 21-day Denver calendar, verified bool, and outcome."""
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
    assert "Tue 2026-12-01" in text
    assert "Mon 2026-12-21" in text
    assert "Tue 2026-12-22" not in text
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
    """21-day calendar transitions cleanly across 2027-03-14 and 2027-11-07 DST boundaries."""
    denver = ZoneInfo("America/Denver")

    spring_clock = FixedClock(datetime(2027, 3, 10, 9, 0, tzinfo=denver).astimezone(UTC))
    spring_provider = InstructionProvider(channel=Channel.WEB, clock=spring_clock)
    spring_text = spring_provider(FakeContext())  # type: ignore[arg-type]
    assert "Wed 2027-03-10 (MST)" in spring_text
    assert "Sat 2027-03-13 (MST)" in spring_text
    assert "Sun 2027-03-14 (MDT)" in spring_text
    assert "Tue 2027-03-30 (MDT)" in spring_text
    assert "Wed 2027-03-31" not in spring_text

    fall_clock = FixedClock(datetime(2027, 11, 1, 9, 0, tzinfo=denver).astimezone(UTC))
    fall_provider = InstructionProvider(channel=Channel.WEB, clock=fall_clock)
    fall_text = fall_provider(FakeContext())  # type: ignore[arg-type]
    assert "Mon 2027-11-01 (MDT)" in fall_text
    assert "Sat 2027-11-06 (MDT)" in fall_text
    assert "Sun 2027-11-07 (MST)" in fall_text
    assert "Sun 2027-11-21 (MST)" in fall_text
    assert "Mon 2027-11-22" not in fall_text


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
