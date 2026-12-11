"""Process-shared VoicePipelineFactory creating isolated per-call CascadeLive calls (V3.1 §1)."""

from __future__ import annotations

import time
from collections.abc import Callable

from google.adk.live import LiveEgress, LiveIngress
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService

from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.voice_turns import VoiceTurnState
from riverbend_agent.voice.agent import VoiceAgentServices, build_voice_agent
from riverbend_agent.voice.events import VoiceCallContext
from riverbend_agent.voice.pipeline import (
    DEFAULT_END_DRAIN_TIMEOUT_SECONDS,
    CascadeVoicePipeline,
)
from riverbend_agent.voice.screening import VoiceTurnScreener

DEFAULT_VOICE_APP_NAME = "riverbend_gateway"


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
        app_name: str = DEFAULT_VOICE_APP_NAME,
        monotonic_fn: Callable[[], float] = time.monotonic,
        end_drain_timeout_seconds: float = DEFAULT_END_DRAIN_TIMEOUT_SECONDS,
    ) -> None:
        self._settings = settings
        self._session_service = session_service
        self._stt = stt
        self._tts = tts
        self._services = services
        self._app_name = app_name
        self._monotonic = monotonic_fn
        self._end_drain_timeout_seconds = end_drain_timeout_seconds

    @property
    def app_name(self) -> str:
        """ADK application name used when creating voice sessions."""
        return self._app_name

    async def start_call(self, call: VoiceCallContext) -> CascadeVoicePipeline:
        """Create the ADK session and start one live voice call with fresh per-call state."""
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
            monotonic_fn=self._monotonic,
            end_drain_timeout_seconds=self._end_drain_timeout_seconds,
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
