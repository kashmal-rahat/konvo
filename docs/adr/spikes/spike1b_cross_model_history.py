"""Spike 1b (ADR-001 Addendum): Cross-model history (``AGENT_MODEL`` -> ``AGENT_FALLBACK_MODEL``).

Verifies that when a mid-conversation 429 or timeout switches a session from the primary model
(``AGENT_MODEL``, default ``gemini-4-hydrogen``) to the fallback model (``AGENT_FALLBACK_MODEL``,
default ``gemini-3.8-flash``) on ``GOOGLE_CLOUD_LOCATION=global`` (or ``us``) with the same
``BuiltInPlanner`` (``thinking_level=LOW``, ``include_thoughts=False``), the fallback model
accepts:
  1. Prior primary-model tool-calling turns (including any ``thought_signature`` parts),
  2. Gateway-written text-only button-commit events (``[pressed Confirm]`` + outcome text), and
  3. Subsequent turns,
and responds with HTTP 200, zero ``thought_signature``/400 errors, coherent recall, and working
tool calls.

Requires live GCP ADC credentials and ``GOOGLE_CLOUD_PROJECT`` in the environment.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import AsyncGenerator
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.events import Event, EventActions
from google.adk.models.base_llm import BaseLlm
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.planners import BuiltInPlanner
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from google.genai.errors import APIError
from pydantic import ConfigDict


def fake_propose_booking(slot_label: str, patient_name: str) -> dict[str, str]:
    """Propose booking an appointment slot for a patient."""
    return {
        "status": "pending_confirmation",
        "pending_action_id": "pa-spike-1b",
        "readback": f"Book Follow-up Visit on {slot_label} for {patient_name}.",
    }


def fake_get_clinic_hours() -> dict[str, str]:
    """Return clinic office hours for Riverbend General Hospital."""
    return {
        "status": "ok",
        "hours": "Mon-Wed & Fri 08:00-17:00, Thu 08:00-19:00, Sat 09:00-13:00 (America/Denver).",
    }


class _Spike429RetryLlm(BaseLlm):
    """Spike-only wrapper retrying individual HTTP 429 calls to build the primary-model history."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    inner: Gemini
    max_attempts: int = 15
    retry_delay_seconds: float = 2.0

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        for attempt in range(1, self.max_attempts + 1):
            t0 = time.perf_counter()
            try:
                async for chunk in self.inner.generate_content_async(llm_request, stream=stream):
                    elapsed = time.perf_counter() - t0
                    usage = chunk.usage_metadata
                    tt = (
                        usage.traffic_type.value
                        if usage is not None and usage.traffic_type is not None
                        else None
                    )
                    parts = chunk.content.parts if chunk.content and chunk.content.parts else []
                    sigs = sum(1 for p in parts if getattr(p, "thought_signature", None))
                    print(
                        f"    [{self.model}] call attempt {attempt}/{self.max_attempts} "
                        f"HTTP=200 in {elapsed:.2f}s traffic_type={tt} thought_signatures={sigs}",
                        flush=True,
                    )
                    yield chunk
                return
            except APIError as exc:
                elapsed = time.perf_counter() - t0
                if exc.code == 429 and attempt < self.max_attempts:
                    print(
                        f"    [{self.model}] call attempt {attempt}/{self.max_attempts} "
                        f"got HTTP 429 in {elapsed:.2f}s; "
                        f"retrying in {self.retry_delay_seconds}s...",
                        flush=True,
                    )
                    await asyncio.sleep(self.retry_delay_seconds)
                    continue
                raise


def _build_spike_agent(
    model_name: str,
    *,
    priority_paygo: bool = False,
    retry_429_for_setup: bool = False,
) -> LlmAgent:
    generate_content_config: types.GenerateContentConfig | None = None
    if priority_paygo:
        generate_content_config = types.GenerateContentConfig(
            http_options=types.HttpOptions(
                headers={
                    "X-Vertex-AI-LLM-Shared-Request-Type": "priority",
                    "X-Vertex-AI-LLM-Request-Type": "shared",
                }
            )
        )
    model_obj: str | BaseLlm = (
        _Spike429RetryLlm(model=model_name, inner=Gemini(model=model_name))
        if retry_429_for_setup
        else model_name
    )
    return LlmAgent(
        name="spike1b_agent",
        model=model_obj,
        instruction=(
            "You are Riverbend General Hospital's scheduling assistant. "
            "When asked to book a Follow-up Visit on Tue Dec 1 10:30 AM MST for Jane Doe, "
            "call fake_propose_booking and read back the proposal asking for confirmation. "
            "When asked about office hours, call fake_get_clinic_hours. Keep replies concise."
        ),
        tools=[fake_propose_booking, fake_get_clinic_hours],
        generate_content_config=generate_content_config,
        planner=BuiltInPlanner(
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.LOW,
                include_thoughts=False,
            )
        ),
    )


async def _run_turn(
    runner: Runner,
    *,
    user_id: str,
    session_id: str,
    text: str,
) -> tuple[str, float, list[str], list[str]]:
    t0 = time.perf_counter()
    parts_text: list[str] = []
    tool_calls: list[str] = []
    traffic_types: list[str] = []
    async for ev in runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=types.Content(
            role="user",
            parts=[types.Part.from_text(text=text)],
        ),
    ):
        usage = getattr(ev, "usage_metadata", None)
        if usage is not None and getattr(usage, "traffic_type", None) is not None:
            raw_tt = usage.traffic_type
            tt_str = raw_tt.value if hasattr(raw_tt, "value") else str(raw_tt)
            traffic_types.append(tt_str)
        if ev.content and ev.content.parts:
            for part in ev.content.parts:
                if part.function_call and part.function_call.name:
                    tool_calls.append(part.function_call.name)
                if part.text and not getattr(part, "thought", False):
                    parts_text.append(part.text)
    return "".join(parts_text).strip(), time.perf_counter() - t0, tool_calls, traffic_types


def _count_thought_signatures(events: list[Any]) -> int:
    count = 0
    for ev in events:
        if not ev.content or not ev.content.parts:
            continue
        for part in ev.content.parts:
            if getattr(part, "thought_signature", None):
                count += 1
    return count


async def main() -> None:
    """Run live primary-model history, then a fallback-model continuation on the same session."""
    project = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if not project:
        print("ERROR: Set GOOGLE_CLOUD_PROJECT in the environment before running.", file=sys.stderr)
        raise SystemExit(1)

    location = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
    os.environ["GOOGLE_CLOUD_LOCATION"] = location
    os.environ["GOOGLE_GENAI_USE_ENTERPRISE"] = "TRUE"

    primary_model = os.environ.get("AGENT_MODEL", "gemini-4-hydrogen")
    fallback_model = os.environ.get("AGENT_FALLBACK_MODEL", "gemini-3.8-flash")
    priority_paygo = os.environ.get("GEMINI_PRIORITY_PAYGO", "false").strip().lower() == "true"
    print(
        f"Config: location={location}, primary={primary_model}, "
        f"fallback={fallback_model}, priority_paygo={priority_paygo}",
        flush=True,
    )

    session_service = InMemorySessionService()
    app_name = "spike1b"
    user_id = "u1"
    session_id = "s1"
    await session_service.create_session(app_name=app_name, user_id=user_id, session_id=session_id)

    primary_runner = Runner(
        agent=_build_spike_agent(
            primary_model,
            priority_paygo=priority_paygo,
            retry_429_for_setup=True,
        ),
        app_name=app_name,
        session_service=session_service,
    )

    # Turn 1 (primary model): tool call + readback
    t1_text, t1_sec, t1_tools, t1_tt = await _run_turn(
        primary_runner,
        user_id=user_id,
        session_id=session_id,
        text="Please book a Follow-up Visit for Jane Doe on Tue Dec 1 at 10:30 AM MST.",
    )
    print(
        f"Turn 1 [{primary_model}] HTTP=200 ({t1_sec:.2f}s) "
        f"tools={t1_tools} traffic_type={t1_tt}: {t1_text}",
        flush=True,
    )

    # Gateway direct button commit (0 LLM calls, text-only events per ADR-001)
    session = await session_service.get_session(
        app_name=app_name, user_id=user_id, session_id=session_id
    )
    if session is None:
        raise RuntimeError("Session disappeared unexpectedly.")
    await session_service.append_event(
        session,
        Event(
            invocation_id="btn-confirm-1b",
            author="user",
            content=types.Content(
                role="user",
                parts=[types.Part.from_text(text="[pressed Confirm]")],
            ),
        ),
    )
    await session_service.append_event(
        session,
        Event(
            invocation_id="btn-confirm-1b",
            author="spike1b_agent",
            content=types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=(
                            "Booked: Follow-up Visit, Tue Dec 1, 2026 at 10:30 AM MST. "
                            "Confirmation code 7KQ4-M2XD."
                        )
                    )
                ],
            ),
            actions=EventActions(
                state_delta={
                    "pending_action": None,
                    "last_action_outcome": {
                        "action_type": "book",
                        "status": "succeeded",
                        "summary": "Booked Follow-up Visit on Tue Dec 1, 2026 at 10:30 AM MST",
                        "code_last4": "M2XD",
                    },
                }
            ),
        ),
    )

    session_before_switch = await session_service.get_session(
        app_name=app_name, user_id=user_id, session_id=session_id
    )
    if session_before_switch is None:
        raise RuntimeError("Session disappeared before model switch.")
    sig_count = _count_thought_signatures(session_before_switch.events)
    print(
        f"Session history before switch: {len(session_before_switch.events)} events, "
        f"{sig_count} part(s) with thought_signature",
        flush=True,
    )

    # Switch mid-conversation to the fallback model on the same session & planner
    fallback_runner = Runner(
        agent=_build_spike_agent(
            fallback_model,
            priority_paygo=priority_paygo,
            retry_429_for_setup=False,
        ),
        app_name=app_name,
        session_service=session_service,
    )

    # Turn 2 (fallback model): recall the code from primary + button-commit history, call a tool
    t2_text, t2_sec, t2_tools, t2_tt = await _run_turn(
        fallback_runner,
        user_id=user_id,
        session_id=session_id,
        text="Can you repeat my confirmation code and also tell me your office hours?",
    )
    print(
        f"Turn 2 [{fallback_model}] HTTP=200 ({t2_sec:.2f}s) "
        f"tools={t2_tools} traffic_type={t2_tt}: {t2_text}",
        flush=True,
    )

    if "7KQ4-M2XD" not in t2_text and "7KQ4M2XD" not in t2_text:
        raise RuntimeError(
            f"{fallback_model} did not recall confirmation code 7KQ4-M2XD "
            f"from {primary_model} history."
        )
    if "fake_get_clinic_hours" not in t2_tools:
        raise RuntimeError(f"{fallback_model} did not invoke fake_get_clinic_hours tool.")
    print(
        f"SPIKE 1B PASSED (cross-model {primary_model} -> {fallback_model} "
        "history accepted, 0 errors)",
        flush=True,
    )


if __name__ == "__main__":
    asyncio.run(main())
