"""Dependency container and wiring factories for conversation-gateway."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import structlog
from google.adk.live import LiveEgress, LiveIngress
from google.adk.models.base_llm import BaseLlm
from google.adk.sessions import BaseSessionService, DatabaseSessionService, InMemorySessionService
from sqlalchemy import text

from conversation_gateway.chat.service import ChatService
from conversation_gateway.config import GatewaySettings, LlmMode, VoiceSpeechMode
from conversation_gateway.degraded import DegradedResponder
from conversation_gateway.persistence.engine import (
    DatabaseConfig,
    DatabaseEngineHandle,
    create_database_engine,
)
from conversation_gateway.persistence.session_lock import (
    InMemorySessionLockStore,
    PostgresSessionLockStore,
    SessionLockStore,
)
from conversation_gateway.persistence.session_store import (
    ChatSessionStore,
    InMemoryChatSessionStore,
    PostgresChatSessionStore,
)
from conversation_gateway.persistence.voice_calls import (
    InMemoryVoiceCallStore,
    PostgresVoiceCallStore,
    VoiceCallStore,
)
from conversation_gateway.security.access_code import (
    AccessCodeVerifier,
    InMemoryAccessCodeLockout,
)
from conversation_gateway.security.cookies import SessionCookieSigner
from conversation_gateway.security.credentials import CredentialChecker
from conversation_gateway.security.hashing import GatewayHasher
from conversation_gateway.security.rate_limit import InMemoryRateLimiter
from conversation_gateway.stub_llm import StubChatLlm
from conversation_gateway.voice.runtime import VoiceRouteTiming, VoiceRuntime
from riverbend_agent.agent import build_agent
from riverbend_agent.client import SchedulingApiClient
from riverbend_agent.clock import Clock, FixedClock, SystemClock
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.policy.screening import ModelArmorScreener, SafetyClassifier
from riverbend_agent.voice import VoicePipelineFactory
from riverbend_contracts import Channel

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class GatewayContainer:
    """Wired runtime dependency container held on FastAPI app.state."""

    settings: GatewaySettings
    clock: Clock
    hasher: GatewayHasher
    cookie_signer: SessionCookieSigner
    sealer: PendingActionSealer
    session_service: BaseSessionService
    session_store: ChatSessionStore
    lock_store: SessionLockStore
    voice_call_store: VoiceCallStore
    api_client: SchedulingApiClient
    owns_api_client: bool
    chat_service: ChatService
    session_rate_limiter: InMemoryRateLimiter
    message_rate_limiter: InMemoryRateLimiter
    access_code_verifier: AccessCodeVerifier
    access_code_lockout: InMemoryAccessCodeLockout
    credential_checker: CredentialChecker | None
    db_health_check: Callable[[], Awaitable[bool]]
    db_handle: DatabaseEngineHandle | None = None
    voice_runtime: VoiceRuntime | None = None

    async def close(self) -> None:
        """Dispose active voice calls, owned clients, database pool, and Cloud SQL connector."""
        if self.voice_runtime is not None:
            await self.voice_runtime.aclose()
        if self.owns_api_client:
            await self.api_client.aclose()
        if self.db_handle is not None:
            await self.db_handle.dispose()


def _resolve_clock(settings: GatewaySettings, override_clock: Clock | None) -> Clock:
    if override_clock is not None:
        return override_clock
    parsed = settings.parsed_clock_override()
    if parsed is not None:
        return FixedClock(parsed)
    return SystemClock()


def _wire_container(
    *,
    settings: GatewaySettings,
    clock: Clock,
    session_service: BaseSessionService,
    session_store: ChatSessionStore,
    lock_store: SessionLockStore,
    voice_call_store: VoiceCallStore,
    db_health_check: Callable[[], Awaitable[bool]],
    api_client: SchedulingApiClient | None = None,
    model: str | BaseLlm | None = None,
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    access_code_monotonic_fn: Callable[[], float] | None = None,
    credential_checker: CredentialChecker | None = None,
    db_handle: DatabaseEngineHandle | None = None,
    voice_stt: LiveIngress | None = None,
    voice_tts: LiveEgress | None = None,
    voice_model: BaseLlm | None = None,
    voice_pipeline_factory: VoicePipelineFactory | None = None,
    voice_timing: VoiceRouteTiming | None = None,
) -> GatewayContainer:
    agent_settings = settings.to_agent_settings()
    owns_client = api_client is None
    resolved_client = api_client or SchedulingApiClient.from_settings(agent_settings)

    resolved_model: str | BaseLlm | None = model
    if resolved_model is None and settings.llm_mode == LlmMode.STUB:
        # Reachable ONLY when GatewaySettings verified APP_ENV=local & K_SERVICE unset
        resolved_model = StubChatLlm(clock=clock)

    agent = build_agent(
        agent_settings,
        Channel.WEB,
        api_client=resolved_client,
        clock=clock,
        model=resolved_model,
        classifier=classifier,
        model_armor=model_armor,
    )

    hash_key_str = settings.hash_hmac_key.get_secret_value()
    hasher = GatewayHasher(hash_key_str.encode("utf-8"))
    cookie_signer = SessionCookieSigner(
        settings.session_cookie_key.get_secret_value().encode("utf-8")
    )
    sealer = PendingActionSealer(hash_key_str)
    degraded_responder = DegradedResponder.from_seed_file(settings.seed_data_path)

    chat_service = ChatService(
        settings=settings,
        agent=agent,
        session_service=session_service,
        lock_store=lock_store,
        api_client=resolved_client,
        clock=clock,
        sealer=sealer,
        degraded_responder=degraded_responder,
    )
    access_code_secret = (
        settings.chat_access_code.get_secret_value()
        if settings.chat_access_code is not None
        else None
    )
    access_code_verifier = AccessCodeVerifier(hasher=hasher, secret_code=access_code_secret)
    access_code_lockout = InMemoryAccessCodeLockout(
        monotonic_fn=access_code_monotonic_fn or time.monotonic,
    )

    voice_runtime: VoiceRuntime | None = None
    if settings.voice_enabled:
        resolved_voice_model = voice_model
        if (
            resolved_voice_model is None
            and settings.voice_speech_mode == VoiceSpeechMode.FAKE
            and isinstance(resolved_model, BaseLlm)
        ):
            resolved_voice_model = resolved_model
        try:
            voice_runtime = VoiceRuntime.build(
                settings=settings,
                api_client=resolved_client,
                clock=clock,
                session_service=session_service,
                seed_data=degraded_responder.seed_data,
                stt=voice_stt,
                tts=voice_tts,
                model=resolved_voice_model,
                classifier=classifier,
                model_armor=model_armor,
                pipeline_factory=voice_pipeline_factory,
                timing=voice_timing,
            )
        except Exception as exc:
            logger.warning(
                "voice_runtime_init_failed",
                error_type=type(exc).__name__,
            )
            voice_runtime = None

    return GatewayContainer(
        settings=settings,
        clock=clock,
        hasher=hasher,
        cookie_signer=cookie_signer,
        sealer=sealer,
        session_service=session_service,
        session_store=session_store,
        lock_store=lock_store,
        voice_call_store=voice_call_store,
        api_client=resolved_client,
        owns_api_client=owns_client,
        chat_service=chat_service,
        session_rate_limiter=InMemoryRateLimiter(
            max_requests=settings.rate_limit_sessions_per_minute,
            window_seconds=60.0,
        ),
        message_rate_limiter=InMemoryRateLimiter(
            max_requests=settings.rate_limit_messages_per_minute,
            window_seconds=60.0,
        ),
        access_code_verifier=access_code_verifier,
        access_code_lockout=access_code_lockout,
        credential_checker=credential_checker,
        db_health_check=db_health_check,
        db_handle=db_handle,
        voice_runtime=voice_runtime,
    )


def build_in_memory_container(
    *,
    settings: GatewaySettings,
    clock: Clock | None = None,
    api_client: SchedulingApiClient | None = None,
    model: str | BaseLlm | None = None,
    session_service: BaseSessionService | None = None,
    session_store: ChatSessionStore | None = None,
    lock_store: SessionLockStore | None = None,
    voice_call_store: VoiceCallStore | None = None,
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    access_code_monotonic_fn: Callable[[], float] | None = None,
    credential_checker: CredentialChecker | None = None,
    db_health_check: Callable[[], Awaitable[bool]] | None = None,
    voice_stt: LiveIngress | None = None,
    voice_tts: LiveEgress | None = None,
    voice_model: BaseLlm | None = None,
    voice_pipeline_factory: VoicePipelineFactory | None = None,
    voice_timing: VoiceRouteTiming | None = None,
) -> GatewayContainer:
    """Build an in-memory GatewayContainer for fast unit/component testing."""
    resolved_clock = _resolve_clock(settings, clock)

    async def _default_healthy() -> bool:
        return True

    return _wire_container(
        settings=settings,
        clock=resolved_clock,
        session_service=session_service or InMemorySessionService(),
        session_store=session_store or InMemoryChatSessionStore(),
        lock_store=lock_store or InMemorySessionLockStore(),
        voice_call_store=voice_call_store or InMemoryVoiceCallStore(),
        db_health_check=db_health_check or _default_healthy,
        api_client=api_client,
        model=model,
        classifier=classifier,
        model_armor=model_armor,
        access_code_monotonic_fn=access_code_monotonic_fn,
        credential_checker=credential_checker,
        voice_stt=voice_stt,
        voice_tts=voice_tts,
        voice_model=voice_model,
        voice_pipeline_factory=voice_pipeline_factory,
        voice_timing=voice_timing,
    )


async def build_postgres_container(
    *,
    settings: GatewaySettings,
    clock: Clock | None = None,
    api_client: SchedulingApiClient | None = None,
    model: str | BaseLlm | None = None,
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    access_code_monotonic_fn: Callable[[], float] | None = None,
    credential_checker: CredentialChecker | None = None,
    voice_stt: LiveIngress | None = None,
    voice_tts: LiveEgress | None = None,
    voice_model: BaseLlm | None = None,
    voice_pipeline_factory: VoicePipelineFactory | None = None,
    voice_timing: VoiceRouteTiming | None = None,
) -> GatewayContainer:
    """Build a PostgreSQL 17-backed GatewayContainer using DatabaseSessionService(db_engine=...)."""
    resolved_clock = _resolve_clock(settings, clock)
    db_handle = await create_database_engine(
        DatabaseConfig(
            database_url=settings.effective_session_database_url,
            cloud_sql_instance=settings.cloud_sql_instance,
            db_iam_user=settings.db_iam_user,
            db_name=settings.session_db_name,
            statement_timeout_ms=settings.db_statement_timeout_ms,
        )
    )
    try:
        session_service = DatabaseSessionService(db_engine=db_handle.engine)
        await session_service.prepare_tables()

        async def _pg_health() -> bool:
            try:
                async with db_handle.engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
                return True
            except Exception:
                return False

        return _wire_container(
            settings=settings,
            clock=resolved_clock,
            session_service=session_service,
            session_store=PostgresChatSessionStore(db_handle.engine),
            lock_store=PostgresSessionLockStore(db_handle.engine),
            voice_call_store=PostgresVoiceCallStore(db_handle.engine),
            db_health_check=_pg_health,
            api_client=api_client,
            model=model,
            classifier=classifier,
            model_armor=model_armor,
            access_code_monotonic_fn=access_code_monotonic_fn,
            credential_checker=credential_checker,
            db_handle=db_handle,
            voice_stt=voice_stt,
            voice_tts=voice_tts,
            voice_model=voice_model,
            voice_pipeline_factory=voice_pipeline_factory,
            voice_timing=voice_timing,
        )
    except Exception:
        await db_handle.dispose()
        raise
