"""Callback bundle factory wiring all thin ADK adapters over riverbend_agent.policy."""

from __future__ import annotations

from dataclasses import dataclass

from google.adk.agents.base_agent import AfterAgentCallback, BeforeAgentCallback
from google.adk.agents.llm_agent import (
    AfterToolCallback,
    BeforeModelCallback,
    BeforeToolCallback,
    OnToolErrorCallback,
)

from riverbend_agent.adk_callbacks.audit import (
    make_after_agent_callback,
    make_after_tool_callback,
)
from riverbend_agent.adk_callbacks.before_agent import make_before_agent_callback
from riverbend_agent.adk_callbacks.before_model import make_before_model_callback
from riverbend_agent.adk_callbacks.before_tool import make_before_tool_callback
from riverbend_agent.adk_callbacks.on_tool_error import make_on_tool_error_callback
from riverbend_agent.clock import Clock
from riverbend_agent.config import AgentSettings
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.policy.screening import ModelArmorScreener, SafetyClassifier


@dataclass(frozen=True, slots=True)
class AgentCallbacks:
    """Complete set of thin ADK lifecycle callbacks enforcing Riverbend policy."""

    before_agent_callback: BeforeAgentCallback
    after_agent_callback: AfterAgentCallback
    before_model_callback: BeforeModelCallback
    before_tool_callback: BeforeToolCallback
    after_tool_callback: AfterToolCallback
    on_tool_error_callback: OnToolErrorCallback


def build_agent_callbacks(
    *,
    settings: AgentSettings,
    clock: Clock,
    sealer: PendingActionSealer,
    classifier: SafetyClassifier,
    model_armor: ModelArmorScreener,
) -> AgentCallbacks:
    """Build all six ADK callbacks delegating deterministically to riverbend_agent.policy."""
    return AgentCallbacks(
        before_agent_callback=make_before_agent_callback(
            settings=settings,
            classifier=classifier,
            model_armor=model_armor,
        ),
        after_agent_callback=make_after_agent_callback(
            clock=clock,
            time_zone=settings.clinic_time_zone,
        ),
        before_model_callback=make_before_model_callback(settings=settings),
        before_tool_callback=make_before_tool_callback(clock=clock, sealer=sealer),
        after_tool_callback=make_after_tool_callback(),
        on_tool_error_callback=make_on_tool_error_callback(),
    )
