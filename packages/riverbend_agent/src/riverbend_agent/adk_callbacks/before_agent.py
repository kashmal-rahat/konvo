"""Thin ADK before_agent_callback running once-per-turn screening and session turn caps."""

from __future__ import annotations

import structlog
from google.adk.agents.base_agent import BeforeAgentCallback
from google.adk.agents.callback_context import CallbackContext
from google.genai import types
from opentelemetry import metrics

from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.guards import check_turn_limit
from riverbend_agent.policy.messages import format_session_limit_message
from riverbend_agent.policy.screening import (
    ModelArmorScreener,
    SafetyClassifier,
    ScreeningAction,
    screen_user_input,
)
from riverbend_agent.state import (
    get_clinic_contact,
    get_turn_count,
    increment_turn_count,
    reset_temp_llm_call_count,
    set_pending_action,
    set_temp_medical_advice_refusal,
    set_temp_user_message_text,
)

logger = structlog.get_logger(__name__)
_meter = metrics.get_meter("riverbend_agent.callbacks")
_screening_counter = _meter.create_counter(
    "riverbend.agent.screening_runs",
    description="Once-per-turn user input screening decisions.",
)
_screening_fail_open_counter = _meter.create_counter(
    "riverbend.agent.screening_fail_open",
    description="Screening timeouts/errors that failed open.",
)
_emergency_counter = _meter.create_counter(
    "riverbend.agent.emergency_short_circuits",
    description="Emergency 911/988 short-circuit triggers.",
)
_injection_counter = _meter.create_counter(
    "riverbend.agent.injection_blocks",
    description="Prompt-injection / jailbreak blocks from Model Armor.",
)
_non_blocking_armor_counter = _meter.create_counter(
    "riverbend.agent.model_armor_non_blocking_matches",
    description="Non-blocking Model Armor filter matches (e.g. SDP/RAI) for telemetry.",
)
_medical_refusal_counter = _meter.create_counter(
    "riverbend.agent.medical_advice_refusals",
    description="Medical-advice refusal directives injected.",
)
_turn_limit_counter = _meter.create_counter(
    "riverbend.agent.turn_limit_blocks",
    description="Turns short-circuited due to per-session turn abuse cap.",
)


def _extract_user_text(callback_context: CallbackContext) -> str:
    content = callback_context.user_content
    if content is None or not content.parts:
        return ""
    texts = [part.text for part in content.parts if part.text]
    return "\n".join(texts).strip()


def make_before_agent_callback(
    *,
    settings: AgentSettings,
    classifier: SafetyClassifier,
    model_armor: ModelArmorScreener,
) -> BeforeAgentCallback:
    """Create the ADK before_agent_callback enforcing turn cap and once-per-turn screening."""

    async def before_agent_callback(callback_context: CallbackContext) -> types.Content | None:
        user_text = _extract_user_text(callback_context)
        reset_temp_llm_call_count(callback_context.state)
        set_temp_medical_advice_refusal(callback_context.state, None)
        set_temp_user_message_text(callback_context.state, user_text)

        # Enforce per-session turn cap (40 turns default) before invoking screeners or LLM.
        turn_decision = check_turn_limit(
            current_turn_count=get_turn_count(callback_context.state),
            max_turns=settings.max_turns_per_session,
        )
        if not turn_decision.allowed:
            _turn_limit_counter.add(1)
            # This branch returns before the turn is counted, so the end-of-turn stale check
            # would keep an earlier proposal. The patient typed instead of confirming: clear it
            # so its Confirm card can no longer commit (F-04).
            set_pending_action(callback_context.state, None)
            logger.info(
                "agent_session_turn_limit_reached", max_turns=settings.max_turns_per_session
            )
            cached = get_clinic_contact(callback_context.state)
            msg = format_session_limit_message(
                clinic_phone=cached.clinic_phone if cached else None,
                office_hours_summary=cached.office_hours_summary if cached else None,
            )
            return types.Content(role="model", parts=[types.Part.from_text(text=msg)])

        increment_turn_count(callback_context.state)

        result = await screen_user_input(
            user_text,
            classifier=classifier,
            model_armor=model_armor,
            is_structured_button_event=False,
            budget_seconds=settings.screening_timeout_seconds,
        )

        _screening_counter.add(
            1,
            {
                "action": result.action.value,
                "tier": result.tier,
                "fail_closed": str(result.fail_closed).lower(),
            },
        )
        if result.model_armor_failed_open:
            _screening_fail_open_counter.add(1, {"component": "model_armor"})
        if result.classifier_failed_open:
            _screening_fail_open_counter.add(1, {"component": "classifier"})

        if result.action == ScreeningAction.SHORT_CIRCUIT_EMERGENCY:
            _emergency_counter.add(
                1,
                {"tier": result.tier, "fail_closed": str(result.fail_closed).lower()},
            )
            logger.warning(
                "agent_emergency_short_circuit",
                tier=result.tier,
                fail_closed=result.fail_closed,
            )
            emergency_msg = result.short_circuit_message or ""
            return types.Content(
                role="model",
                parts=[types.Part.from_text(text=emergency_msg)],
            )

        if result.action == ScreeningAction.BLOCK_INJECTION:
            _injection_counter.add(1)
            logger.warning(
                "agent_prompt_injection_blocked",
                matched_filters=list(result.model_armor_matched_filters),
            )
            block_msg = result.short_circuit_message or ""
            return types.Content(
                role="model",
                parts=[types.Part.from_text(text=block_msg)],
            )

        if result.model_armor_matched_filters:
            for filter_name in result.model_armor_matched_filters:
                _non_blocking_armor_counter.add(1, {"filter": filter_name})

        if result.action == ScreeningAction.REFUSE_MEDICAL_ADVICE:
            _medical_refusal_counter.add(1)
            logger.info("agent_medical_advice_directive_set", tier=result.tier)
            set_temp_medical_advice_refusal(callback_context.state, result.medical_advice_directive)

        return None

    return before_agent_callback
