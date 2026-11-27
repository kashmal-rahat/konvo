"""Thin ADK before_model_callback enforcing the per-turn LLM call abuse cap."""

from __future__ import annotations

import structlog
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.llm_agent import BeforeModelCallback
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from opentelemetry import metrics

from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.guards import check_llm_call_limit
from riverbend_agent.policy.messages import LLM_CALL_LIMIT_MESSAGE
from riverbend_agent.state import increment_temp_llm_call_count

logger = structlog.get_logger(__name__)
_meter = metrics.get_meter("riverbend_agent.callbacks")
_llm_limit_counter = _meter.create_counter(
    "riverbend.agent.llm_call_limit_blocks",
    description="LLM calls short-circuited due to per-turn call abuse cap.",
)


def make_before_model_callback(*, settings: AgentSettings) -> BeforeModelCallback:
    """Create a before_model_callback enforcing max_llm_calls_per_turn (default 8).

    Screening NEVER runs here; it executes strictly once per turn in before_agent_callback.
    """

    def before_model_callback(
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        _ = llm_request
        call_num = increment_temp_llm_call_count(callback_context.state)
        decision = check_llm_call_limit(
            current_llm_calls=call_num,
            max_llm_calls=settings.max_llm_calls_per_turn,
        )
        if not decision.allowed:
            _llm_limit_counter.add(1)
            logger.warning(
                "agent_llm_call_limit_exceeded",
                call_num=call_num,
                max_llm_calls=settings.max_llm_calls_per_turn,
            )
            return LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=LLM_CALL_LIMIT_MESSAGE)],
                )
            )
        return None

    return before_model_callback
