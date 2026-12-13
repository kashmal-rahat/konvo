"""Process-shared VoicePipelineFactory creating isolated per-call CascadeLive calls (V3.1 §1)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from enum import Enum

from google.adk.live import LiveEgress, LiveIngress
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService

from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.voice_turns import VoiceTurnState
from riverbend_agent.voice.agent import VoiceAgentServices, build_voice_agent
from riverbend_agent.voice.call_timers import (
    MAX_TIME_LIMIT_OVERRUN_SECONDS,
    PLAYBACK_DONE_FALLBACK_SECONDS,
)
from riverbend_agent.voice.events import VoiceCallContext
from riverbend_agent.voice.phrase_bank import DEFAULT_PHRASE_WAIT_TIMEOUT_SECONDS, PhraseBank
from riverbend_agent.voice.pipeline import (
    DEFAULT_END_DRAIN_TIMEOUT_SECONDS,
    CascadeVoicePipeline,
)
from riverbend_agent.voice.screening import VoiceTurnScreener

DEFAULT_VOICE_APP_NAME = "riverbend_gateway"


class _DefaultPhraseBank(Enum):
    UNSET = "unset"


_USE_DEFAULT_PHRASE_BANK = _DefaultPhraseBank.UNSET


class CascadeVoicePipelineFactory:
    """Starts isolated per-call CascadeVoicePipeline instances sharing STT, TTS, and services."""

    def __init__(
        self,
        *,
        settings: AgentSettings,
        session_service: BaseSessionService,
        stt: LiveIngress,
        tts: LiveEgress,
        services: VoiceAgentServices,
        phrase_bank: PhraseBank | _DefaultPhraseBank | None = _USE_DEFAULT_PHRASE_BANK,
        phrase_wait_timeout_seconds: float = DEFAULT_PHRASE_WAIT_TIMEOUT_SECONDS,
        app_name: str = DEFAULT_VOICE_APP_NAME,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        end_drain_timeout_seconds: float = DEFAULT_END_DRAIN_TIMEOUT_SECONDS,
        playback_fallback_seconds: float = PLAYBACK_DONE_FALLBACK_SECONDS,
        max_overrun_seconds: float = MAX_TIME_LIMIT_OVERRUN_SECONDS,
    ) -> None:
        self._settings = settings
        self._session_service = session_service
        self._stt = stt
        self._tts = tts
        self._services = services
        if isinstance(phrase_bank, _DefaultPhraseBank):
            self._phrase_bank: PhraseBank | None = PhraseBank(
                tts,
                min_interval_seconds=settings.voice_phrase_bank_min_interval_seconds,
                monotonic_fn=monotonic_fn,
                sleep_fn=sleep_fn,
            )
        elif phrase_bank is None:
            if not settings.is_local:
                msg = "phrase_bank cannot be disabled outside APP_ENV=local."
                raise ValueError(msg)
            self._phrase_bank = None
        else:
            self._phrase_bank = phrase_bank
        self._phrase_wait_timeout_seconds = phrase_wait_timeout_seconds
        self._app_name = app_name
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._end_drain_timeout_seconds = end_drain_timeout_seconds
        self._playback_fallback_seconds = playback_fallback_seconds
        self._max_overrun_seconds = max_overrun_seconds

    @property
    def app_name(self) -> str:
        """ADK application name used when creating voice sessions."""
        return self._app_name

    @property
    def phrase_bank(self) -> PhraseBank | None:
        """Process-shared PhraseBank wired to the shared LiveEgress adapter."""
        return self._phrase_bank

    async def start_call(self, call: VoiceCallContext) -> CascadeVoicePipeline:
        """Wait for cached phrases, create the ADK session, and start one live voice call."""
        if self._phrase_bank is not None:
            await self._phrase_bank.wait_ready(timeout_seconds=self._phrase_wait_timeout_seconds)
        await self._session_service.create_session(
            app_name=self._app_name,
            user_id=call.user_id,
            session_id=call.call_id,
        )
        turn = VoiceTurnState()
        screener = VoiceTurnScreener(
            classifier=self._services.classifier,
            model_armor=self._services.model_armor,
            budget_seconds=self._settings.screening_timeout_seconds,
        )
        pipeline = CascadeVoicePipeline(
            call=call,
            settings=self._settings,
            turn=turn,
            screener=screener,
            stt=self._stt,
            tts=self._tts,
            phrase_bank=self._phrase_bank,
            monotonic_fn=self._monotonic,
            sleep_fn=self._sleep,
            end_drain_timeout_seconds=self._end_drain_timeout_seconds,
            playback_fallback_seconds=self._playback_fallback_seconds,
            max_overrun_seconds=self._max_overrun_seconds,
        )
        agent = build_voice_agent(
            self._settings,
            turn=turn,
            hooks=pipeline,
            stt=pipeline.ingress,
            tts=pipeline.egress,
            services=self._services,
            screener=screener,
        )
        runner = Runner(
            agent=agent,
            app_name=self._app_name,
            session_service=self._session_service,
        )
        pipeline.start(runner)
        return pipeline
