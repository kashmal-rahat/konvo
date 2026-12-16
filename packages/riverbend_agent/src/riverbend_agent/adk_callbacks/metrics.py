"""Shared OpenTelemetry counters for screening, abuse caps, and unoffered-time telemetry.

Used by both text-chat ADK callbacks and voice VoiceTurnGate so both channels report to the
same OTel instruments without duplicate meter registration.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import structlog
from opentelemetry import metrics

from riverbend_agent.policy.screening import ScreeningAction, ScreeningResult
from riverbend_agent.policy.time_detector import detect_unoffered_times
from riverbend_agent.state import (
    ReadableState,
    get_offered_slots,
    get_pending_action,
    get_verified_appointment_times,
)

logger = structlog.get_logger(__name__)
_meter = metrics.get_meter("riverbend_agent.callbacks")

screening_counter = _meter.create_counter(
    "riverbend.agent.screening_runs",
    description="Once-per-turn user input screening decisions.",
)
screening_fail_open_counter = _meter.create_counter(
    "riverbend.agent.screening_fail_open",
    description="Screening timeouts/errors that failed open.",
)
emergency_counter = _meter.create_counter(
    "riverbend.agent.emergency_short_circuits",
    description="Emergency 911/988 short-circuit triggers.",
)
injection_counter = _meter.create_counter(
    "riverbend.agent.injection_blocks",
    description="Prompt-injection / jailbreak blocks from Model Armor.",
)
non_blocking_armor_counter = _meter.create_counter(
    "riverbend.agent.model_armor_non_blocking_matches",
    description="Non-blocking Model Armor filter matches (e.g. SDP/RAI) for telemetry.",
)
medical_refusal_counter = _meter.create_counter(
    "riverbend.agent.medical_advice_refusals",
    description="Medical-advice refusal directives injected.",
)
turn_limit_counter = _meter.create_counter(
    "riverbend.agent.turn_limit_blocks",
    description="Turns short-circuited due to per-session turn abuse cap.",
)
llm_limit_counter = _meter.create_counter(
    "riverbend.agent.llm_call_limit_blocks",
    description="LLM calls short-circuited due to per-turn call abuse cap.",
)
unoffered_time_counter = _meter.create_counter(
    "riverbend.agent.unoffered_time_mentions",
    description="Non-blocking post-turn detections of unoffered clock times.",
)


def record_screening_metrics(result: ScreeningResult) -> None:
    """Record PII-free OTel counters and structured logs for a ScreeningResult."""
    screening_counter.add(
        1,
        {
            "action": result.action.value,
            "tier": result.tier,
            "fail_closed": str(result.fail_closed).lower(),
        },
    )
    if result.model_armor_failed_open:
        screening_fail_open_counter.add(1, {"component": "model_armor"})
    if result.classifier_failed_open:
        screening_fail_open_counter.add(1, {"component": "classifier"})

    if result.action == ScreeningAction.SHORT_CIRCUIT_EMERGENCY:
        emergency_counter.add(
            1,
            {"tier": result.tier, "fail_closed": str(result.fail_closed).lower()},
        )
        logger.warning(
            "agent_emergency_short_circuit",
            tier=result.tier,
            fail_closed=result.fail_closed,
        )
        return

    if result.action == ScreeningAction.BLOCK_INJECTION:
        injection_counter.add(1)
        logger.warning(
            "agent_prompt_injection_blocked",
            matched_filters=list(result.model_armor_matched_filters),
        )
        return

    if result.model_armor_matched_filters:
        for filter_name in result.model_armor_matched_filters:
            non_blocking_armor_counter.add(1, {"filter": filter_name})

    if result.action == ScreeningAction.REFUSE_MEDICAL_ADVICE:
        medical_refusal_counter.add(1)
        logger.info("agent_medical_advice_directive_set", tier=result.tier)


def record_unoffered_times(
    reply_text: str,
    state: ReadableState | None,
    *,
    now: datetime,
    time_zone: ZoneInfo,
) -> None:
    """Run non-blocking unoffered-time detection on reply_text for metrics only."""
    if not reply_text or state is None:
        return
    offered = get_offered_slots(state)
    verified_times = get_verified_appointment_times(state, now=now)

    extra_allowed: list[datetime] = []
    pending = get_pending_action(state)
    if pending is not None:
        if pending.args.starts_at is not None:
            extra_allowed.append(pending.args.starts_at)
        if pending.args.ends_at is not None:
            extra_allowed.append(pending.args.ends_at)
        if pending.args.original_starts_at is not None:
            extra_allowed.append(pending.args.original_starts_at)

    detection = detect_unoffered_times(
        reply_text,
        offered_slot_starts=[slot.starts_at for slot in offered],
        offered_slot_ends=[slot.ends_at for slot in offered],
        verified_appointment_times=verified_times,
        extra_allowed_times=extra_allowed,
        time_zone=time_zone,
    )
    if detection.has_unoffered_times:
        unoffered_time_counter.add(len(detection.unoffered_times))
        # Never log raw response text (may contain patient info); log counts only.
        logger.warning(
            "agent_unoffered_time_detected",
            unoffered_count=len(detection.unoffered_times),
            stated_count=len(detection.stated_times),
        )
