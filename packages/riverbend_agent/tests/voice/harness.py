"""Reusable live voice harness running the real agent with the in-memory scheduling-api."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from google.adk.agents import LlmAgent, RunConfig
from google.adk.events import Event
from google.adk.live import LiveEgress, LiveIngress, LiveRequest, LiveRequestQueue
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
from riverbend_agent.voice.events import EndReason, VoiceCallContext, VoiceEvent
from riverbend_agent.voice.factory import CascadeVoicePipelineFactory
from riverbend_agent.voice.phrase_bank import DEFAULT_PHRASE_WAIT_TIMEOUT_SECONDS, PhraseBank
from riverbend_agent.voice.pipeline import CascadeVoicePipeline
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
    stt: Any
    tts: Any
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


@dataclass
class PipelineTestRig:
    """Runs CascadeVoicePipelineFactory with fake audio against the real in-memory API."""

    factory: CascadeVoicePipelineFactory
    pipeline: CascadeVoicePipeline | None
    call: VoiceCallContext
    session_service: InMemorySessionService
    app_name: str
    api_clock: ApiFixedClock
    agent_clock: AgentFixedClock
    repo: InMemoryAppointmentRepository
    lockout_store: InMemoryVerificationLockoutStore
    api_http: httpx.AsyncClient
    api_client: SchedulingApiClient
    stt: Any
    tts: Any
    session_ref_hash: str
    client_ip_hash: str
    wait_all_phrases: bool = False
    events: list[VoiceEvent] = field(default_factory=list)
    _reader_task: asyncio.Task[None] | None = None
    _waiters: list[tuple[Callable[[VoiceEvent], bool], asyncio.Future[VoiceEvent]]] = field(
        default_factory=list
    )

    @property
    def appointments(self) -> list[Any]:
        """Return all stored appointments from the in-memory repository."""
        return list(self.repo._appointments.values())

    async def start(self, *, send_initial_audio: bool = True) -> None:
        """Start the call via CascadeVoicePipelineFactory and begin collecting VoiceEvents."""
        pipeline = await self.factory.start_call(self.call)
        if self.wait_all_phrases and self.factory.phrase_bank is not None:
            await self.factory.phrase_bank.wait_all_loaded()
        self.pipeline = pipeline

        async def _read() -> None:
            async for ev in pipeline.events():
                self.events.append(ev)
                self._notify_waiters(ev)

        self._reader_task = asyncio.create_task(_read())
        if send_initial_audio:
            pipeline.send_audio(b"\x01\x02" * 1024)
        await asyncio.sleep(0.05)

    def _notify_waiters(self, ev: VoiceEvent) -> None:
        remaining: list[tuple[Callable[[VoiceEvent], bool], asyncio.Future[VoiceEvent]]] = []
        for predicate, fut in self._waiters:
            if fut.done():
                continue
            if predicate(ev):
                fut.set_result(ev)
            else:
                remaining.append((predicate, fut))
        self._waiters = remaining

    async def wait_for_event(
        self,
        predicate: Callable[[VoiceEvent], bool],
        *,
        timeout: float = 5.0,
        start_index: int | None = None,
    ) -> VoiceEvent:
        """Wait for a VoiceEvent matching ``predicate`` (optionally scanning from start_index)."""
        if start_index is not None:
            for existing in self.events[start_index:]:
                if predicate(existing):
                    return existing
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[VoiceEvent] = loop.create_future()
        self._waiters.append((predicate, fut))
        try:
            async with asyncio.timeout(timeout):
                return await fut
        finally:
            self._waiters = [(p, f) for p, f in self._waiters if f is not fut]

    async def wait_for[T](
        self,
        event_type: type[T],
        predicate: Callable[[T], bool] | None = None,
        *,
        timeout: float = 5.0,
        start_index: int | None = None,
    ) -> T:
        """Wait for a VoiceEvent of ``event_type`` matching optional ``predicate``."""

        def _matches(ev: VoiceEvent) -> bool:
            return isinstance(ev, event_type) and (predicate is None or predicate(ev))

        found = await self.wait_for_event(_matches, timeout=timeout, start_index=start_index)
        assert isinstance(found, event_type)
        return found

    async def say_and_wait_reply(
        self,
        text: str,
        *,
        mark_played: bool = True,
        timeout: float = 5.0,
    ) -> tuple[int, str]:
        """Emit one spoken turn, wait for ReplyEnd + final AgentCaption, optionally mark played."""
        from riverbend_agent.voice.events import AgentCaption, ReplyEnd

        start_idx = len(self.events)
        end_waiter = asyncio.create_task(
            self.wait_for_event(lambda ev: isinstance(ev, ReplyEnd), timeout=timeout)
        )
        await asyncio.sleep(0)
        self.stt.say(text)
        reply_end = await end_waiter
        assert isinstance(reply_end, ReplyEnd)
        reply_id: int = reply_end.reply_id
        # Wait for the final AgentCaption for this reply so history is updated before next turn.
        cap = await self.wait_for_event(
            lambda ev: isinstance(ev, AgentCaption) and ev.reply_id == reply_id and ev.final,
            timeout=timeout,
            start_index=start_idx,
        )
        assert isinstance(cap, AgentCaption)
        if mark_played:
            assert self.pipeline is not None
            self.pipeline.playback_done(reply_id)
        return reply_id, cap.text

    async def seed_appointment(
        self,
        *,
        type_id: str = "follow-up",
        date_str: str = "2026-12-03",
        patient_name: str = "Jordan Ellis",
        patient_dob: str = "1987-03-04",
        slot_index: int = 0,
    ) -> dict[str, Any]:
        """Book an existing appointment directly through scheduling-api for mutation call tests."""
        avail = await self.api_http.get(
            "/v1/availability",
            params={"type": type_id, "from": date_str, "to": date_str},
        )
        assert avail.status_code == 200, avail.text
        slot = avail.json()["slots"][slot_index]
        booked = await self.api_http.post(
            "/v1/appointments",
            headers={"Idempotency-Key": f"seed-{type_id}-{date_str}-{slot_index}"},
            json={
                "slot_id": slot["slot_id"],
                "patient": {"name": patient_name, "dob": patient_dob},
            },
        )
        assert booked.status_code == 201, booked.text
        data: dict[str, Any] = booked.json()["appointment"]
        return data

    async def get_state(self) -> dict[str, Any]:
        """Return a snapshot of the call's persisted ADK session state."""
        session = await self.session_service.get_session(
            app_name=self.app_name,
            user_id=self.call.user_id,
            session_id=self.call.call_id,
        )
        assert session is not None
        return dict(session.state)

    async def stop(self, reason: EndReason | None = None) -> None:
        """End the call cleanly and close HTTP clients."""
        try:
            if self.pipeline is not None:
                self.pipeline.request_end(reason or EndReason.CALLER_ENDED)
            if self._reader_task is not None:
                try:
                    async with asyncio.timeout(5.0):
                        await self._reader_task
                except TimeoutError:
                    self._reader_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._reader_task
        finally:
            await self.api_client.aclose()
            await self.api_http.aclose()


async def build_pipeline_rig(
    *,
    text_model: BaseLlm,
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    ms_per_char: float = 1.0,
    settings_overrides: dict[str, Any] | None = None,
    api_transport_wrapper: Callable[[httpx.AsyncBaseTransport], httpx.AsyncBaseTransport]
    | None = None,
    end_drain_timeout_seconds: float = 12.0,
    call_id: str = "voice-testcall0001",
    user_id: str = "browser-session-1",
    max_seconds: int = 600,
    stt: LiveIngress | None = None,
    tts: LiveEgress | None = None,
    enable_phrases: bool = False,
    phrase_bank: PhraseBank | None = None,
    phrase_wait_timeout_seconds: float = DEFAULT_PHRASE_WAIT_TIMEOUT_SECONDS,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> PipelineTestRig:
    """Create a PipelineTestRig backed by CascadeVoicePipelineFactory and in-memory API."""
    from riverbend_agent.voice.events import VoiceCallContext
    from riverbend_agent.voice.factory import CascadeVoicePipelineFactory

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

    session_ref_hash = container.hasher.hash_session_ref(user_id)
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
        "google_cloud_project": None,
        "scheduling_api_url": "http://scheduling-api.local",
        "hash_hmac_key": SecretStr(TEST_HASH_KEY),
        "commit_grace_timeout_seconds": 0.3,
        "commit_reconcile_poll_seconds": 0.02,
        "voice_resume_seconds": 0.15,
        "voice_phrase_bank_min_interval_seconds": 0.0,
    }
    if settings_overrides:
        cfg_kwargs.update(settings_overrides)
    settings = AgentSettings(**cfg_kwargs)

    resolved_classifier = classifier or NoopSafetyClassifier()
    resolved_armor = model_armor or NoopModelArmorScreener()
    resolved_stt = stt or ScriptedIngress()
    resolved_tts = tts or TimedEgress(ms_per_char=ms_per_char)
    session_service = InMemorySessionService()
    services = VoiceAgentServices(
        api_client=api_client,
        clock=agent_clock,
        classifier=resolved_classifier,
        model_armor=resolved_armor,
        text_model=text_model,
    )
    factory_kwargs: dict[str, Any] = {
        "settings": settings,
        "session_service": session_service,
        "stt": resolved_stt,
        "tts": resolved_tts,
        "services": services,
        "phrase_wait_timeout_seconds": phrase_wait_timeout_seconds,
        "monotonic_fn": monotonic_fn,
        "sleep_fn": sleep_fn,
        "end_drain_timeout_seconds": end_drain_timeout_seconds,
    }
    if phrase_bank is not None:
        factory_kwargs["phrase_bank"] = phrase_bank
    elif not enable_phrases:
        factory_kwargs["phrase_bank"] = None
    factory = CascadeVoicePipelineFactory(**factory_kwargs)
    call = VoiceCallContext(
        user_id=user_id,
        call_id=call_id,
        client_ip_hash=client_ip_hash,
        session_ref_hash=session_ref_hash,
        max_seconds=max_seconds,
    )
    return PipelineTestRig(
        factory=factory,
        pipeline=None,
        call=call,
        session_service=session_service,
        app_name=factory.app_name,
        api_clock=api_clock,
        agent_clock=agent_clock,
        repo=container.repo,
        lockout_store=container.lockout_store,
        api_http=raw_http,
        api_client=api_client,
        stt=resolved_stt,
        tts=resolved_tts,
        session_ref_hash=session_ref_hash,
        client_ip_hash=client_ip_hash,
        wait_all_phrases=enable_phrases and phrase_bank is None,
    )
