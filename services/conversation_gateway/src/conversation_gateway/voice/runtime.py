"""Process-shared VoiceRuntime holding speech adapters, factory, and open calls (V4.2 §2)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import structlog
from google.adk.live import LiveEgress, LiveIngress
from google.adk.models.base_llm import BaseLlm
from google.adk.sessions import BaseSessionService

from conversation_gateway.config import GatewaySettings, VoiceSpeechMode
from conversation_gateway.stub_llm import StubChatLlm
from conversation_gateway.voice.fake_speech import FakeVoiceStt, FakeVoiceTts
from riverbend_agent.client import SchedulingApiClient
from riverbend_agent.client.screening import ModelArmorRestClient, build_default_screeners
from riverbend_agent.clock import Clock
from riverbend_agent.policy.screening import ModelArmorScreener, SafetyClassifier
from riverbend_agent.voice import (
    CascadeVoicePipelineFactory,
    PhraseBank,
    VoiceAgentServices,
    VoicePipelineFactory,
    build_voice_stt,
    build_voice_text_model,
    build_voice_tts,
)
from riverbend_contracts import SeedData

logger = structlog.get_logger(__name__)

DEFAULT_START_CALL_TIMEOUT_SECONDS = 15.0
DEFAULT_SEND_TIMEOUT_SECONDS = 5.0
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15.0
DEFAULT_END_DRAIN_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class VoiceRouteTiming:
    """Timing budgets for the voice route and call session (production defaults per V4.2)."""

    start_call_timeout_seconds: float = DEFAULT_START_CALL_TIMEOUT_SECONDS
    send_timeout_seconds: float = DEFAULT_SEND_TIMEOUT_SECONDS
    heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    end_drain_timeout_seconds: float = DEFAULT_END_DRAIN_TIMEOUT_SECONDS
    monotonic_fn: Callable[[], float] = time.monotonic


class ActiveCallHandle(Protocol):
    """Handle registered by active VoiceCallSessions so shutdown can end them gracefully."""

    def request_shutdown(self) -> None:
        """Signal the call to start graceful shutdown."""
        ...

    async def wait_finished(self) -> None:
        """Wait until the call has finished draining and releasing resources."""
        ...


def build_stt_vocabulary(seed: SeedData) -> list[str]:
    """Extract STT custom vocabulary (appointment types and accepted insurance plans) from seed."""
    return [
        *(appt_type.name for appt_type in seed.appointment_types),
        *seed.insurance.accepted_plans,
    ]


class VoiceRuntime:
    """Process-shared voice dependencies, PhraseBank lifecycle, and open-call counter."""

    def __init__(
        self,
        *,
        factory: VoicePipelineFactory,
        max_calls_per_instance: int,
        phrase_bank: PhraseBank | None = None,
        services: VoiceAgentServices | None = None,
        stt: LiveIngress | None = None,
        tts: LiveEgress | None = None,
        owned_model_armor: ModelArmorRestClient | None = None,
        timing: VoiceRouteTiming | None = None,
    ) -> None:
        self._factory = factory
        self._max_calls_per_instance = max_calls_per_instance
        self._phrase_bank = phrase_bank
        self._services = services
        self._stt = stt
        self._tts = tts
        self._owned_model_armor = owned_model_armor
        self._timing = timing or VoiceRouteTiming()
        self._open_calls: int = 0
        self._active_sessions: set[ActiveCallHandle] = set()

    @classmethod
    def build(
        cls,
        *,
        settings: GatewaySettings,
        api_client: SchedulingApiClient,
        clock: Clock,
        session_service: BaseSessionService,
        seed_data: SeedData,
        stt: LiveIngress | None = None,
        tts: LiveEgress | None = None,
        model: BaseLlm | None = None,
        classifier: SafetyClassifier | None = None,
        model_armor: ModelArmorScreener | None = None,
        pipeline_factory: VoicePipelineFactory | None = None,
        timing: VoiceRouteTiming | None = None,
    ) -> VoiceRuntime:
        """Build VoiceRuntime, creating only the components not explicitly injected."""
        if pipeline_factory is not None:
            bank = (
                pipeline_factory.phrase_bank
                if isinstance(pipeline_factory, CascadeVoicePipelineFactory)
                else None
            )
            return cls(
                factory=pipeline_factory,
                max_calls_per_instance=settings.voice_max_calls_per_instance,
                phrase_bank=bank,
                timing=timing,
            )

        agent_settings = settings.to_agent_settings()
        use_fake = settings.voice_speech_mode == VoiceSpeechMode.FAKE
        if use_fake:
            agent_settings = agent_settings.model_copy(
                update={"voice_phrase_bank_min_interval_seconds": 0.0}
            )
            resolved_stt: LiveIngress = stt if stt is not None else FakeVoiceStt()
            resolved_tts: LiveEgress = tts if tts is not None else FakeVoiceTts()
            resolved_model: BaseLlm = model if model is not None else StubChatLlm(clock=clock)
        else:
            vocab = build_stt_vocabulary(seed_data)
            resolved_stt = (
                stt if stt is not None else build_voice_stt(agent_settings, custom_vocabulary=vocab)
            )
            resolved_tts = tts if tts is not None else build_voice_tts(agent_settings)
            resolved_model = model if model is not None else build_voice_text_model(agent_settings)

        owned_armor: ModelArmorRestClient | None = None
        if classifier is None or model_armor is None:
            default_classifier, default_armor = build_default_screeners(agent_settings)
            resolved_classifier = classifier if classifier is not None else default_classifier
            resolved_armor = model_armor if model_armor is not None else default_armor
            if model_armor is None and isinstance(default_armor, ModelArmorRestClient):
                owned_armor = default_armor
        else:
            resolved_classifier = classifier
            resolved_armor = model_armor

        services = VoiceAgentServices(
            api_client=api_client,
            clock=clock,
            classifier=resolved_classifier,
            model_armor=resolved_armor,
            text_model=resolved_model,
        )
        factory = CascadeVoicePipelineFactory(
            settings=agent_settings,
            session_service=session_service,
            stt=resolved_stt,
            tts=resolved_tts,
            services=services,
            app_name=settings.adk_app_name,
        )
        return cls(
            factory=factory,
            max_calls_per_instance=settings.voice_max_calls_per_instance,
            phrase_bank=factory.phrase_bank,
            services=services,
            stt=resolved_stt,
            tts=resolved_tts,
            owned_model_armor=owned_armor,
            timing=timing,
        )

    @property
    def factory(self) -> VoicePipelineFactory:
        """Process-shared VoicePipelineFactory."""
        return self._factory

    @property
    def phrase_bank(self) -> PhraseBank | None:
        """Process-shared PhraseBank (reused from CascadeVoicePipelineFactory, never duplicated)."""
        return self._phrase_bank

    @property
    def services(self) -> VoiceAgentServices | None:
        """Process-shared VoiceAgentServices when built with the cascade pipeline."""
        return self._services

    @property
    def stt(self) -> LiveIngress | None:
        """Shared STT adapter when built with the cascade pipeline."""
        return self._stt

    @property
    def tts(self) -> LiveEgress | None:
        """Shared TTS adapter when built with the cascade pipeline."""
        return self._tts

    @property
    def timing(self) -> VoiceRouteTiming:
        """Configured route/session timing budgets."""
        return self._timing

    @property
    def open_calls(self) -> int:
        """Current count of open calls on this gateway instance."""
        return self._open_calls

    @property
    def max_calls_per_instance(self) -> int:
        """Configured maximum concurrent calls per instance."""
        return self._max_calls_per_instance

    def start(self) -> None:
        """Begin background PhraseBank synthesis on gateway startup."""
        if self._phrase_bank is not None:
            self._phrase_bank.start_loading()

    def try_acquire_call_slot(self) -> bool:
        """Check capacity and increment open-call count atomically (no await between)."""
        if self._open_calls >= self._max_calls_per_instance:
            return False
        self._open_calls += 1
        return True

    def release_call_slot(self) -> None:
        """Decrement open-call count safely."""
        if self._open_calls > 0:
            self._open_calls -= 1

    def register_session(self, session: ActiveCallHandle) -> None:
        """Track an active call session for graceful shutdown."""
        self._active_sessions.add(session)

    def unregister_session(self, session: ActiveCallHandle) -> None:
        """Stop tracking a finished call session."""
        self._active_sessions.discard(session)

    async def aclose(self) -> None:
        """Signal active calls to drain cleanly, then close PhraseBank and owned clients."""
        active = list(self._active_sessions)
        for session in active:
            session.request_shutdown()
        if active:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._timing.end_drain_timeout_seconds):
                    await asyncio.gather(
                        *(session.wait_finished() for session in active),
                        return_exceptions=True,
                    )
        if self._phrase_bank is not None:
            await self._phrase_bank.aclose()
        if self._owned_model_armor is not None:
            await self._owned_model_armor.aclose()
