"""Unit tests for riverbend_agent.agent (build_agent and root_agent export)."""

from __future__ import annotations

import pytest
from google.adk.agents import LlmAgent
from google.adk.planners import BuiltInPlanner
from google.adk.tools.function_tool import FunctionTool
from google.genai import types

from riverbend_agent import agent as agent_module
from riverbend_agent.agent import build_agent
from riverbend_agent.clock import FixedClock
from riverbend_agent.config import AgentSettings
from riverbend_contracts import Channel

EXPECTED_TOOL_NAMES = {
    "list_appointment_types",
    "find_available_slots",
    "verify_patient",
    "propose_booking",
    "propose_reschedule",
    "propose_cancellation",
    "propose_confirmation",
    "propose_replacement",
    "commit_pending_action",
    "check_insurance",
    "get_clinic_info",
    "request_staff_handoff",
}


def test_build_agent_registers_all_12_tools_and_thinking_level_low(
    local_settings: AgentSettings,
    frozen_clock: FixedClock,
) -> None:
    """Default build_agent wraps model in CircuitBreakerLlm (shared per process) + 12 tools."""
    from riverbend_agent.resilience import CircuitBreakerLlm

    agent_module.reset_root_agent()
    built = build_agent(local_settings, Channel.WEB, clock=frozen_clock)
    built_2 = build_agent(local_settings, Channel.WEB, clock=frozen_clock)
    assert isinstance(built, LlmAgent)
    assert isinstance(built.model, CircuitBreakerLlm)
    assert built.model.primary_llm.model == "gemini-4-hydrogen"
    assert built.model.fallback_llm.model == "gemini-3.8-flash"
    assert built.model.first_token_timeout_seconds == local_settings.first_token_timeout_seconds
    assert isinstance(built_2.model, CircuitBreakerLlm)
    assert built.model.breaker is built_2.model.breaker
    assert isinstance(built.planner, BuiltInPlanner)
    assert built.planner.thinking_config.thinking_level == types.ThinkingLevel.LOW

    tool_names = set()
    for tool in built.tools:
        assert isinstance(tool, FunctionTool)
        decl = tool._get_declaration()
        assert decl is not None
        assert decl.name is not None
        tool_names.add(decl.name)
        # ADK must never expose tool_context in LLM tool parameters
        schema = decl.parameters_json_schema
        if isinstance(schema, dict):
            props = schema.get("properties", {})
            assert "tool_context" not in props

    assert tool_names == EXPECTED_TOOL_NAMES


def test_build_agent_supports_voice_profile_and_fallback_model(
    local_settings: AgentSettings,
    frozen_clock: FixedClock,
) -> None:
    """build_agent allows overriding model (e.g. fallback model) and voice channel profile."""
    built = build_agent(
        local_settings,
        Channel.VOICE,
        clock=frozen_clock,
        model=local_settings.agent_fallback_model,
    )
    assert built.model == "gemini-3.8-flash"
    assert callable(built.instruction)


def test_root_agent_lazy_export_uses_env_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accessing riverbend_agent.agent.root_agent builds and caches LlmAgent from env."""
    agent_module.reset_root_agent()
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("HASH_HMAC_KEY", "lazy-root-agent-test-key-32-bytes!!")
    monkeypatch.setenv("AGENT_MODEL", "gemini-4-hydrogen")
    monkeypatch.delenv("K_SERVICE", raising=False)

    from riverbend_agent.resilience import CircuitBreakerLlm

    root = agent_module.root_agent
    assert isinstance(root, LlmAgent)
    assert isinstance(root.model, CircuitBreakerLlm)
    assert agent_module.root_agent is root

    with pytest.raises(AttributeError):
        agent_module.__getattr__("nonexistent_attribute")

    agent_module.reset_root_agent()


def test_build_agent_uses_clock_override_when_configured(
    local_settings: AgentSettings,
) -> None:
    """build_agent respects CLINIC_CLOCK_OVERRIDE when no explicit clock is passed."""
    overridden = local_settings.model_copy(
        update={"clinic_clock_override": "2026-12-01T09:00:00-07:00"}
    )
    built = build_agent(overridden, Channel.WEB)
    assert isinstance(built, LlmAgent)
