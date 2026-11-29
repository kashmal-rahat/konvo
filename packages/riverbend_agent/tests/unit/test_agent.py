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


def test_build_agent_priority_paygo_headers_on_off_and_merge(
    local_settings: AgentSettings,
    frozen_clock: FixedClock,
) -> None:
    """Priority PayGo headers are attached only when enabled and preserve existing config fields."""
    off_agent = build_agent(local_settings, Channel.WEB, clock=frozen_clock)
    assert (
        off_agent.generate_content_config is None
        or off_agent.generate_content_config.http_options is None
    )

    priority_settings = local_settings.model_copy(update={"gemini_priority_paygo": True})
    on_agent = build_agent(priority_settings, Channel.WEB, clock=frozen_clock)
    assert on_agent.generate_content_config is not None
    assert on_agent.generate_content_config.http_options is not None
    assert on_agent.generate_content_config.http_options.headers == {
        "X-Vertex-AI-LLM-Shared-Request-Type": "priority",
        "X-Vertex-AI-LLM-Request-Type": "shared",
    }

    # Merge into base config that has no http_options yet
    no_http_cfg = types.GenerateContentConfig(temperature=0.3)
    merged_no_http = build_agent(
        priority_settings,
        Channel.WEB,
        clock=frozen_clock,
        generate_content_config=no_http_cfg,
    )
    assert merged_no_http.generate_content_config is not None
    assert merged_no_http.generate_content_config.temperature == 0.3
    assert merged_no_http.generate_content_config.http_options is not None
    assert merged_no_http.generate_content_config.http_options.headers == {
        "X-Vertex-AI-LLM-Shared-Request-Type": "priority",
        "X-Vertex-AI-LLM-Request-Type": "shared",
    }

    base_config = types.GenerateContentConfig(
        temperature=0.2,
        http_options=types.HttpOptions(headers={"X-Custom-Test": "keep-me"}),
    )
    merged_agent = build_agent(
        priority_settings,
        Channel.WEB,
        clock=frozen_clock,
        generate_content_config=base_config,
    )
    assert merged_agent.generate_content_config is not None
    assert merged_agent.generate_content_config.temperature == 0.2
    assert merged_agent.generate_content_config.http_options is not None
    assert merged_agent.generate_content_config.http_options.headers == {
        "X-Custom-Test": "keep-me",
        "X-Vertex-AI-LLM-Shared-Request-Type": "priority",
        "X-Vertex-AI-LLM-Request-Type": "shared",
    }
    # Original caller config must not be mutated
    assert base_config.http_options is not None
    assert base_config.http_options.headers == {"X-Custom-Test": "keep-me"}


async def test_priority_paygo_headers_reach_both_primary_and_fallback_via_runner(
    local_settings: AgentSettings,
    frozen_clock: FixedClock,
) -> None:
    """ADK Runner delivers Priority PayGo headers and correct model name to primary and fallback."""
    from collections.abc import AsyncGenerator

    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.google_llm import _ResourceExhaustedError
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai.errors import ClientError
    from pydantic import ConfigDict, Field

    from riverbend_agent.agent import build_resilient_model
    from riverbend_agent.resilience import ModelCircuitBreaker

    class _RecordingLlm(BaseLlm):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        recorded_models: list[str | None] = Field(default_factory=list)
        recorded_headers: list[dict[str, str]] = Field(default_factory=list)
        raise_429: bool = False

        async def generate_content_async(
            self,
            llm_request: LlmRequest,
            stream: bool = False,
        ) -> AsyncGenerator[LlmResponse]:
            _ = stream
            self.recorded_models.append(llm_request.model)
            headers = (
                dict(llm_request.config.http_options.headers)
                if llm_request.config.http_options and llm_request.config.http_options.headers
                else {}
            )
            self.recorded_headers.append(headers)
            if llm_request.config.http_options and llm_request.config.http_options.headers:
                llm_request.config.http_options.headers["x-primary-mutated"] = "yes"
            if self.raise_429:
                ce = ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})
                raise _ResourceExhaustedError(ce)
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="hello")]),
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    traffic_type=types.TrafficType.ON_DEMAND_PRIORITY,
                ),
            )

    priority_settings = local_settings.model_copy(update={"gemini_priority_paygo": True})
    primary = _RecordingLlm(model=priority_settings.agent_model, raise_429=True)
    fallback = _RecordingLlm(model=priority_settings.agent_fallback_model, raise_429=False)
    breaker = ModelCircuitBreaker(
        primary_model=priority_settings.agent_model,
        fallback_model=priority_settings.agent_fallback_model,
        capacity_open_duration_seconds=60.0,
    )
    wrapper = build_resilient_model(
        priority_settings,
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
    )
    agent = build_agent(
        priority_settings,
        Channel.WEB,
        clock=frozen_clock,
        model=wrapper,
    )
    session_service = InMemorySessionService()
    await session_service.create_session(app_name="test", user_id="u1", session_id="s1")
    runner = Runner(agent=agent, app_name="test", session_service=session_service)

    texts: list[str] = []
    async for ev in runner.run_async(
        user_id="u1",
        session_id="s1",
        new_message=types.Content(role="user", parts=[types.Part.from_text(text="Hi")]),
    ):
        if ev.content and ev.content.parts:
            for p in ev.content.parts:
                if p.text:
                    texts.append(p.text)

    assert "".join(texts) == "hello"
    expected_headers = {
        "X-Vertex-AI-LLM-Shared-Request-Type": "priority",
        "X-Vertex-AI-LLM-Request-Type": "shared",
    }
    assert primary.recorded_models == [priority_settings.agent_model]
    assert fallback.recorded_models == [priority_settings.agent_fallback_model]
    assert primary.recorded_headers == [expected_headers]
    assert fallback.recorded_headers == [expected_headers]
    assert "x-primary-mutated" not in fallback.recorded_headers[0]


def test_build_agent_passes_booking_window_setting_to_instructions(
    local_settings: AgentSettings,
) -> None:
    """build_agent wires MAX_BOOKING_HORIZON_DAYS into the instruction calendar."""
    from riverbend_agent.instructions import InstructionProvider

    from .conftest import FROZEN_NOW, FakeContext

    settings = local_settings.model_copy(update={"max_booking_horizon_days": 10})
    built = build_agent(settings, Channel.WEB, clock=FixedClock(FROZEN_NOW))
    assert isinstance(built.instruction, InstructionProvider)
    text = built.instruction(FakeContext())  # type: ignore[arg-type]
    assert "- last_bookable_date: Fri 2026-12-11 (MST)" in text
    assert "2026-12-12" not in text
