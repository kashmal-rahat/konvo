"""Channel-agnostic LlmAgent builder and lazy root_agent export for ADK evaluation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.base_agent import BeforeAgentCallback
from google.adk.agents.llm_agent import (
    AfterToolCallback,
    BeforeToolCallback,
    OnToolErrorCallback,
)
from google.adk.models.base_llm import BaseLlm
from google.adk.planners import BuiltInPlanner
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.genai import types

from riverbend_agent.client import SchedulingApiClient
from riverbend_agent.clock import Clock, FixedClock, SystemClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.instructions import InstructionProvider
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.tools import ToolDependencies, build_tools
from riverbend_contracts import Channel

_ROOT_AGENT_CACHE: LlmAgent | None = None


def _clock_from_settings(settings: AgentSettings) -> Clock:
    override = settings.parsed_clock_override()
    if override is not None:
        return FixedClock(override)
    return SystemClock()


def build_agent(
    settings: AgentSettings,
    channel_profile: Channel = Channel.WEB,
    *,
    api_client: SchedulingApiClient | None = None,
    clock: Clock | None = None,
    model: str | BaseLlm | None = None,
    before_agent_callback: BeforeAgentCallback | None = None,
    before_tool_callback: BeforeToolCallback | None = None,
    after_tool_callback: AfterToolCallback | None = None,
    on_tool_error_callback: OnToolErrorCallback | None = None,
) -> LlmAgent:
    """Build the channel-agnostic Riverbend outpatient scheduling LlmAgent.

    Configured with parameterized model IDs (`AGENT_MODEL` / `AGENT_FALLBACK_MODEL`),
    `BuiltInPlanner(thinking_level=LOW)` (never `MINIMAL`), dynamic Denver calendar
    instructions, and all 12 structured scheduling tools.
    """
    resolved_clock = clock if clock is not None else _clock_from_settings(settings)
    resolved_client = (
        api_client if api_client is not None else SchedulingApiClient.from_settings(settings)
    )
    sealer = PendingActionSealer(settings.hash_hmac_key.get_secret_value())
    instruction_provider = InstructionProvider(
        channel=channel_profile,
        clock=resolved_clock,
        time_zone=settings.clinic_time_zone,
    )
    tools: list[Callable[..., Any] | BaseTool | BaseToolset] = list(
        build_tools(
            ToolDependencies(
                client=resolved_client,
                clock=resolved_clock,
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
    selected_model: str | BaseLlm = model if model is not None else settings.agent_model

    return LlmAgent(
        name="riverbend_scheduling_assistant",
        description=(
            "Patient-facing outpatient scheduling assistant for Riverbend General Hospital."
        ),
        model=selected_model,
        instruction=instruction_provider,
        tools=tools,
        planner=planner,
        before_agent_callback=before_agent_callback,
        before_tool_callback=before_tool_callback,
        after_tool_callback=after_tool_callback,
        on_tool_error_callback=on_tool_error_callback,
    )


def reset_root_agent() -> None:
    """Clear the cached lazy root_agent instance (intended for tests)."""
    global _ROOT_AGENT_CACHE
    _ROOT_AGENT_CACHE = None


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
    "reset_root_agent",
]
