"""Voice-specific ADK lifecycle callbacks delegating to shared tool gates and TurnSource."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from google.adk.agents.base_agent import BeforeAgentCallback
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.llm_agent import (
    AfterToolCallback,
    BeforeToolCallback,
    OnToolErrorCallback,
)
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

from riverbend_agent.adk_callbacks.audit import make_after_tool_callback
from riverbend_agent.adk_callbacks.before_tool import make_before_tool_callback
from riverbend_agent.adk_callbacks.on_tool_error import make_on_tool_error_callback
from riverbend_agent.adk_callbacks.turn_source import VoiceTurnSource
from riverbend_agent.clock import Clock
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.policy.voice_turns import VoiceTurnState
from riverbend_agent.state import set_channel
from riverbend_agent.voice.hooks import VoiceTurnHooks
from riverbend_contracts import Channel


@dataclass(frozen=True, slots=True)
class VoiceCallbacks:
    """Lifecycle callbacks installed on the voice LlmAgent (no before_model or after_agent)."""

    before_agent_callback: BeforeAgentCallback
    before_tool_callback: BeforeToolCallback
    after_tool_callback: AfterToolCallback
    on_tool_error_callback: OnToolErrorCallback


def _make_voice_before_agent_callback(turn: VoiceTurnState) -> BeforeAgentCallback:
    """Capture live session state and mark Channel.VOICE once per call (F5)."""

    def voice_before_agent_callback(callback_context: CallbackContext) -> None:
        set_channel(callback_context.state, Channel.VOICE)
        turn.session_state = callback_context.state
        return None

    return voice_before_agent_callback


def _make_voice_before_tool_callback(
    *,
    clock: Clock,
    sealer: PendingActionSealer,
    turn: VoiceTurnState,
    hooks: VoiceTurnHooks,
) -> BeforeToolCallback:
    """Run shared tool gates with VoiceTurnSource, then notify hooks.on_tool_started."""
    shared_before_tool = make_before_tool_callback(
        clock=clock,
        sealer=sealer,
        turn_source=VoiceTurnSource(turn, hooks),
    )

    async def voice_before_tool_callback(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        if callable(shared_before_tool):
            result = shared_before_tool(tool, args, tool_context)
            if isinstance(result, dict):
                return result
        hooks.on_tool_started(tool.name)
        return None

    return voice_before_tool_callback


def build_voice_callbacks(
    *,
    clock: Clock,
    sealer: PendingActionSealer,
    turn: VoiceTurnState,
    hooks: VoiceTurnHooks,
) -> VoiceCallbacks:
    """Build the four callbacks used by the voice agent (V2.2 §2)."""
    return VoiceCallbacks(
        before_agent_callback=_make_voice_before_agent_callback(turn),
        before_tool_callback=_make_voice_before_tool_callback(
            clock=clock,
            sealer=sealer,
            turn=turn,
            hooks=hooks,
        ),
        after_tool_callback=make_after_tool_callback(),
        on_tool_error_callback=make_on_tool_error_callback(),
    )
