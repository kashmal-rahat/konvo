"""Voice LlmAgent and Vertex AI text-model builders (voice plan §5.2, V2.2 §3)."""

from __future__ import annotations

from dataclasses import dataclass

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.live import CascadeLive, LiveEgress, LiveIngress
from google.adk.models.base_llm import BaseLlm
from google.adk.models.google_llm import Gemini

from riverbend_agent.agent import _build_shared_agent_parts
from riverbend_agent.client import SchedulingApiClient
from riverbend_agent.clock import Clock
from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.screening import ModelArmorScreener, SafetyClassifier
from riverbend_agent.policy.voice_turns import VoiceTurnState
from riverbend_agent.resilience import CircuitBreakerLlm, ModelCircuitBreaker
from riverbend_agent.voice.callbacks import build_voice_callbacks
from riverbend_agent.voice.hooks import NOOP_VOICE_TURN_HOOKS, VoiceTurnHooks
from riverbend_agent.voice.screening import VoiceTurnScreener
from riverbend_agent.voice.turn_gate import VoiceTurnGate
from riverbend_agent.voice.vertex import vertex_client_kwargs
from riverbend_contracts import Channel


@dataclass(frozen=True)
class VoiceAgentServices:
    """Process-shared dependencies passed into per-call ``build_voice_agent``."""

    api_client: SchedulingApiClient
    clock: Clock
    classifier: SafetyClassifier
    model_armor: ModelArmorScreener
    text_model: BaseLlm


def build_voice_text_model(settings: AgentSettings) -> CircuitBreakerLlm:
    """Build the voice text CircuitBreakerLlm with Vertex clients and its own breaker.

    Uses ``voice_text_model`` / ``voice_fallback_model``, ``voice_text_location``,
    ``voice_circuit_open_seconds``, and the separate primary/fallback voice first-token
    timeouts (never reusing the text-chat web circuit breaker).
    """
    client_kwargs = vertex_client_kwargs(settings, settings.voice_text_location)
    primary = Gemini(model=settings.voice_text_model, client_kwargs=client_kwargs)
    fallback = Gemini(model=settings.voice_fallback_model, client_kwargs=client_kwargs)
    breaker = ModelCircuitBreaker(
        primary_model=settings.voice_text_model,
        fallback_model=settings.voice_fallback_model,
        failure_threshold=settings.circuit_breaker_failure_threshold,
        failure_window_seconds=settings.circuit_breaker_window_seconds,
        open_duration_seconds=settings.circuit_breaker_open_seconds,
        capacity_open_duration_seconds=settings.voice_circuit_open_seconds,
        channel=Channel.VOICE.value,
    )
    return CircuitBreakerLlm(
        model=settings.voice_text_model,
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=settings.voice_first_token_timeout_seconds,
        fallback_first_token_timeout_seconds=settings.voice_fallback_first_token_timeout_seconds,
    )


def build_voice_agent(
    settings: AgentSettings,
    *,
    turn: VoiceTurnState,
    hooks: VoiceTurnHooks = NOOP_VOICE_TURN_HOOKS,
    stt: LiveIngress,
    tts: LiveEgress,
    services: VoiceAgentServices,
    screener: VoiceTurnScreener,
) -> LlmAgent:
    """Build one per-call voice LlmAgent over CascadeLive(VoiceTurnGate, stt, tts)."""
    parts = _build_shared_agent_parts(
        settings,
        channel=Channel.VOICE,
        api_client=services.api_client,
        clock=services.clock,
    )
    gate = VoiceTurnGate(
        inner=services.text_model,
        settings=settings,
        turn=turn,
        hooks=hooks,
        screener=screener,
        instruction_provider=parts.instruction_provider,
        clock=services.clock,
    )
    callbacks = build_voice_callbacks(
        clock=services.clock,
        sealer=parts.sealer,
        turn=turn,
        hooks=hooks,
    )

    def _base_voice_instruction(_ctx: ReadonlyContext) -> str:
        return parts.instruction_provider.base_instruction

    return LlmAgent(
        name="riverbend_scheduling_assistant",
        description=(
            "Patient-facing outpatient scheduling assistant for Riverbend General Hospital."
        ),
        model=CascadeLive(model=gate, stt=stt, tts=tts),
        instruction=_base_voice_instruction,
        tools=parts.tools,
        planner=parts.planner,
        generate_content_config=parts.generate_content_config,
        before_agent_callback=callbacks.before_agent_callback,
        before_tool_callback=callbacks.before_tool_callback,
        after_tool_callback=callbacks.after_tool_callback,
        on_tool_error_callback=callbacks.on_tool_error_callback,
    )
