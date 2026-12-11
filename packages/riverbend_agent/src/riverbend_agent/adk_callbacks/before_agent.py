"""Thin ADK before_agent_callback running once-per-turn screening and session turn caps."""

from __future__ import annotations

import structlog
from google.adk.agents.base_agent import BeforeAgentCallback
from google.adk.agents.callback_context import CallbackContext
from google.genai import types

from riverbend_agent.adk_callbacks.metrics import record_screening_metrics, turn_limit_counter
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
            turn_limit_counter.add(1)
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

        record_screening_metrics(result)

        if result.action == ScreeningAction.SHORT_CIRCUIT_EMERGENCY:
            emergency_msg = result.short_circuit_message or ""
            return types.Content(
                role="model",
                parts=[types.Part.from_text(text=emergency_msg)],
            )

        if result.action == ScreeningAction.BLOCK_INJECTION:
            block_msg = result.short_circuit_message or ""
            return types.Content(
                role="model",
                parts=[types.Part.from_text(text=block_msg)],
            )

        if result.action == ScreeningAction.REFUSE_MEDICAL_ADVICE:
            set_temp_medical_advice_refusal(callback_context.state, result.medical_advice_directive)

        return None

    return before_agent_callback
