"""Component tests for boundary-safe SSE streaming redaction and step/turn flushing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from google.adk.events import Event
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import ConfigDict, SecretStr

from conversation_gateway.chat.service import TurnRequestContext
from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from conversation_gateway.stub_llm import StubChatLlm
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.config import SchedulingApiSettings

FROZEN_NOW = datetime(2026, 12, 1, 16, 0, 0, tzinfo=UTC)
ORIGIN = "https://chat.riverbend.example"
HASH_KEY = "test-shared-hmac-key"
COOKIE_KEY = "test-session-cookie-key"


def _parse_sse(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    event_name: str | None = None
    data_lines: list[str] = []
    for raw_line in body.splitlines():
        if raw_line == "":
            if event_name is not None:
                events.append((event_name, json.loads("\n".join(data_lines))))
            event_name = None
            data_lines = []
        elif raw_line.startswith("event:"):
            event_name = raw_line.removeprefix("event:").strip()
        elif raw_line.startswith("data:"):
            data_lines.append(raw_line.removeprefix("data:").strip())
    if event_name is not None and data_lines:
        events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def _make_scheduling_client(clock: FixedClock) -> SchedulingApiClient:
    api_settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("slot-secret"),
        appointment_token_hmac_key=SecretStr("appt-secret"),
        hash_hmac_key=SecretStr(HASH_KEY),
        trust_local_gateway_headers=True,
    )
    container = build_in_memory_container(settings=api_settings, clock=clock)
    scheduling_app = create_scheduling_app(api_settings, container=container)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=scheduling_app),
        base_url="http://scheduling.local",
    )
    return SchedulingApiClient(
        base_url="http://scheduling.local",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
    )


def _make_gateway_settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, object] = {
        "app_env": "local",
        "llm_mode": LlmMode.STUB,
        "scheduling_api_url": "http://scheduling.local",
        "hash_hmac_key": HASH_KEY,
        "session_cookie_key": COOKIE_KEY,
        "client_ip_mode": ClientIpMode.LOCAL_PEER,
        "cors_allowed_origins": [ORIGIN],
        "chat_access_mode": "disabled",
        "cookie_secure": False,
        "turn_timeout_seconds": 30.0,
        "session_lock_ttl_seconds": 45.0,
    }
    defaults.update(overrides)
    return GatewaySettings(**defaults)  # type: ignore[arg-type]


@pytest.mark.unit
async def test_stub_llm_chunked_streaming_matches_history_and_redacts_split_token() -> None:
    """POST /messages with chunked StubChatLlm preserves spaces/newlines and redacts split token."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    stub = StubChatLlm(
        clock=clock,
        stream_chunks=True,
        scripted_chunk_replies={
            "reschedule stream check": [
                "I",
                " would be glad to help you reschedule!\n\n",
                "- ",
                "**Current Date & Time:** Monday, November 30, 2026, at",
                " 8:00 AM MST\n\n",
                "Ref ",
                "slot:v1:abcDEF",
                "1234567890 ",
                "When would you like to reschedule this visit for?",
            ]
        },
    )
    app = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=stub,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    expected = (
        "I would be glad to help you reschedule!\n\n"
        "- **Current Date & Time:** Monday, November 30, 2026, at 8:00 AM MST\n\n"
        "Ref [REDACTED] When would you like to reschedule this visit for?"
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        sess = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert sess.status_code == 201

        msg_resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "reschedule stream check"},
        )
        assert msg_resp.status_code == 200
        events = _parse_sse(msg_resp.text)
        token_events = [data["text"] for name, data in events if name == "token"]
        assert len(token_events) > 1
        assert "".join(token_events) == expected

        hist_resp = await client.get("/v1/chat/sessions/current/history")
        assert hist_resp.status_code == 200
        assistant_msgs = [m for m in hist_resp.json()["messages"] if m["role"] == "assistant"]
        assert len(assistant_msgs) == 1
        assert assistant_msgs[0]["text"] == expected


class _SingleHeldWordLlm(BaseLlm):
    """Emits one partial word with no trailing whitespace, then final partial=False."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        _ = (llm_request, stream)
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text="Confirmed.")]),
            partial=True,
            turn_complete=False,
        )
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text="Confirmed.")]),
            partial=False,
            turn_complete=True,
        )


@pytest.mark.unit
async def test_single_held_partial_word_emits_once_on_step_end() -> None:
    """A single buffered partial word flushes once on partial=False without duplication."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    app = create_app(
        _make_gateway_settings(llm_mode=LlmMode.LIVE),
        api_client=api_client,
        clock=clock,
        model=_SingleHeldWordLlm(model="single-word"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Hi"},
        )
        assert resp.status_code == 200
        tokens = [data["text"] for name, data in _parse_sse(resp.text) if name == "token"]
        assert "".join(tokens) == "Confirmed."


class _MidStreamFailLlm(BaseLlm):
    """Yields a partial word with no trailing whitespace, then timeouts, cancels, or errors."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    mode: str

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        _ = (llm_request, stream)
        yield LlmResponse(
            content=types.Content(
                role="model", parts=[types.Part.from_text(text="Checking details")]
            ),
            partial=True,
            turn_complete=False,
        )
        if self.mode == "timeout":
            await asyncio.sleep(2.0)
        elif self.mode == "cancel":
            raise asyncio.CancelledError
        elif self.mode == "error":
            raise RuntimeError("mid-stream upstream failure")


@pytest.mark.unit
async def test_held_word_flushes_on_timeout_cancel_and_degraded_error() -> None:
    """Buffered trailing words flush on timeout, cancel, and degraded-error paths."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)

    # 1. Timeout path flushes held word "details"
    app_to = create_app(
        _make_gateway_settings(llm_mode=LlmMode.LIVE, turn_timeout_seconds=0.15),
        api_client=api_client,
        clock=clock,
        model=_MidStreamFailLlm(model="mid-to", mode="timeout"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_to),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Check"},
        )
        events = _parse_sse(resp.text)
        assert "".join(d["text"] for n, d in events if n == "token") == "Checking details"
        assert any(n == "error" and d.get("code") == "turn_timeout" for n, d in events)

    # 2. Degraded-error path flushes held word "details" before fallback
    app_err = create_app(
        _make_gateway_settings(llm_mode=LlmMode.LIVE),
        api_client=api_client,
        clock=clock,
        model=_MidStreamFailLlm(model="mid-err", mode="error"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_err),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Check"},
        )
        events = _parse_sse(resp.text)
        all_text = "".join(d["text"] for n, d in events if n == "token")
        assert all_text.startswith("Checking details")
        assert any(n == "done" and d.get("degraded") is True for n, d in events)

    # 3. CancelledError path flushes held word "details" before propagating cancel
    app_cancel = create_app(
        _make_gateway_settings(llm_mode=LlmMode.LIVE),
        api_client=api_client,
        clock=clock,
        model=_SingleHeldWordLlm(model="unused"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app_cancel.state.container

    async def _partial_then_cancel(*_args: object, **_kwargs: object) -> AsyncGenerator[Event]:
        yield Event(
            invocation_id="inv-cancel",
            author="riverbend_scheduling_assistant",
            partial=True,
            content=types.Content(
                role="model", parts=[types.Part.from_text(text="Checking details")]
            ),
        )
        raise asyncio.CancelledError

    gw.chat_service._runner.run_async = _partial_then_cancel
    await gw.chat_service.ensure_adk_session("cancel-flush-sess")
    lease = await gw.chat_service.acquire_turn_lease("cancel-flush-sess")
    collected: list[str] = []

    async def _drain_cancel() -> None:
        async for frame in gw.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id="cancel-flush-sess",
                session_ref_hash="a" * 64,
                client_ip_hash="b" * 64,
            ),
            user_text="Check",
            lease=lease,
        ):
            collected.append(frame)

    with pytest.raises(asyncio.CancelledError):
        await _drain_cancel()
    parsed = _parse_sse("".join(collected))
    assert "".join(d["text"] for n, d in parsed if n == "token") == "Checking details"


@pytest.mark.unit
async def test_streaming_redactor_flushes_on_tool_step_transitions_and_stream_eof() -> None:
    """Partial text buffered before function_call/function_response or EOF flushes cleanly."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    app = create_app(
        _make_gateway_settings(llm_mode=LlmMode.LIVE),
        api_client=api_client,
        clock=clock,
        model=_SingleHeldWordLlm(model="unused"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container

    async def _step_transition_stream(*_args: object, **_kwargs: object) -> AsyncGenerator[Event]:
        # Partial text followed directly by partial function_call -> flushes "One"
        yield Event(
            invocation_id="inv-1",
            author="riverbend_scheduling_assistant",
            partial=True,
            content=types.Content(role="model", parts=[types.Part.from_text(text="One")]),
        )
        yield Event(
            invocation_id="inv-1",
            author="riverbend_scheduling_assistant",
            partial=True,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc-1", name="list_appointment_types", args={}
                        )
                    )
                ],
            ),
        )
        # Partial text followed directly by partial function_response -> flushes " Two"
        yield Event(
            invocation_id="inv-1",
            author="riverbend_scheduling_assistant",
            partial=True,
            content=types.Content(role="model", parts=[types.Part.from_text(text=" Two")]),
        )
        yield Event(
            invocation_id="inv-1",
            author="riverbend_scheduling_assistant",
            partial=True,
            content=types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id="fc-1", name="list_appointment_types", response={"status": "ok"}
                        )
                    )
                ],
            ),
        )
        # Final partial chunk with no trailing partial=False -> flushes at loop EOF
        yield Event(
            invocation_id="inv-1",
            author="riverbend_scheduling_assistant",
            partial=True,
            content=types.Content(role="model", parts=[types.Part.from_text(text=" Three")]),
        )

    gw.chat_service._runner.run_async = _step_transition_stream
    await gw.chat_service.ensure_adk_session("eof-flush-sess")
    lease = await gw.chat_service.acquire_turn_lease("eof-flush-sess")
    frames = [
        frame
        async for frame in gw.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id="eof-flush-sess",
                session_ref_hash="a" * 64,
                client_ip_hash="b" * 64,
            ),
            user_text="Go",
            lease=lease,
        )
    ]
    parsed = _parse_sse("".join(frames))
    assert "".join(d["text"] for n, d in parsed if n == "token") == "One Two Three"


@pytest.mark.unit
async def test_stub_llm_auto_chunked_streaming_preserves_spaces() -> None:
    """StubChatLlm(stream_chunks=True) streams realistic partial chunks on regular tool replies."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    app = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=StubChatLlm(clock=clock, stream_chunks=True),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Do you take Kaiser?"},
        )
        assert resp.status_code == 200
        events = _parse_sse(resp.text)
        tokens = [d["text"] for n, d in events if n == "token"]
        assert len(tokens) > 1
        streamed = "".join(tokens)
        assert "not on our accepted insurance list" in streamed

        hist = await client.get("/v1/chat/sessions/current/history")
        assistant_msgs = [m for m in hist.json()["messages"] if m["role"] == "assistant"]
        assert assistant_msgs[-1]["text"] == streamed
