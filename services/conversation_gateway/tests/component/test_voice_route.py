"""Component tests for the V4.2 WebSocket voice route, runtime, session, and telemetry."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator, MutableMapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog.testing
from fastapi import FastAPI
from google.adk.live import (
    AgentSpokenOutput,
    AudioChunk,
    EgressEvent,
    GeminiSTT,
    GeminiTTS,
    IngressEvent,
    LiveEgress,
    LiveIngress,
    UserTurnFinished,
)
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions import InMemorySessionService
from google.adk.telemetry import tracing as adk_tracing
from google.genai import types
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import ConfigDict, Field, SecretStr

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from conversation_gateway.http.dependencies import build_in_memory_container
from conversation_gateway.observability.telemetry import AllowListSpanExporter
from conversation_gateway.persistence.session_lock import (
    InMemorySessionLockStore,
    SessionLease,
)
from conversation_gateway.persistence.session_store import InMemoryChatSessionStore
from conversation_gateway.persistence.voice_calls import InMemoryVoiceCallStore, VoiceLimits
from conversation_gateway.security.cookies import SESSION_COOKIE_NAME
from conversation_gateway.voice.protocol import decode_audio_frame
from conversation_gateway.voice.runtime import VoiceRouteTiming, VoiceRuntime, build_stt_vocabulary
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.client.screening import FlashLiteSafetyClassifier, ModelArmorRestClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_agent.resilience import CircuitBreakerLlm
from riverbend_agent.voice import (
    AgentCaption,
    AudioOut,
    CallEnded,
    CallEnding,
    CallerCaption,
    CascadeVoicePipelineFactory,
    ClearAudio,
    EndReason,
    Outcome,
    Proposal,
    ReplyEnd,
    StateChanged,
    VoiceCallContext,
    VoiceCallState,
    VoiceEvent,
    VoiceUnavailableError,
)
from riverbend_contracts import PendingActionSummary, SeedData
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import (
    build_in_memory_container as build_scheduling_container,
)
from scheduling_api.config import SchedulingApiSettings

FROZEN_NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
ORIGIN = "https://chat.riverbend.example"
HASH_KEY = "test-shared-hmac-key"
COOKIE_KEY = "test-session-cookie-key"
FIXTURE_PATH = Path(__file__).resolve().parents[4] / "tests" / "fixtures" / "voice_protocol.json"
SEED_PATH = Path(__file__).resolve().parents[4] / "config" / "seed" / "riverbend-seed-data.json"


def _make_scheduling_client(clock: FixedClock) -> tuple[SchedulingApiClient, Any]:
    api_settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("slot-secret"),
        appointment_token_hmac_key=SecretStr("appt-secret"),
        hash_hmac_key=SecretStr(HASH_KEY),
        trust_local_gateway_headers=True,
    )
    container = build_scheduling_container(settings=api_settings, clock=clock)
    scheduling_app = create_scheduling_app(api_settings, container=container)
    transport = httpx.ASGITransport(app=scheduling_app)
    http_client = httpx.AsyncClient(transport=transport, base_url="http://scheduling.local")
    api_client = SchedulingApiClient(
        base_url="http://scheduling.local",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
        timeout_seconds=3.0,
    )
    return api_client, container


def _make_voice_settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, object] = {
        "app_env": "local",
        "llm_mode": "live",
        "voice_enabled": True,
        "scheduling_api_url": "http://scheduling.local",
        "hash_hmac_key": HASH_KEY,
        "session_cookie_key": COOKIE_KEY,
        "client_ip_mode": "direct_cloud_run",
        "cors_allowed_origins": [ORIGIN],
        "cookie_secure": False,
        "chat_access_mode": "disabled",
        "session_lock_ttl_seconds": 45.0,
        "session_lock_retry_seconds": 0.01,
        "session_lock_wait_timeout_seconds": 0.06,
        "voice_max_call_seconds": 600,
        "voice_max_calls_per_instance": 4,
        "voice_max_calls_per_session_per_day": 3,
        "voice_max_minutes_per_session_per_day": 20,
        "voice_max_minutes_per_day": 300,
    }
    defaults.update(overrides)
    return GatewaySettings(**defaults)  # type: ignore[arg-type]


class _AsgiWsClient:
    """In-process async ASGI WebSocket client sharing the test's asyncio event loop."""

    def __init__(
        self,
        app: FastAPI,
        *,
        path: str = "/v1/chat/sessions/current/voice",
        scheme: str = "wss",
        host: str = "chat.riverbend.example",
        headers: dict[str, str] | None = None,
        client_host: str = "198.51.100.10",
        send_delay_seconds: float = 0.0,
    ) -> None:
        self._app = app
        self._in_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._out_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._send_delay = send_delay_seconds
        self.accepted: bool = False
        self.closed_before_accept: bool = False
        self.close_code: int | None = None
        self.frames: list[dict[str, Any]] = []
        self._closed_event = asyncio.Event()

        hdrs: list[tuple[bytes, bytes]] = [(b"host", host.encode("latin-1"))]
        for k, v in (headers or {}).items():
            hdrs.append((k.lower().encode("latin-1"), v.encode("latin-1")))
        self._scope: dict[str, Any] = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": hdrs,
            "server": (host.split(":")[0], 443 if scheme == "wss" else 80),
            "client": (client_host, 50000),
            "subprotocols": [],
        }
        self._task: asyncio.Task[None] | None = None

    async def connect(self) -> None:
        self._in_queue.put_nowait({"type": "websocket.connect"})
        self._task = asyncio.create_task(self._run_app())
        first = await asyncio.wait_for(self._out_queue.get(), timeout=5.0)
        if first["type"] == "websocket.accept":
            self.accepted = True
        elif first["type"] == "websocket.close":
            self.closed_before_accept = True
            self.close_code = int(first.get("code", 1000))
            self._closed_event.set()
            await asyncio.wait_for(self._task, timeout=5.0)
        else:
            raise AssertionError(f"Unexpected initial ASGI WS message: {first}")

    async def _run_app(self) -> None:
        async def receive() -> dict[str, Any]:
            return await self._in_queue.get()

        async def send(message: MutableMapping[str, Any]) -> None:
            if self._send_delay > 0 and message["type"] == "websocket.send":
                await asyncio.sleep(self._send_delay)
            await self._out_queue.put(dict(message))
            if message["type"] == "websocket.close":
                self.close_code = int(message.get("code", 1000))
                self._closed_event.set()

        await self._app(self._scope, receive, send)
        self._closed_event.set()

    async def send_json(self, payload: dict[str, Any]) -> None:
        await self.send_text(json.dumps(payload))

    async def send_text(self, text: str) -> None:
        await self._in_queue.put({"type": "websocket.receive", "text": text})

    async def send_bytes(self, data: bytes) -> None:
        await self._in_queue.put({"type": "websocket.receive", "bytes": data})

    async def disconnect(self, code: int = 1000) -> None:
        await self._in_queue.put({"type": "websocket.disconnect", "code": code})

    async def recv_raw(self, *, timeout: float = 5.0) -> dict[str, Any]:
        msg = await asyncio.wait_for(self._out_queue.get(), timeout=timeout)
        self.frames.append(msg)
        return msg

    async def recv_json(self, *, timeout: float = 5.0) -> dict[str, Any]:
        msg = await self.recv_raw(timeout=timeout)
        assert msg["type"] == "websocket.send", f"Expected send, got {msg}"
        assert msg.get("text") is not None, f"Expected text frame, got {msg}"
        return json.loads(msg["text"])  # type: ignore[no-any-return]

    async def recv_bytes(self, *, timeout: float = 5.0) -> bytes:
        msg = await self.recv_raw(timeout=timeout)
        assert msg["type"] == "websocket.send", f"Expected send, got {msg}"
        assert msg.get("bytes") is not None, f"Expected bytes frame, got {msg}"
        return bytes(msg["bytes"])

    async def drain_until_close(self, *, timeout: float = 5.0) -> tuple[list[dict[str, Any]], int]:
        received: list[dict[str, Any]] = []
        while True:
            msg = await self.recv_raw(timeout=timeout)
            if msg["type"] == "websocket.close":
                code = int(msg.get("code", 1000))
                await self.wait_done(timeout=timeout)
                return received, code
            received.append(msg)

    async def wait_done(self, *, timeout: float = 5.0) -> None:
        if self._task is not None:
            await asyncio.wait_for(self._task, timeout=timeout)


@dataclass
class _FakeVoicePipeline:
    """Controllable fake VoicePipeline for gateway route & session tests."""

    call: VoiceCallContext
    auto_end_on_request: bool = True
    end_delay_seconds: float = 0.0
    late_outcome_on_end: dict[str, Any] | None = None
    on_end_complete: Callable[[], None] | None = None
    _queue: asyncio.Queue[VoiceEvent | None] = field(default_factory=asyncio.Queue)
    received_audio: list[bytes] = field(default_factory=list)
    playback_done_ids: list[int] = field(default_factory=list)
    end_reasons: list[EndReason] = field(default_factory=list)
    _ended: bool = False
    _end_task: asyncio.Task[None] | None = None

    def push(self, event: VoiceEvent) -> None:
        self._queue.put_nowait(event)

    def finish_stream(self, reason: EndReason) -> None:
        if not self._ended:
            self._ended = True
            self._queue.put_nowait(CallEnded(reason=reason))
            self._queue.put_nowait(None)

    async def events(self) -> AsyncIterator[VoiceEvent]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    def send_audio(self, pcm: bytes) -> None:
        self.received_audio.append(pcm)

    def playback_done(self, reply_id: int) -> None:
        self.playback_done_ids.append(reply_id)

    def request_end(self, reason: EndReason) -> None:
        self.end_reasons.append(reason)
        if self._ended or not self.auto_end_on_request:
            return
        if self._end_task is None:
            self._end_task = asyncio.create_task(self._complete_end(reason))

    async def _complete_end(self, reason: EndReason) -> None:
        self._queue.put_nowait(CallEnding(reason=reason))
        if self.end_delay_seconds > 0:
            await asyncio.sleep(self.end_delay_seconds)
        if self.late_outcome_on_end is not None:
            self._queue.put_nowait(Outcome(payload=self.late_outcome_on_end))
        if self.on_end_complete is not None:
            self.on_end_complete()
        self.finish_stream(reason)


class _FakePipelineFactory:
    """Fake VoicePipelineFactory supporting custom errors, delays, and pipeline inspection."""

    def __init__(
        self,
        *,
        error: Exception | None = None,
        delay_seconds: float = 0.0,
        pipeline_factory: Callable[[VoiceCallContext], _FakeVoicePipeline] | None = None,
    ) -> None:
        self.error = error
        self.delay_seconds = delay_seconds
        self._pipeline_factory = pipeline_factory
        self.calls: list[VoiceCallContext] = []
        self.pipelines: list[_FakeVoicePipeline] = []

    async def start_call(self, call: VoiceCallContext) -> _FakeVoicePipeline:
        self.calls.append(call)
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        if self.error is not None:
            raise self.error
        pipeline = (
            self._pipeline_factory(call)
            if self._pipeline_factory is not None
            else _FakeVoicePipeline(call=call)
        )
        self.pipelines.append(pipeline)
        return pipeline


class _SilentSpyLlm(BaseLlm):
    """Minimal text LLM used so text chat works alongside voice tests."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    reply_text: str = "Text chat works."

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        _ = (llm_request, stream)
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text=self.reply_text)]),
            partial=False,
            turn_complete=True,
        )


async def _create_session_cookie(
    app: FastAPI,
    *,
    origin: str = ORIGIN,
    xff: str = "198.51.100.10",
) -> str:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=origin,
    ) as client:
        resp = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": origin, "X-Forwarded-For": xff},
        )
        assert resp.status_code == 201
        cookie_val = resp.cookies.get(SESSION_COOKIE_NAME)
        assert cookie_val is not None
        return f"{SESSION_COOKIE_NAME}={cookie_val}"


# --- AC #1: Voice disabled + runtime init failure isolation ---------------------------------


@pytest.mark.unit
async def test_voice_disabled_config_refuses_route_and_creates_no_voice_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC #1: VOICE_ENABLED=false reports disabled, refuses before accept, builds no clients."""
    import riverbend_agent.voice.agent as voice_agent_mod
    import riverbend_agent.voice.phrase_bank as phrase_bank_mod
    import riverbend_agent.voice.speech as speech_mod

    def _boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("Voice client should never be constructed when VOICE_ENABLED=false")

    monkeypatch.setattr(speech_mod, "build_voice_stt", _boom)
    monkeypatch.setattr(speech_mod, "build_voice_tts", _boom)
    monkeypatch.setattr(voice_agent_mod, "build_voice_text_model", _boom)
    monkeypatch.setattr(phrase_bank_mod, "PhraseBank", _boom)

    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    settings = _make_voice_settings(voice_enabled=False, llm_mode="stub")
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    assert container.voice_runtime is None
    app = create_app(settings, container=container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        cfg = await client.get("/v1/voice/config")
        assert cfg.status_code == 200
        assert cfg.json() == {"enabled": False}

    cookie = await _create_session_cookie(app)
    ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws.connect()
    assert ws.accepted is False
    assert ws.closed_before_accept is True
    await api_client.aclose()


@pytest.mark.unit
async def test_voice_runtime_init_failure_keeps_text_chat_healthy_and_returns_unavailable() -> None:
    """V4.2 §2: A VoiceRuntime build error is logged; text chat & /health/ready still work."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    # Local live mode with voice_enabled=True and NO google_cloud_project -> build fails.
    settings = _make_voice_settings(google_cloud_project=None)
    with structlog.testing.capture_logs() as logs:
        container = build_in_memory_container(
            settings=settings,
            clock=clock,
            api_client=api_client,
            model=_SilentSpyLlm(model="spy"),
            classifier=NoopSafetyClassifier(),
            model_armor=NoopModelArmorScreener(),
        )
    assert container.voice_runtime is None
    assert any(entry.get("event") == "voice_runtime_init_failed" for entry in logs)

    app = create_app(settings, container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        ready = await client.get("/health/ready")
        assert ready.status_code == 200
        cfg = await client.get("/v1/voice/config")
        assert cfg.status_code == 200
        assert cfg.json() == {"enabled": True}

    cookie = await _create_session_cookie(app)
    ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws.connect()
    assert ws.accepted is True
    err = await ws.recv_json()
    assert err["type"] == "error"
    assert err["code"] == "voice_unavailable"
    _, close_code = await ws.drain_until_close()
    assert close_code == 1011
    await api_client.aclose()


# --- AC #2: Every row of the acceptance table + zero leaked reservations --------------------


@pytest.mark.unit
async def test_acceptance_table_every_row_and_rollback_invariants() -> None:
    """AC #2: Tests every acceptance row (1-9), close codes, error payloads, and zero leaks."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    lock_store = InMemorySessionLockStore()
    voice_store = InMemoryVoiceCallStore(clock=clock)
    factory = _FakePipelineFactory()
    settings = _make_voice_settings(
        rate_limit_messages_per_minute=20,
        voice_max_calls_per_instance=2,
        voice_max_calls_per_session_per_day=1,
    )
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        lock_store=lock_store,
        voice_call_store=voice_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
        voice_timing=VoiceRouteTiming(start_call_timeout_seconds=0.1),
    )
    assert container.voice_runtime is not None
    app = create_app(settings, container=container)

    # Row 3: Missing / invalid cookie -> accept then 4401 session_expired
    ws_no_cookie = _AsgiWsClient(app, headers={"Origin": ORIGIN})
    await ws_no_cookie.connect()
    assert ws_no_cookie.accepted is True
    err = await ws_no_cookie.recv_json()
    assert err["type"] == "error"
    assert err["code"] == "session_expired"
    _, code = await ws_no_cookie.drain_until_close()
    assert code == 4401

    cookie1 = await _create_session_cookie(app, xff="198.51.100.11")
    cookie2 = await _create_session_cookie(app, xff="198.51.100.12")
    cookie3 = await _create_session_cookie(app, xff="198.51.100.13")

    # Row 8a: VoiceUnavailableError -> 1011 voice_unavailable, nothing stays reserved
    factory.error = VoiceUnavailableError("greeting failed")
    ws_unavail = _AsgiWsClient(
        app,
        headers={"Origin": ORIGIN, "Cookie": cookie1, "X-Forwarded-For": "198.51.100.11"},
    )
    await ws_unavail.connect()
    err = await ws_unavail.recv_json()
    assert err["type"] == "error"
    assert err["code"] == "voice_unavailable"
    _, code = await ws_unavail.drain_until_close()
    assert code == 1011
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0
    # Unconnected reservation was removed so session 1 still has its 1 daily call available.

    # Row 8b: start_call timeout (> 0.1 s in test) -> 1011 voice_unavailable, nothing stays reserved
    factory.error = None
    factory.delay_seconds = 0.5
    ws_timeout = _AsgiWsClient(
        app,
        headers={"Origin": ORIGIN, "Cookie": cookie1, "X-Forwarded-For": "198.51.100.11"},
    )
    await ws_timeout.connect()
    err = await ws_timeout.recv_json()
    assert err["type"] == "error"
    assert err["code"] == "voice_unavailable"
    _, code = await ws_timeout.drain_until_close()
    assert code == 1011
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0
    factory.delay_seconds = 0.0

    # Row 9: Happy path call 1 -> receives ready with max_seconds
    ws1 = _AsgiWsClient(
        app,
        headers={"Origin": ORIGIN, "Cookie": cookie1, "X-Forwarded-For": "198.51.100.11"},
    )
    await ws1.connect()
    ready1 = await ws1.recv_json()
    assert ready1 == {"type": "ready", "max_seconds": 600}
    assert container.voice_runtime.open_calls == 1

    # Row 6a: Second voice call on the SAME session -> 4409 turn_in_progress, slot undone
    ws1_dup = _AsgiWsClient(
        app,
        headers={"Origin": ORIGIN, "Cookie": cookie1, "X-Forwarded-For": "198.51.100.11"},
    )
    await ws1_dup.connect()
    err = await ws1_dup.recv_json()
    assert err["type"] == "error"
    assert err["code"] == "turn_in_progress"
    _, code = await ws1_dup.drain_until_close()
    assert code == 4409
    assert container.voice_runtime.open_calls == 1

    # Edge case: Typing in another tab during a voice call -> HTTP 409 turn_in_progress
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN, "Cookie": cookie1, "X-Forwarded-For": "198.51.100.11"},
            json={"text": "hello"},
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "turn_in_progress"

    # Open second concurrent call (hits voice_max_calls_per_instance=2)
    ws2 = _AsgiWsClient(
        app,
        headers={"Origin": ORIGIN, "Cookie": cookie2, "X-Forwarded-For": "198.51.100.12"},
    )
    await ws2.connect()
    assert (await ws2.recv_json()) == {"type": "ready", "max_seconds": 600}
    assert container.voice_runtime.open_calls == 2

    # Row 5: Third concurrent call exceeds max_calls_per_instance -> 4503 voice_busy
    ws3 = _AsgiWsClient(
        app,
        headers={"Origin": ORIGIN, "Cookie": cookie3, "X-Forwarded-For": "198.51.100.13"},
    )
    await ws3.connect()
    err = await ws3.recv_json()
    assert err["type"] == "error"
    assert err["code"] == "voice_busy"
    _, code = await ws3.drain_until_close()
    assert code == 4503
    assert container.voice_runtime.open_calls == 2

    # End calls 1 and 2 cleanly
    await ws1.send_json({"type": "end"})
    _, code1 = await ws1.drain_until_close()
    assert code1 == 1000
    await ws2.send_json({"type": "end"})
    _, code2 = await ws2.drain_until_close()
    assert code2 == 1000
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0

    # Row 7: Session 1 already used 1/1 calls today -> 4429 voice_limit_reached, nothing leaked
    ws1_again = _AsgiWsClient(
        app,
        headers={"Origin": ORIGIN, "Cookie": cookie1, "X-Forwarded-For": "198.51.100.11"},
    )
    await ws1_again.connect()
    err = await ws1_again.recv_json()
    assert err["type"] == "error"
    assert err["code"] == "voice_limit_reached"
    _, code = await ws1_again.drain_until_close()
    assert code == 4429
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0

    # Row 4: Rate limit exceeded -> 4408 rate_limited
    rl_settings = _make_voice_settings(rate_limit_messages_per_minute=1)
    rl_container = build_in_memory_container(
        settings=rl_settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=_FakePipelineFactory(),
    )
    rl_app = create_app(rl_settings, container=rl_container)
    rl_cookie = await _create_session_cookie(rl_app, xff="198.51.100.55")
    ws_ok = _AsgiWsClient(
        rl_app,
        headers={"Origin": ORIGIN, "Cookie": rl_cookie, "X-Forwarded-For": "198.51.100.55"},
    )
    await ws_ok.connect()
    assert (await ws_ok.recv_json())["type"] == "ready"
    await ws_ok.send_json({"type": "end"})
    await ws_ok.drain_until_close()

    ws_rl = _AsgiWsClient(
        rl_app,
        headers={"Origin": ORIGIN, "Cookie": rl_cookie, "X-Forwarded-For": "198.51.100.55"},
    )
    await ws_rl.connect()
    err = await ws_rl.recv_json()
    assert err["type"] == "error"
    assert err["code"] == "rate_limited"
    _, code = await ws_rl.drain_until_close()
    assert code == 4408
    await api_client.aclose()


# --- AC #3: Origin checks (ws, wss, X-Forwarded-Proto, foreign, missing, null) --------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("scheme", "host", "origin", "xfp", "expected_accepted"),
    [
        ("ws", "clinic.local:8000", "http://clinic.local:8000", None, True),
        ("wss", "clinic.example", "https://clinic.example", None, True),
        ("ws", "clinic.example", "https://clinic.example", "https", True),
        ("ws", "clinic.example", "https://clinic.example", "wss", True),
        ("wss", "clinic.local", "http://clinic.local", "ws", True),
        ("wss", "clinic.example", "https://evil.example", None, False),
        ("wss", "clinic.example", None, None, False),
        ("wss", "clinic.example", "null", None, False),
    ],
)
async def test_origin_checks_for_ws_wss_and_forwarded_proto(
    scheme: str,
    host: str,
    origin: str | None,
    xfp: str | None,
    expected_accepted: bool,
) -> None:
    """AC #3: Same origin over ws/wss with/without X-Forwarded-Proto; foreign/missing/null fail."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    settings = _make_voice_settings(cors_allowed_origins=[])
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=_FakePipelineFactory(),
    )
    app = create_app(settings, container=container)

    headers: dict[str, str] = {}
    if origin is not None:
        headers["Origin"] = origin
    if xfp is not None:
        headers["X-Forwarded-Proto"] = xfp

    ws = _AsgiWsClient(app, scheme=scheme, host=host, headers=headers)
    await ws.connect()
    assert ws.accepted is expected_accepted
    if expected_accepted:
        # No cookie was sent, so after accept it rejects with 4401 session_expired.
        err = await ws.recv_json()
        assert err["code"] == "session_expired"
        _, code = await ws.drain_until_close()
        assert code == 4401
    else:
        assert ws.closed_before_accept is True
    await api_client.aclose()


# --- AC #4: Every §5.4 message type over the live WebSocket route ---------------------------


@pytest.mark.unit
async def test_websocket_forwards_every_protocol_message_type_matching_fixture() -> None:
    """AC #4: Every §5.4 message both ways over WS matches tests/fixtures/voice_protocol.json."""
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    factory = _FakePipelineFactory()
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws.connect()
    assert (await ws.recv_json()) == fixture["gateway_to_client"]["ready"]

    pipeline = factory.pipelines[0]
    summary = PendingActionSummary.model_validate(
        fixture["gateway_to_client"]["proposal"]["summary"]
    )
    pcm = bytes.fromhex(fixture["binary_audio_down_example"]["pcm_hex"])
    reply_id = int(fixture["binary_audio_down_example"]["reply_id"])

    pipeline.push(StateChanged(VoiceCallState.LISTENING))
    pipeline.push(
        CallerCaption(
            text=fixture["gateway_to_client"]["caller_caption"]["text"],
            final=True,
        )
    )
    pipeline.push(
        AgentCaption(
            reply_id=2,
            text=fixture["gateway_to_client"]["agent_caption"]["text"],
            final=True,
        )
    )
    pipeline.push(AudioOut(reply_id=reply_id, pcm=pcm))
    pipeline.push(ReplyEnd(reply_id=2))
    pipeline.push(ClearAudio())
    pipeline.push(Proposal(summary=summary))
    pipeline.push(Outcome(payload=fixture["gateway_to_client"]["outcome"]["outcome"]))

    assert (await ws.recv_json()) == fixture["gateway_to_client"]["state"]
    assert (await ws.recv_json()) == fixture["gateway_to_client"]["caller_caption"]
    assert (await ws.recv_json()) == fixture["gateway_to_client"]["agent_caption"]
    raw_bin = await ws.recv_bytes()
    assert raw_bin == bytes.fromhex(fixture["binary_audio_down_example"]["frame_hex"])
    assert decode_audio_frame(raw_bin) == (reply_id, pcm)
    assert (await ws.recv_json()) == fixture["gateway_to_client"]["reply_end"]
    assert (await ws.recv_json()) == fixture["gateway_to_client"]["clear"]
    assert (await ws.recv_json()) == fixture["gateway_to_client"]["proposal"]
    assert (await ws.recv_json()) == fixture["gateway_to_client"]["outcome"]

    # Client -> gateway: audio, playback_done, latency (valid + out-of-range), end
    await ws.send_bytes(b"\x01\x02\x03\x04")
    await ws.send_json(fixture["client_to_gateway"]["playback_done"])
    with structlog.testing.capture_logs() as logs:
        await ws.send_json(fixture["client_to_gateway"]["latency"])
        await ws.send_json({"type": "latency", "reply_id": 3, "ms": -5})
        await ws.send_json({"type": "latency", "reply_id": 3, "ms": 60_001})
        await ws.send_json(fixture["client_to_gateway"]["end"])
        msgs, close_code = await ws.drain_until_close()

    assert close_code == 1000
    assert any(
        m.get("text") and json.loads(m["text"]) == fixture["gateway_to_client"]["ending"]
        for m in msgs
    )
    assert pipeline.received_audio == [b"\x01\x02\x03\x04"]
    assert pipeline.playback_done_ids == [3]
    assert pipeline.end_reasons == [EndReason.CALLER_ENDED]

    # Latency logged ONLY for values in [0, 60_000] under voice_client_latency (no `source` field)
    lat_logs = [e for e in logs if e.get("event") == "voice_client_latency"]
    assert len(lat_logs) == 1
    assert lat_logs[0]["ms"] == 2450
    assert lat_logs[0]["reply_id"] == 3
    assert "source" not in lat_logs[0]
    await api_client.aclose()


# --- AC #5: Bad frames, bad JSON, audio flood, slow client ----------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("bytes", b"\x00" * 6402),
        ("bytes", b"\x00\x01\x02"),
        ("text", "not-json"),
        ("text", json.dumps({"type": "mystery"})),
        ("text", json.dumps({"type": "end", "x": "a" * 1100})),
    ],
)
async def test_bad_frames_and_bad_json_close_with_4400(
    kind: str,
    payload: bytes | str,
) -> None:
    """AC #5: Oversized/odd binary frames and invalid/oversized JSON refuse with 4400."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    factory = _FakePipelineFactory()
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws.connect()
    assert (await ws.recv_json())["type"] == "ready"

    if kind == "bytes":
        assert isinstance(payload, bytes)
        await ws.send_bytes(payload)
    else:
        assert isinstance(payload, str)
        await ws.send_text(payload)

    frames, close_code = await ws.drain_until_close()
    assert close_code == 4400
    error_frames = [
        json.loads(f["text"])
        for f in frames
        if f.get("text") and json.loads(f["text"]).get("type") == "error"
    ]
    assert error_frames
    assert error_frames[-1]["code"] == "invalid_message"
    assert container.voice_runtime is not None
    assert container.voice_runtime.open_calls == 0
    await api_client.aclose()


@pytest.mark.unit
async def test_audio_flood_closes_with_4400_and_slow_client_ends_with_slow_client() -> None:
    """AC #5: Audio flood >1.5x beyond 5 s burst closes 4400; >5 s send ends slow_client."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    now = [1000.0]
    factory = _FakePipelineFactory()
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
        voice_timing=VoiceRouteTiming(
            send_timeout_seconds=0.05,
            monotonic_fn=lambda: now[0],
        ),
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    # Part 1: Audio flood (26 * 6,400 = 166,400 bytes > 160,000 byte 5 s burst at t=0)
    ws_flood = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws_flood.connect()
    assert (await ws_flood.recv_json())["type"] == "ready"
    for _ in range(26):
        await ws_flood.send_bytes(b"\x00" * 6400)
    frames, close_code = await ws_flood.drain_until_close()
    assert close_code == 4400
    assert any(
        f.get("text") and json.loads(f["text"]).get("code") == "invalid_message" for f in frames
    )

    # Part 2: Slow client (send takes 0.25 s > 0.05 s test send_timeout_seconds)
    cookie2 = await _create_session_cookie(app, xff="198.51.100.22")
    ws_slow = _AsgiWsClient(
        app,
        headers={"Origin": ORIGIN, "Cookie": cookie2, "X-Forwarded-For": "198.51.100.22"},
        send_delay_seconds=0.0,
    )
    await ws_slow.connect()
    assert (await ws_slow.recv_json())["type"] == "ready"
    # Slow down subsequent sends on the client side
    ws_slow._send_delay = 0.25
    pipeline = factory.pipelines[-1]
    pipeline.push(AudioOut(reply_id=1, pcm=b"\x00" * 960))
    await ws_slow.wait_done(timeout=5.0)
    assert EndReason.SLOW_CLIENT in pipeline.end_reasons
    assert container.voice_runtime is not None
    assert container.voice_runtime.open_calls == 0
    await api_client.aclose()


# --- AC #6: Heartbeat (renewal, lost lease, ended session, one failed DB call) --------------


@pytest.mark.unit
async def test_heartbeat_renewal_db_retry_lost_lease_and_ended_session() -> None:
    """AC #6: Heartbeat renews lease/usage/session, retries one DB fault, detects loss & end."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)

    class _FlakyLockStore(InMemorySessionLockStore):
        def __init__(self) -> None:
            super().__init__()
            self.renew_calls = 0
            self.fail_next_renew = False
            self.force_lost = False

        async def renew(
            self,
            lease: SessionLease,
            *,
            ttl_seconds: float = 45.0,
        ) -> SessionLease | None:
            self.renew_calls += 1
            if self.fail_next_renew:
                self.fail_next_renew = False
                raise RuntimeError("transient db blip")
            if self.force_lost:
                return None
            return await super().renew(lease, ttl_seconds=ttl_seconds)

    class _SpyVoiceStore(InMemoryVoiceCallStore):
        def __init__(self) -> None:
            super().__init__(clock=clock)
            self.heartbeat_calls = 0

        async def heartbeat(self, call_id: str) -> None:
            self.heartbeat_calls += 1
            await super().heartbeat(call_id)

    lock_store = _FlakyLockStore()
    voice_store = _SpyVoiceStore()
    session_store = InMemoryChatSessionStore()
    factory = _FakePipelineFactory()
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        session_store=session_store,
        lock_store=lock_store,
        voice_call_store=voice_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
        voice_timing=VoiceRouteTiming(heartbeat_interval_seconds=0.03),
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    # 1. Renewal + one failed DB call survives + session touched
    lock_store.fail_next_renew = True
    ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws.connect()
    assert (await ws.recv_json())["type"] == "ready"
    clock.set(FROZEN_NOW + timedelta(minutes=5))
    await asyncio.sleep(0.12)
    assert lock_store.renew_calls >= 2
    assert voice_store.heartbeat_calls >= 1
    # Session last_active_at was touched so 15-min idle timeout won't fire mid-call
    session_id = container.cookie_signer.verify(cookie.split("=", 1)[1])
    assert session_id is not None
    rec = await session_store.get(session_id)
    assert rec is not None
    assert rec.last_active_at == FROZEN_NOW + timedelta(minutes=5)

    # 2. Lost lease -> ends with lease_lost and closes 1011
    lock_store.force_lost = True
    frames, close_code = await ws.drain_until_close(timeout=5.0)
    assert close_code == 1011
    assert EndReason.LEASE_LOST in factory.pipelines[-1].end_reasons
    assert any(
        f.get("text") and json.loads(f["text"]).get("reason") == "lease_lost" for f in frames
    )
    lock_store.force_lost = False

    # 3. Session ended in another tab -> ends with session_ended and closes 4401
    ws2 = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws2.connect()
    assert (await ws2.recv_json())["type"] == "ready"
    await session_store.end(session_id, now=clock.now())
    frames2, close_code2 = await ws2.drain_until_close(timeout=5.0)
    assert close_code2 == 4401
    assert EndReason.SESSION_ENDED in factory.pipelines[-1].end_reasons
    assert any(
        f.get("text") and json.loads(f["text"]).get("reason") == "session_ended" for f in frames2
    )
    assert container.voice_runtime is not None
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0
    await api_client.aclose()


# --- AC #7: Disconnect during a write completes write, then releases everything -------------


@pytest.mark.unit
async def test_disconnect_during_write_completes_write_then_releases_all() -> None:
    """AC #7: Disconnect mid-write waits for CallEnded (write finishes), then releases all."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    lock_store = InMemorySessionLockStore()
    voice_store = InMemoryVoiceCallStore(clock=clock)
    write_completed = {"done": False}
    outcome = {
        "status": "succeeded",
        "action_type": "book",
        "confirmation_code": "7KQ4M2XD",
        "appointment_id": "01930000-0000-7000-8000-000000000099",
        "message": "Booked: New Patient Visit.",
    }

    def _build_slow_write_pipeline(call: VoiceCallContext) -> _FakeVoicePipeline:
        return _FakeVoicePipeline(
            call=call,
            end_delay_seconds=0.1,
            late_outcome_on_end=outcome,
            on_end_complete=lambda: write_completed.__setitem__("done", True),
        )

    factory = _FakePipelineFactory(pipeline_factory=_build_slow_write_pipeline)
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        lock_store=lock_store,
        voice_call_store=voice_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    # Part 1: Abrupt disconnect during a write -> write completes before release
    with structlog.testing.capture_logs() as logs:
        ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
        await ws.connect()
        assert (await ws.recv_json())["type"] == "ready"
        await ws.disconnect(code=1001)
        await ws.wait_done(timeout=5.0)

    assert write_completed["done"] is True
    assert factory.pipelines[0].end_reasons == [EndReason.DISCONNECTED]
    assert container.voice_runtime is not None
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0
    ended_logs = [e for e in logs if e.get("event") == "voice_call_result"]
    assert ended_logs
    assert ended_logs[-1]["result"] == "disconnected"

    # Part 2: Caller sends `end` during a write -> late `outcome` delivered before close 1000
    write_completed["done"] = False
    ws2 = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws2.connect()
    assert (await ws2.recv_json())["type"] == "ready"
    await ws2.send_json({"type": "end"})
    frames, close_code = await ws2.drain_until_close(timeout=5.0)
    assert close_code == 1000
    assert write_completed["done"] is True
    json_frames = [json.loads(f["text"]) for f in frames if f.get("text")]
    assert any(m.get("type") == "outcome" and m.get("outcome") == outcome for m in json_frames)
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0
    await api_client.aclose()


# --- AC #8 & AC #9: Real pipeline booking over WS + default VoiceRuntime + OTel & PII -------


class _BookingScriptedLlm(BaseLlm):
    """Scripted LLM executing find_available_slots -> propose_booking -> commit_pending_action."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    step: int = 0
    recorded_slots: list[str] = Field(default_factory=list)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        _ = stream
        tool_resps: list[tuple[str, dict[str, Any]]] = []
        for content in llm_request.contents or []:
            for part in content.parts or []:
                if part.function_response is not None and isinstance(
                    part.function_response.response, dict
                ):
                    tool_resps.append(
                        (
                            part.function_response.name or "",
                            dict(part.function_response.response),
                        )
                    )

        idx = self.step
        self.step += 1
        if idx == 0:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc-1",
                                name="find_available_slots",
                                args={
                                    "type_id": "new-patient",
                                    "date_from": "2026-12-08",
                                    "date_to": "2026-12-08",
                                },
                            )
                        )
                    ],
                ),
                partial=False,
            )
            return
        if idx == 1:
            slots_resp = tool_resps[-1][1]
            first_slot = slots_resp["slots"][0]["slot_ref"]
            self.recorded_slots.append(first_slot)
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc-2",
                                name="propose_booking",
                                args={
                                    "slot_ref": first_slot,
                                    "patient_name": "Jordan Ellis",
                                    "patient_dob": "1987-03-04",
                                },
                            )
                        )
                    ],
                ),
                partial=False,
            )
            return
        # Turn 2: caller says "yes" -> commit_pending_action
        propose_resp = next(r for name, r in reversed(tool_resps) if name == "propose_booking")
        pa_id = propose_resp["pending_action_id"]
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc-3",
                            name="commit_pending_action",
                            args={"pending_action_id": pa_id},
                        )
                    )
                ],
            ),
            partial=False,
        )


class _TestIngress(LiveIngress):
    """Minimal fake STT ingress for the real-pipeline WebSocket booking test."""

    def __init__(self) -> None:
        self._events: asyncio.Queue[object] = asyncio.Queue()

    def say(self, text: str) -> None:
        self._events.put_nowait(UserTurnFinished(text=text))

    async def __call__(self, audio: AsyncIterator[types.Blob]) -> AsyncGenerator[IngressEvent]:
        async def _drain() -> None:
            async for _ in audio:
                pass

        drainer = asyncio.create_task(_drain())
        try:
            while True:
                item = await self._events.get()
                if item is None:
                    return
                assert isinstance(item, UserTurnFinished)
                yield item
        finally:
            drainer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await drainer


class _TestEgress(LiveEgress):
    """Minimal fast fake TTS egress for PhraseBank and real-pipeline WS test."""

    async def __call__(
        self,
        text: AsyncIterator[str],
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent]:
        async for piece in text:
            if cancel.is_set():
                return
            if not piece:
                continue
            yield AudioChunk(blob=types.Blob(data=b"\x00" * 960, mime_type="audio/pcm;rate=24000"))
            yield AgentSpokenOutput(text=piece)


@pytest.fixture
def global_allowlisted_tracer() -> Iterator[tuple[TracerProvider, InMemorySpanExporter]]:
    """Install a test TracerProvider behind AllowListSpanExporter globally and restore after."""
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(AllowListSpanExporter(exporter)))

    prev_provider = trace._TRACER_PROVIDER
    prev_done = trace._TRACER_PROVIDER_SET_ONCE._done
    adk_tracer = adk_tracing.tracer
    prev_adk_real = getattr(adk_tracer, "_real_tracer", None)
    try:
        trace._TRACER_PROVIDER_SET_ONCE._done = False
        trace._TRACER_PROVIDER = None
        trace.set_tracer_provider(tracer_provider)
        if hasattr(adk_tracer, "_real_tracer"):
            adk_tracer._real_tracer = None
        yield tracer_provider, exporter
    finally:
        trace._TRACER_PROVIDER = prev_provider
        trace._TRACER_PROVIDER_SET_ONCE._done = prev_done
        if hasattr(adk_tracer, "_real_tracer"):
            adk_tracer._real_tracer = prev_adk_real
        tracer_provider.shutdown()


@pytest.mark.unit
async def test_real_pipeline_booking_over_websocket_with_no_project_and_otel_pii_checks(
    global_allowlisted_tracer: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    """AC #8 (part 1) & AC #9: Real pipeline booking over WS, 1 WS span, all spans zero PII."""
    tracer_provider, exporter = global_allowlisted_tracer
    clock = FixedClock(FROZEN_NOW)
    api_client, sched_container = _make_scheduling_client(clock)
    ingress = _TestIngress()
    egress = _TestEgress()
    llm = _BookingScriptedLlm(model="scripted-voice")

    # No google_cloud_project set in local mode; screeners default to no-ops in local mode.
    # No TTS pacing: this test is about the call and its spans, not phrase-bank load time.
    settings = _make_voice_settings(
        google_cloud_project=None, voice_phrase_bank_min_interval_seconds=0.0
    )
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy-text"),
        voice_stt=ingress,
        voice_tts=egress,
        voice_model=llm,
    )
    app = create_app(settings, container=container, tracer_provider=tracer_provider)

    with structlog.testing.capture_logs() as logs:
        async with app.router.lifespan_context(app):
            # Verify HTTP and SSE requests still emit server spans with receive/send excluded.
            cookie = await _create_session_cookie(app)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=ORIGIN,
            ) as client:
                cfg = await client.get("/v1/voice/config")
                assert cfg.status_code == 200
                assert cfg.json() == {"enabled": True}
                sse_resp = await client.post(
                    "/v1/chat/sessions/current/messages",
                    headers={"Origin": ORIGIN, "Cookie": cookie},
                    json={"text": "hello"},
                )
                assert sse_resp.status_code == 200

            http_spans = list(exporter.get_finished_spans())
            assert any(
                (s.attributes or {}).get("http.route") == "/v1/voice/config" for s in http_spans
            )
            assert any(
                (s.attributes or {}).get("http.route") == "/v1/chat/sessions/current/messages"
                for s in http_spans
            )
            exporter.clear()

            # Start voice call over WebSocket (greeting plays from preloaded PhraseBank).
            ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
            await ws.connect()
            ready = await ws.recv_json()
            assert ready == {"type": "ready", "max_seconds": 600}

            # Wait for greeting reply_end and acknowledge playback_done
            greeting_reply_id: int | None = None
            while greeting_reply_id is None:
                raw = await ws.recv_raw(timeout=5.0)
                if raw.get("text"):
                    parsed = json.loads(raw["text"])
                    if parsed.get("type") == "reply_end":
                        greeting_reply_id = int(parsed["reply_id"])
            await ws.send_json({"type": "playback_done", "reply_id": greeting_reply_id})

            # Send microphone audio + caller booking utterance with name & DOB
            await ws.send_bytes(b"\x00" * 2048)
            ingress.say(
                "Please book a new patient visit on December 8th. "
                "My name is Jordan Ellis and my date of birth is March 4, 1987."
            )

            # Receive proposal, readback reply_end, and final agent_caption (turn_complete)
            saw_proposal = False
            readback_reply_id: int | None = None
            saw_readback_final_caption = False
            while readback_reply_id is None or not saw_readback_final_caption:
                raw = await ws.recv_raw(timeout=5.0)
                if raw.get("text"):
                    parsed = json.loads(raw["text"])
                    if parsed.get("type") == "proposal":
                        saw_proposal = True
                    elif parsed.get("type") == "reply_end":
                        rid = int(parsed["reply_id"])
                        await ws.send_json({"type": "playback_done", "reply_id": rid})
                        if saw_proposal:
                            readback_reply_id = rid
                    elif (
                        parsed.get("type") == "agent_caption"
                        and parsed.get("final") is True
                        and readback_reply_id is not None
                        and parsed.get("reply_id") == readback_reply_id
                    ):
                        saw_readback_final_caption = True
            assert saw_proposal is True

            # Ensure playback_done for the readback was processed (state -> listening)
            if not any(
                f.get("text") and json.loads(f["text"]) == {"type": "state", "state": "listening"}
                for f in ws.frames[-5:]
            ):
                while True:
                    raw = await ws.recv_raw(timeout=5.0)
                    if raw.get("text") and json.loads(raw["text"]) == {
                        "type": "state",
                        "state": "listening",
                    }:
                        break
            ingress.say("yes")

            # Wait for committed outcome with confirmation code
            committed_outcome: dict[str, Any] | None = None
            while committed_outcome is None:
                raw = await ws.recv_raw(timeout=5.0)
                if raw.get("text"):
                    parsed = json.loads(raw["text"])
                    if parsed.get("type") == "outcome":
                        committed_outcome = parsed["outcome"]

            assert committed_outcome["status"] == "succeeded"
            assert committed_outcome["action_type"] == "book"
            confirmation_code = str(committed_outcome["confirmation_code"])
            assert len(confirmation_code) == 8

            # End the call cleanly
            await ws.send_json({"type": "end"})
            _, close_code = await ws.drain_until_close(timeout=5.0)
            assert close_code == 1000

    # Appointment actually persisted in scheduling-api
    found = await sched_container.repo.find_by_confirmation_code(confirmation_code)
    assert found is not None
    assert found.patient_name == "Jordan Ellis"

    # AC #9: Exactly ONE WebSocket server span, plus non-server spans (ADK/tools) captured
    all_call_spans = list(exporter.get_finished_spans())
    ws_spans = [
        s
        for s in all_call_spans
        if "/v1/chat/sessions/current/voice" in (s.name or "")
        or (s.attributes or {}).get("http.route") == "/v1/chat/sessions/current/voice"
    ]
    assert len(ws_spans) == 1
    non_ws_spans = [s for s in all_call_spans if s not in ws_spans]
    assert len(non_ws_spans) >= 1

    # AC #9: Zero caller words, patient name, DOB, or confirmation code in ANY exported span
    span_blob = json.dumps(
        [
            {
                "name": s.name,
                "attrs": dict(s.attributes or {}),
                "events": [e.name for e in (s.events or ())],
            }
            for s in all_call_spans
        ]
    )
    for secret in ("Jordan", "Ellis", "1987-03-04", "March 4", confirmation_code, "December 8th"):
        assert secret not in span_blob

    voice_logs = [
        entry
        for entry in logs
        if entry.get("event") not in ("chat_turn_outcome", "chat_turn_first_token")
        and entry.get("logger", "") != "conversation_gateway.chat.service"
    ]
    voice_log_blob = json.dumps(voice_logs, default=str)
    for secret in ("Jordan", "Ellis", "1987-03-04", "March 4", confirmation_code, "December 8th"):
        assert secret not in voice_log_blob

    # Exactly one gateway voice_call_result and exactly one pipeline voice_call_ended per call
    result_logs = [e for e in voice_logs if e.get("event") == "voice_call_result"]
    assert len(result_logs) == 1
    assert result_logs[0]["result"] == "ok"
    assert set(result_logs[0].keys()) >= {
        "call_id",
        "session_ref_hash",
        "result",
        "reason",
        "duration_ms",
    }
    pipeline_ended_logs = [e for e in voice_logs if e.get("event") == "voice_call_ended"]
    assert len(pipeline_ended_logs) == 1
    assert any(e.get("event") == "voice_turn_latency" for e in voice_logs)
    await api_client.aclose()


@pytest.mark.unit
async def test_default_voice_runtime_builds_vertex_adapters_breaker_and_screeners() -> None:
    """AC #8 (part 2): With nothing injected, builds Vertex adapters, breaker, and screeners."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    seed = SeedData.model_validate(json.loads(SEED_PATH.read_text(encoding="utf-8")))
    settings = GatewaySettings(
        app_env="production",
        llm_mode=LlmMode.LIVE,
        voice_enabled=True,
        adk_app_name="custom_riverbend_app",
        google_genai_use_enterprise=True,
        google_cloud_project="example-project",
        google_cloud_location="global",
        gcp_region="us-central1",
        model_armor_template_id="riverbend-armor",
        scheduling_api_url="https://scheduling-api.internal.example",
        id_token_audience="https://scheduling-api.internal.example",
        hash_hmac_key=SecretStr(HASH_KEY),
        session_cookie_key=SecretStr(COOKIE_KEY),
        client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
        chat_access_code=SecretStr("TEST-CODE-0000-0000"),
    )

    runtime = VoiceRuntime.build(
        settings=settings,
        api_client=api_client,
        clock=clock,
        session_service=InMemorySessionService(),
        seed_data=seed,
    )
    try:
        assert isinstance(runtime.stt, GeminiSTT)
        assert isinstance(runtime.tts, GeminiTTS)
        assert runtime.services is not None
        assert isinstance(runtime.services.text_model, CircuitBreakerLlm)
        assert isinstance(runtime.services.classifier, FlashLiteSafetyClassifier)
        assert isinstance(runtime.services.model_armor, ModelArmorRestClient)
        assert isinstance(runtime.factory, CascadeVoicePipelineFactory)
        # Reuses factory's exact PhraseBank (never builds a second one)
        assert runtime.phrase_bank is not None
        assert runtime.phrase_bank is runtime.factory.phrase_bank
        # Passes configured adk_app_name for retention purge (F29)
        assert runtime.factory.app_name == "custom_riverbend_app"

        # Seed vocabulary passed to GeminiSTT (< 100 terms, 4 appointment types + 7 plans)
        expected_vocab = build_stt_vocabulary(seed)
        assert len(expected_vocab) == 11
        transcription = runtime.stt._config.input_audio_transcription
        assert transcription is not None
        assert transcription.language_codes == ["en-US"]
        assert transcription.custom_vocabulary == expected_vocab
    finally:
        await runtime.aclose()
        await api_client.aclose()


@pytest.mark.unit
async def test_voice_call_does_not_emit_text_slo_log_events() -> None:
    """V4.2 §6: Voice calls never emit chat_turn_outcome or chat_turn_first_token."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    factory = _FakePipelineFactory()
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    with structlog.testing.capture_logs() as logs:
        ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
        await ws.connect()
        assert (await ws.recv_json())["type"] == "ready"
        await ws.send_json({"type": "end"})
        _, code = await ws.drain_until_close()
        assert code == 1000

    event_names = {entry.get("event") for entry in logs}
    assert "voice_call_result" in event_names
    assert "chat_turn_outcome" not in event_names
    assert "chat_turn_first_token" not in event_names
    await api_client.aclose()


@pytest.mark.unit
async def test_heartbeat_repeated_db_error_before_lease_expiry_ends_with_lease_lost() -> None:
    """V4.2 §4: Repeated DB errors end with lease_lost once lease would expire before next beat."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    now = [100.0]

    class _AlwaysFailingRenewLockStore(InMemorySessionLockStore):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def renew(
            self,
            lease: SessionLease,
            *,
            ttl_seconds: float = 45.0,
        ) -> SessionLease | None:
            _ = (lease, ttl_seconds)
            self.attempts += 1
            # Advance fake monotonic time so beat 1 is at +15 s (retries) and beat 2 at +30 s
            # (+15 s next beat = 45 s >= 45 s TTL -> lease_lost).
            now[0] += 15.0
            raise RuntimeError("db unavailable")

    lock_store = _AlwaysFailingRenewLockStore()
    factory = _FakePipelineFactory()
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        lock_store=lock_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
        voice_timing=VoiceRouteTiming(
            heartbeat_interval_seconds=0.02,
            monotonic_fn=lambda: now[0],
        ),
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws.connect()
    assert (await ws.recv_json())["type"] == "ready"
    _, close_code = await ws.drain_until_close(timeout=5.0)
    assert close_code == 1011
    assert lock_store.attempts >= 2
    assert EndReason.LEASE_LOST in factory.pipelines[0].end_reasons
    assert container.voice_runtime is not None
    assert container.voice_runtime.open_calls == 0
    await api_client.aclose()


@pytest.mark.unit
async def test_cleanup_runs_each_step_even_when_prior_step_fails() -> None:
    """V4.2 §5: finish, lease release, and open-call decrement run even if an earlier step fails."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    release_called = {"flag": False}

    class _FailingFinishStore(InMemoryVoiceCallStore):
        async def finish(self, call_id: str, *, connected: bool) -> None:
            _ = (call_id, connected)
            raise RuntimeError("finish db error")

    class _FailingReleaseLockStore(InMemorySessionLockStore):
        async def release(self, lease: SessionLease) -> None:
            release_called["flag"] = True
            await super().release(lease)
            raise RuntimeError("release db error")

    factory = _FakePipelineFactory()
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        lock_store=_FailingReleaseLockStore(),
        voice_call_store=_FailingFinishStore(clock=clock),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
    await ws.connect()
    assert (await ws.recv_json())["type"] == "ready"
    await ws.send_json({"type": "end"})
    _, close_code = await ws.drain_until_close(timeout=5.0)
    assert close_code == 1000
    assert release_called["flag"] is True
    assert container.voice_runtime is not None
    assert container.voice_runtime.open_calls == 0
    await api_client.aclose()


@pytest.mark.unit
async def test_uvicorn_1012_disconnect_during_write_completes_write_and_releases_all() -> None:
    """Real uvicorn shutdown order: 1012 disconnect mid-write finishes write and releases all."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    lock_store = InMemorySessionLockStore()
    finish_calls: list[tuple[str, bool]] = []

    class _SpyVoiceStore(InMemoryVoiceCallStore):
        async def finish(self, call_id: str, *, connected: bool) -> None:
            finish_calls.append((call_id, connected))
            await super().finish(call_id, connected=connected)

    voice_store = _SpyVoiceStore(clock=clock)
    write_completed = {"done": False}
    outcome = {
        "status": "succeeded",
        "action_type": "book",
        "confirmation_code": "8PR5N3YE",
        "appointment_id": "01930000-0000-7000-8000-000000000101",
        "message": "Booked during uvicorn shutdown.",
    }
    factory = _FakePipelineFactory(
        pipeline_factory=lambda call: _FakeVoicePipeline(
            call=call,
            end_delay_seconds=0.05,
            late_outcome_on_end=outcome,
            on_end_complete=lambda: write_completed.__setitem__("done", True),
        )
    )
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        lock_store=lock_store,
        voice_call_store=voice_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    with structlog.testing.capture_logs() as logs:
        ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
        await ws.connect()
        assert (await ws.recv_json())["type"] == "ready"
        # Simulate uvicorn closing open WebSockets with 1012 before lifespan shutdown.
        await ws.disconnect(code=1012)
        await ws.wait_done(timeout=5.0)
        await container.close()

    assert write_completed["done"] is True
    assert factory.pipelines[0].end_reasons == [EndReason.DISCONNECTED]
    assert container.voice_runtime is not None
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0
    call_id = factory.calls[0].call_id
    assert finish_calls == [(call_id, True)]
    assert voice_store._calls[call_id].used_seconds is not None

    result_logs = [e for e in logs if e.get("event") == "voice_call_result"]
    assert len(result_logs) == 1
    assert result_logs[0]["result"] == "disconnected"
    assert result_logs[0]["reason"] == "disconnected"
    await api_client.aclose()


@pytest.mark.unit
async def test_aclose_safety_net_drains_open_call_without_counting_as_error() -> None:
    """Safety net: aclose() drains any call still open at lifespan shutdown without error result."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    lock_store = InMemorySessionLockStore()
    outcome = {
        "status": "succeeded",
        "action_type": "book",
        "confirmation_code": "8PR5N3YE",
        "appointment_id": "01930000-0000-7000-8000-000000000101",
        "message": "Booked during shutdown safety net.",
    }
    factory = _FakePipelineFactory(
        pipeline_factory=lambda call: _FakeVoicePipeline(
            call=call,
            end_delay_seconds=0.05,
            late_outcome_on_end=outcome,
        )
    )
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        lock_store=lock_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    with structlog.testing.capture_logs() as logs:
        ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
        await ws.connect()
        assert (await ws.recv_json())["type"] == "ready"

        assert container.voice_runtime is not None
        shutdown_task = asyncio.create_task(container.close())
        frames, close_code = await ws.drain_until_close(timeout=5.0)
        await asyncio.wait_for(shutdown_task, timeout=5.0)

    assert close_code == 1012
    json_frames = [json.loads(f["text"]) for f in frames if f.get("text")]
    assert any(m.get("type") == "outcome" and m.get("outcome") == outcome for m in json_frames)
    assert factory.pipelines[0].end_reasons == [EndReason.DISCONNECTED]
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0

    result_logs = [e for e in logs if e.get("event") == "voice_call_result"]
    assert len(result_logs) == 1
    assert result_logs[0]["result"] != "error"
    assert result_logs[0]["result"] == "disconnected"
    assert result_logs[0]["reason"] == "disconnected"
    await api_client.aclose()


@pytest.mark.unit
async def test_drain_timeout_when_pipeline_never_emits_call_ended() -> None:
    """V4.2 §5: Bounded 15 s drain ends cleanly with 1011 and releases resources if hung."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    lock_store = InMemorySessionLockStore()
    factory = _FakePipelineFactory(
        pipeline_factory=lambda call: _FakeVoicePipeline(
            call=call,
            auto_end_on_request=False,  # hangs without emitting CallEnded
        )
    )
    settings = _make_voice_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        lock_store=lock_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=factory,
        voice_timing=VoiceRouteTiming(end_drain_timeout_seconds=0.05),
    )
    app = create_app(settings, container=container)
    cookie = await _create_session_cookie(app)

    with structlog.testing.capture_logs() as logs:
        ws = _AsgiWsClient(app, headers={"Origin": ORIGIN, "Cookie": cookie})
        await ws.connect()
        assert (await ws.recv_json())["type"] == "ready"
        await ws.send_json({"type": "end"})
        _, close_code = await ws.drain_until_close(timeout=5.0)

    assert close_code == 1011
    assert container.voice_runtime is not None
    assert container.voice_runtime.open_calls == 0
    assert lock_store.active_lock_count() == 0
    ended_logs = [e for e in logs if e.get("event") == "voice_call_result"]
    assert ended_logs
    assert ended_logs[-1]["result"] == "error"
    await api_client.aclose()


@pytest.mark.unit
async def test_db_errors_during_acceptance_steps_return_1011_and_undo_reservations() -> None:
    """V4.2 §3: Unexpected DB faults during lease or reserve close 1011 and undo prior steps."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)

    class _BoomLockStore(InMemorySessionLockStore):
        async def acquire(
            self,
            session_id: str,
            *,
            ttl_seconds: float = 45.0,
            retry_interval_seconds: float = 0.2,
            wait_timeout_seconds: float = 2.0,
        ) -> SessionLease:
            _ = (session_id, ttl_seconds, retry_interval_seconds, wait_timeout_seconds)
            raise RuntimeError("lock db down")

    class _BoomVoiceStore(InMemoryVoiceCallStore):
        async def reserve(self, *, call_id: str, session_id: str, limits: VoiceLimits) -> int:
            _ = (call_id, session_id, limits)
            raise RuntimeError("voice_calls db down")

    settings = _make_voice_settings()

    # Fault at step 6 (lock_store.acquire) undoes step 5 (open_calls)
    c_lock = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        lock_store=_BoomLockStore(),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=_FakePipelineFactory(),
    )
    app_lock = create_app(settings, container=c_lock)
    cookie_lock = await _create_session_cookie(app_lock)
    ws_lock = _AsgiWsClient(app_lock, headers={"Origin": ORIGIN, "Cookie": cookie_lock})
    await ws_lock.connect()
    assert (await ws_lock.recv_json())["code"] == "voice_unavailable"
    _, code_lock = await ws_lock.drain_until_close()
    assert code_lock == 1011
    assert c_lock.voice_runtime is not None
    assert c_lock.voice_runtime.open_calls == 0

    # Fault at step 7 (voice_call_store.reserve) undoes step 6 (lease) and step 5 (open_calls)
    ok_lock_store = InMemorySessionLockStore()
    c_res = build_in_memory_container(
        settings=settings,
        clock=clock,
        api_client=api_client,
        model=_SilentSpyLlm(model="spy"),
        lock_store=ok_lock_store,
        voice_call_store=_BoomVoiceStore(clock=clock),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        voice_pipeline_factory=_FakePipelineFactory(),
    )
    app_res = create_app(settings, container=c_res)
    cookie_res = await _create_session_cookie(app_res)
    ws_res = _AsgiWsClient(app_res, headers={"Origin": ORIGIN, "Cookie": cookie_res})
    await ws_res.connect()
    assert (await ws_res.recv_json())["code"] == "voice_unavailable"
    _, code_res = await ws_res.drain_until_close()
    assert code_res == 1011
    assert c_res.voice_runtime is not None
    assert c_res.voice_runtime.open_calls == 0
    assert ok_lock_store.active_lock_count() == 0
    await api_client.aclose()
