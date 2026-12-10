"""Reusable live voice harness running the real agent with the in-memory scheduling-api."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from google.adk.agents import LlmAgent, RunConfig
from google.adk.events import Event
from google.adk.live import LiveRequest, LiveRequestQueue
from google.adk.models.base_llm import BaseLlm
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import SecretStr

from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock as AgentFixedClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.screening import (
    ModelArmorScreener,
    NoopModelArmorScreener,
    NoopSafetyClassifier,
    SafetyClassifier,
)
from riverbend_agent.policy.voice_turns import VoiceTurnState
from riverbend_agent.state import build_temp_request_context_delta
from riverbend_agent.voice.agent import VoiceAgentServices, build_voice_agent
from riverbend_agent.voice.screening import VoiceTurnScreener
from scheduling_api.adapters.clock import FixedClock as ApiFixedClock
from scheduling_api.adapters.code_generator import CrockfordCodeGenerator
from scheduling_api.adapters.http.app import create_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.adapters.persistence.in_memory import (
    InMemoryAppointmentRepository,
    InMemoryVerificationLockoutStore,
)
from scheduling_api.config import SchedulingApiSettings

from .fakes import RecordingVoiceHooks, ScriptedIngress, TimedEgress

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")
FROZEN_START = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
TEST_HASH_KEY = "voice-harness-test-hash-hmac-key-32bytes!"
_DUMMY_AUDIO = types.Blob(data=b"\x01\x02" * 16, mime_type="audio/pcm;rate=16000")


@dataclass
class VoiceAgentHarness:
    """Runs the real Riverbend voice agent under ``Runner.run_live`` against in-memory API."""

    agent: LlmAgent
    runner: Runner
    session_service: InMemorySessionService
    app_name: str
    user_id: str
    session_id: str
    api_clock: ApiFixedClock
    agent_clock: AgentFixedClock
    repo: InMemoryAppointmentRepository
    lockout_store: InMemoryVerificationLockoutStore
    api_http: httpx.AsyncClient
    api_client: SchedulingApiClient
    turn: VoiceTurnState
    hooks: RecordingVoiceHooks
    screener: VoiceTurnScreener
    stt: ScriptedIngress
    tts: TimedEgress
    session_ref_hash: str
    client_ip_hash: str
    auto_mark_played: bool = True
    events: list[Event] = field(default_factory=list)
    spoken_outputs: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    _queue: LiveRequestQueue | None = None
    _task: asyncio.Task[None] | None = None
    _event_waiters: list[tuple[Callable[[Event], bool], asyncio.Future[Event]]] = field(
        default_factory=list
    )

    def advance_clocks(self, delta: timedelta) -> None:
        """Advance both scheduling-api and agent clocks in lockstep."""
        self.api_clock.advance(delta)
        self.agent_clock.advance(delta)

    @property
    def appointments(self) -> list[Any]:
        """Return all stored appointments from the in-memory repository."""
        return list(self.repo._appointments.values())

    async def start(self) -> None:
        """Start ``Runner.run_live`` and seed the live session with temp request headers."""
        await self.session_service.create_session(
            app_name=self.app_name,
            user_id=self.user_id,
            session_id=self.session_id,
        )
        self._queue = LiveRequestQueue()
        self._queue.send(
            LiveRequest(
                state_delta=build_temp_request_context_delta(
                    client_ip_hash=self.client_ip_hash,
                    session_ref_hash=self.session_ref_hash,
                )
            )
        )
        self._queue.send_realtime(_DUMMY_AUDIO)

        async def _consume() -> None:
            assert self._queue is not None
            try:
                async for ev in self.runner.run_live(
                    user_id=self.user_id,
                    session_id=self.session_id,
                    live_request_queue=self._queue,
                    run_config=RunConfig(response_modalities=[types.Modality.AUDIO]),
                ):
                    self.events.append(ev)
                    if ev.output_transcription and ev.output_transcription.finished:
                        self.spoken_outputs.append(ev.output_transcription.text or "")
                    if ev.turn_complete and self.auto_mark_played:
                        self.turn.mark_played(self.hooks.current_reply_id())
                    self._notify_waiters(ev)
            except Exception as exc:
                self.errors.append(f"{type(exc).__name__}: {exc}")

        self._task = asyncio.create_task(_consume())
        await asyncio.sleep(0.05)

    def _notify_waiters(self, ev: Event) -> None:
        remaining: list[tuple[Callable[[Event], bool], asyncio.Future[Event]]] = []
        for predicate, fut in self._event_waiters:
            if fut.done():
                continue
            if predicate(ev):
                fut.set_result(ev)
            else:
                remaining.append((predicate, fut))
        self._event_waiters = remaining

    async def wait_for_event(
        self,
        predicate: Callable[[Event], bool],
        *,
        timeout: float = 5.0,
    ) -> Event:
        """Wait until ``run_live`` emits an event matching ``predicate``."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Event] = loop.create_future()
        self._event_waiters.append((predicate, fut))
        try:
            async with asyncio.timeout(timeout):
                return await fut
        finally:
            self._event_waiters = [(p, f) for p, f in self._event_waiters if f is not fut]

    async def say_and_wait(self, text: str, *, timeout: float = 5.0) -> str:
        """Send one spoken turn, wait for ``turn_complete``, and return newly spoken text."""
        before_count = len(self.spoken_outputs)
        waiter = asyncio.create_task(
            self.wait_for_event(lambda ev: bool(ev.turn_complete), timeout=timeout)
        )
        await asyncio.sleep(0)
        self.stt.say(text)
        await waiter
        return " ".join(self.spoken_outputs[before_count:]).strip()

    def send_resume_marker(self) -> None:
        """Inject ``turn.resume_marker`` via ``LiveRequestQueue.send_content``."""
        assert self._queue is not None
        self._queue.send_content(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=self.turn.resume_marker)],
            )
        )

    async def get_state(self) -> dict[str, Any]:
        """Return a snapshot of the live session's persisted state."""
        session = await self.session_service.get_session(
            app_name=self.app_name,
            user_id=self.user_id,
            session_id=self.session_id,
        )
        assert session is not None
        return dict(session.state)

    async def stop(self) -> None:
        """Close the live queue gracefully, cancel screener tasks, and close HTTP clients."""
        try:
            if self._queue is not None:
                self._queue.close()
            if self._task is not None:
                try:
                    async with asyncio.timeout(5.0):
                        await self._task
                except TimeoutError:
                    self._task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._task
        finally:
            await self.screener.aclose()
            await self.api_client.aclose()
            await self.api_http.aclose()


async def build_voice_harness(
    *,
    text_model: BaseLlm,
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    ms_per_char: float = 1.0,
    auto_mark_played: bool = True,
    settings_overrides: dict[str, Any] | None = None,
    api_transport_wrapper: Callable[[httpx.AsyncBaseTransport], httpx.AsyncBaseTransport]
    | None = None,
) -> VoiceAgentHarness:
    """Create a wired VoiceAgentHarness backed by the real in-memory scheduling-api."""
    api_clock = ApiFixedClock(FROZEN_START)
    agent_clock = AgentFixedClock(FROZEN_START.astimezone(UTC))

    api_settings = SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr("voice-slot-hmac-key-32-bytes-minimum!!"),
        appointment_token_hmac_key=SecretStr("voice-appt-hmac-key-32-bytes-minimum!!"),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        trust_local_gateway_headers=True,
        otel_exporter="none",
    )
    container = build_in_memory_container(
        settings=api_settings,
        clock=api_clock,
        code_generator=CrockfordCodeGenerator(),
    )
    app = create_app(settings=api_settings, container=container)
    assert isinstance(container.repo, InMemoryAppointmentRepository)
    assert isinstance(container.lockout_store, InMemoryVerificationLockoutStore)

    session_ref_hash = container.hasher.hash_session_ref("voice-session-1")
    client_ip_hash = container.hasher.hash_client_ip_prefix("198.51.100.0/24")

    base_transport: httpx.AsyncBaseTransport = httpx.ASGITransport(
        app=app, raise_app_exceptions=False
    )
    transport = (
        api_transport_wrapper(base_transport)
        if api_transport_wrapper is not None
        else base_transport
    )
    raw_http = httpx.AsyncClient(
        transport=transport,
        base_url="http://scheduling-api.local",
        headers={
            "X-Session-Ref-Hash": session_ref_hash,
            "X-Client-Ip-Hash": client_ip_hash,
        },
    )
    api_client = SchedulingApiClient(
        base_url="http://scheduling-api.local",
        id_token_provider=NoopIdTokenProvider(),
        http_client=raw_http,
        read_max_retries=0,
        mutation_max_retries=0,
    )

    cfg_kwargs: dict[str, Any] = {
        "app_env": "local",
        "scheduling_api_url": "http://scheduling-api.local",
        "hash_hmac_key": SecretStr(TEST_HASH_KEY),
        "commit_grace_timeout_seconds": 0.2,
        "commit_reconcile_poll_seconds": 0.02,
    }
    if settings_overrides:
        cfg_kwargs.update(settings_overrides)
    settings = AgentSettings(**cfg_kwargs)

    resolved_classifier = classifier or NoopSafetyClassifier()
    resolved_armor = model_armor or NoopModelArmorScreener()

    turn = VoiceTurnState()
    hooks = RecordingVoiceHooks()
    stt = ScriptedIngress()
    tts = TimedEgress(ms_per_char=ms_per_char, on_start=lambda _n: hooks.next_reply_id())
    screener = VoiceTurnScreener(
        classifier=resolved_classifier,
        model_armor=resolved_armor,
        budget_seconds=settings.screening_timeout_seconds,
    )
    services = VoiceAgentServices(
        api_client=api_client,
        clock=agent_clock,
        classifier=resolved_classifier,
        model_armor=resolved_armor,
        text_model=text_model,
    )
    agent = build_voice_agent(
        settings,
        turn=turn,
        hooks=hooks,
        stt=stt,
        tts=tts,
        services=services,
        screener=screener,
    )

    session_service = InMemorySessionService()
    app_name = "riverbend_voice_test"
    user_id = "voice-patient"
    session_id = "voice-call-1"
    runner = Runner(agent=agent, app_name=app_name, session_service=session_service)

    return VoiceAgentHarness(
        agent=agent,
        runner=runner,
        session_service=session_service,
        app_name=app_name,
        user_id=user_id,
        session_id=session_id,
        api_clock=api_clock,
        agent_clock=agent_clock,
        repo=container.repo,
        lockout_store=container.lockout_store,
        api_http=raw_http,
        api_client=api_client,
        turn=turn,
        hooks=hooks,
        screener=screener,
        stt=stt,
        tts=tts,
        session_ref_hash=session_ref_hash,
        client_ip_hash=client_ip_hash,
        auto_mark_played=auto_mark_played,
    )
