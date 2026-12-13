"""Channel-agnostic LlmAgent builder and lazy root_agent export for ADK evaluation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.base_agent import AfterAgentCallback, BeforeAgentCallback
from google.adk.agents.llm_agent import (
    AfterToolCallback,
    BeforeModelCallback,
    BeforeToolCallback,
    OnToolErrorCallback,
)
from google.adk.models.base_llm import BaseLlm
from google.adk.models.registry import LLMRegistry
from google.adk.planners import BuiltInPlanner
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.genai import types

from riverbend_agent.adk_callbacks import build_agent_callbacks
from riverbend_agent.client import SchedulingApiClient, build_default_screeners
from riverbend_agent.clock import Clock, FixedClock, SystemClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.instructions import InstructionProvider
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.policy.screening import ModelArmorScreener, SafetyClassifier
from riverbend_agent.resilience import CircuitBreakerLlm, ModelCircuitBreaker
from riverbend_agent.tools import ToolDependencies, build_tools
from riverbend_contracts import Channel

_ROOT_AGENT_CACHE: LlmAgent | None = None
_PROCESS_CIRCUIT_BREAKERS: dict[
    tuple[str, str, str, int, float, float, float], ModelCircuitBreaker
] = {}

PRIORITY_PAYGO_HEADERS: dict[str, str] = {
    "X-Vertex-AI-LLM-Shared-Request-Type": "priority",
    "X-Vertex-AI-LLM-Request-Type": "shared",
}


def _get_process_circuit_breaker(
    settings: AgentSettings,
    *,
    channel: str = Channel.WEB.value,
) -> ModelCircuitBreaker:
    """Return the shared per-process ModelCircuitBreaker for the given settings and channel."""
    key = (
        channel,
        settings.agent_model,
        settings.agent_fallback_model,
        settings.circuit_breaker_failure_threshold,
        settings.circuit_breaker_window_seconds,
        settings.circuit_breaker_open_seconds,
        settings.circuit_breaker_capacity_open_seconds,
    )
    breaker = _PROCESS_CIRCUIT_BREAKERS.get(key)
    if breaker is None:
        breaker = ModelCircuitBreaker(
            primary_model=settings.agent_model,
            fallback_model=settings.agent_fallback_model,
            failure_threshold=settings.circuit_breaker_failure_threshold,
            failure_window_seconds=settings.circuit_breaker_window_seconds,
            open_duration_seconds=settings.circuit_breaker_open_seconds,
            capacity_open_duration_seconds=settings.circuit_breaker_capacity_open_seconds,
            channel=channel,
        )
        _PROCESS_CIRCUIT_BREAKERS[key] = breaker
    return breaker


def reset_process_circuit_breakers() -> None:
    """Clear per-process circuit breakers (intended for test isolation)."""
    _PROCESS_CIRCUIT_BREAKERS.clear()


def _clock_from_settings(settings: AgentSettings) -> Clock:
    override = settings.parsed_clock_override()
    if override is not None:
        return FixedClock(override)
    return SystemClock()


def build_resilient_model(
    settings: AgentSettings,
    *,
    primary_llm: BaseLlm | None = None,
    fallback_llm: BaseLlm | None = None,
    breaker: ModelCircuitBreaker | None = None,
    channel: str = Channel.WEB.value,
) -> CircuitBreakerLlm:
    """Wrap primary and fallback models in a per-instance CircuitBreakerLlm."""
    resolved_primary = primary_llm or LLMRegistry.new_llm(settings.agent_model)
    resolved_fallback = fallback_llm or LLMRegistry.new_llm(settings.agent_fallback_model)
    resolved_breaker = breaker or ModelCircuitBreaker(
        primary_model=settings.agent_model,
        fallback_model=settings.agent_fallback_model,
        failure_threshold=settings.circuit_breaker_failure_threshold,
        failure_window_seconds=settings.circuit_breaker_window_seconds,
        open_duration_seconds=settings.circuit_breaker_open_seconds,
        capacity_open_duration_seconds=settings.circuit_breaker_capacity_open_seconds,
        channel=channel,
    )
    return CircuitBreakerLlm(
        model=settings.agent_model,
        primary_llm=resolved_primary,
        fallback_llm=resolved_fallback,
        breaker=resolved_breaker,
        first_token_timeout_seconds=settings.first_token_timeout_seconds,
    )


def _chain_callbacks[CallbackT](
    guardrail: CallbackT | list[CallbackT],
    extra: CallbackT | list[CallbackT] | None,
) -> CallbackT | list[CallbackT]:
    """Chain caller callbacks AFTER Riverbend guardrails (first-non-None-wins in ADK)."""
    if extra is None:
        return guardrail
    chained: list[CallbackT] = list(guardrail) if isinstance(guardrail, list) else [guardrail]
    if isinstance(extra, list):
        chained.extend(extra)
    else:
        chained.append(extra)
    return chained


def _resolve_generate_content_config(
    base_config: types.GenerateContentConfig | None,
    *,
    priority_paygo: bool,
) -> types.GenerateContentConfig | None:
    """Merge Vertex AI Priority PayGo headers into generate_content_config without mutating."""
    if not priority_paygo:
        return base_config
    if base_config is None:
        return types.GenerateContentConfig(
            http_options=types.HttpOptions(headers=dict(PRIORITY_PAYGO_HEADERS))
        )
    if base_config.http_options is None:
        merged_http_options = types.HttpOptions(headers=dict(PRIORITY_PAYGO_HEADERS))
    else:
        merged_headers = dict(base_config.http_options.headers or {})
        merged_headers.update(PRIORITY_PAYGO_HEADERS)
        merged_http_options = base_config.http_options.model_copy(
            update={"headers": merged_headers}
        )
    return base_config.model_copy(update={"http_options": merged_http_options})


@dataclass(frozen=True, slots=True)
class _SharedAgentParts:
    """Channel-independent components shared by build_agent and build_voice_agent."""

    sealer: PendingActionSealer
    instruction_provider: InstructionProvider
    tools: list[Callable[..., Any] | BaseTool | BaseToolset]
    planner: BuiltInPlanner
    generate_content_config: types.GenerateContentConfig | None


def _build_shared_agent_parts(
    settings: AgentSettings,
    *,
    channel: Channel,
    api_client: SchedulingApiClient,
    clock: Clock,
    generate_content_config: types.GenerateContentConfig | None = None,
) -> _SharedAgentParts:
    """Build sealer, instruction provider, all 12 tools, planner, and content config."""
    sealer = PendingActionSealer(settings.hash_hmac_key.get_secret_value())
    instruction_provider = InstructionProvider(
        channel=channel,
        clock=clock,
        time_zone=settings.clinic_time_zone,
        booking_horizon_days=settings.max_booking_horizon_days,
    )
    tools: list[Callable[..., Any] | BaseTool | BaseToolset] = list(
        build_tools(
            ToolDependencies(
                client=api_client,
                clock=clock,
                sealer=sealer,
                settings=settings,
            )
        )
    )
    planner = BuiltInPlanner(
        thinking_config=types.ThinkingConfig(
            thinking_level=types.ThinkingLevel(settings.thinking_level),
            include_thoughts=False,
        )
    )
    resolved_config = _resolve_generate_content_config(
        generate_content_config,
        priority_paygo=settings.gemini_priority_paygo,
    )
    return _SharedAgentParts(
        sealer=sealer,
        instruction_provider=instruction_provider,
        tools=tools,
        planner=planner,
        generate_content_config=resolved_config,
    )


def build_agent(
    settings: AgentSettings,
    channel_profile: Channel = Channel.WEB,
    *,
    api_client: SchedulingApiClient | None = None,
    clock: Clock | None = None,
    model: str | BaseLlm | None = None,
    circuit_breaker: ModelCircuitBreaker | None = None,
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    generate_content_config: types.GenerateContentConfig | None = None,
    before_agent_callback: BeforeAgentCallback | None = None,
    after_agent_callback: AfterAgentCallback | None = None,
    before_model_callback: BeforeModelCallback | None = None,
    before_tool_callback: BeforeToolCallback | None = None,
    after_tool_callback: AfterToolCallback | None = None,
    on_tool_error_callback: OnToolErrorCallback | None = None,
) -> LlmAgent:
    """Build the channel-agnostic Riverbend outpatient scheduling LlmAgent.

    Configured with parameterized model IDs (`AGENT_MODEL` / `AGENT_FALLBACK_MODEL`),
    `BuiltInPlanner(thinking_level=LOW)` (never `MINIMAL`), dynamic Denver calendar
    instructions, all 12 structured scheduling tools, and deterministic M6 guardrail
    callbacks over ``riverbend_agent.policy``.
    """
    resolved_clock = clock if clock is not None else _clock_from_settings(settings)
    resolved_client = (
        api_client if api_client is not None else SchedulingApiClient.from_settings(settings)
    )
    parts = _build_shared_agent_parts(
        settings,
        channel=channel_profile,
        api_client=resolved_client,
        clock=resolved_clock,
        generate_content_config=generate_content_config,
    )

    if model is not None:
        selected_model: str | BaseLlm = model
    else:
        resolved_breaker = circuit_breaker or _get_process_circuit_breaker(
            settings,
            channel=channel_profile.value,
        )
        selected_model = build_resilient_model(
            settings,
            breaker=resolved_breaker,
            channel=channel_profile.value,
        )

    default_classifier, default_armor = build_default_screeners(settings)
    callbacks = build_agent_callbacks(
        settings=settings,
        clock=resolved_clock,
        sealer=parts.sealer,
        classifier=classifier if classifier is not None else default_classifier,
        model_armor=model_armor if model_armor is not None else default_armor,
    )

    return LlmAgent(
        name="riverbend_scheduling_assistant",
        description=(
            "Patient-facing outpatient scheduling assistant for Riverbend General Hospital."
        ),
        model=selected_model,
        instruction=parts.instruction_provider,
        tools=parts.tools,
        planner=parts.planner,
        generate_content_config=parts.generate_content_config,
        before_agent_callback=_chain_callbacks(
            callbacks.before_agent_callback, before_agent_callback
        ),
        after_agent_callback=_chain_callbacks(callbacks.after_agent_callback, after_agent_callback),
        before_model_callback=_chain_callbacks(
            callbacks.before_model_callback, before_model_callback
        ),
        before_tool_callback=_chain_callbacks(callbacks.before_tool_callback, before_tool_callback),
        after_tool_callback=_chain_callbacks(callbacks.after_tool_callback, after_tool_callback),
        on_tool_error_callback=_chain_callbacks(
            callbacks.on_tool_error_callback, on_tool_error_callback
        ),
    )


def reset_root_agent() -> None:
    """Clear the cached lazy root_agent instance and per-process circuit breakers (for tests)."""
    global _ROOT_AGENT_CACHE
    _ROOT_AGENT_CACHE = None
    reset_process_circuit_breakers()


def __getattr__(name: str) -> LlmAgent:
    """Lazily expose `root_agent` for `adk eval` / `AgentEvaluator` without import-time env I/O."""
    global _ROOT_AGENT_CACHE
    if name == "root_agent":
        if _ROOT_AGENT_CACHE is None:
            _ROOT_AGENT_CACHE = build_agent(AgentSettings(), Channel.WEB)
        return _ROOT_AGENT_CACHE
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


__all__ = [
    "build_agent",
    "build_resilient_model",
    "reset_process_circuit_breakers",
    "reset_root_agent",
]
