"""Dependency container and wiring factories for conversation-gateway."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from google.adk.models.base_llm import BaseLlm
from google.adk.sessions import BaseSessionService, DatabaseSessionService, InMemorySessionService
from sqlalchemy import text

from conversation_gateway.chat.service import ChatService
from conversation_gateway.config import GatewaySettings, LlmMode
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
from conversation_gateway.security.cookies import SessionCookieSigner
from conversation_gateway.security.credentials import CredentialChecker
from conversation_gateway.security.hashing import GatewayHasher
from conversation_gateway.security.rate_limit import InMemoryRateLimiter
from conversation_gateway.security.recaptcha import (
    GoogleRecaptchaEnterpriseVerifier,
    NoopRecaptchaVerifier,
    RecaptchaVerifier,
)
from conversation_gateway.stub_llm import StubChatLlm
from riverbend_agent.agent import build_agent
from riverbend_agent.client import SchedulingApiClient
from riverbend_agent.clock import Clock, FixedClock, SystemClock
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.policy.screening import ModelArmorScreener, SafetyClassifier
from riverbend_contracts import Channel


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
    api_client: SchedulingApiClient
    owns_api_client: bool
    chat_service: ChatService
    session_rate_limiter: InMemoryRateLimiter
    message_rate_limiter: InMemoryRateLimiter
    recaptcha_verifier: RecaptchaVerifier
    owns_recaptcha_verifier: bool
    credential_checker: CredentialChecker | None
    db_health_check: Callable[[], Awaitable[bool]]
    db_handle: DatabaseEngineHandle | None = None

    async def close(self) -> None:
        """Dispose owned clients, session service, database pool, and Cloud SQL connector."""
        if self.owns_api_client:
            await self.api_client.aclose()
        if self.owns_recaptcha_verifier and isinstance(
            self.recaptcha_verifier, GoogleRecaptchaEnterpriseVerifier
        ):
            await self.recaptcha_verifier.aclose()
        if self.db_handle is not None:
            await self.db_handle.dispose()


def _resolve_clock(settings: GatewaySettings, override_clock: Clock | None) -> Clock:
    if override_clock is not None:
        return override_clock
    parsed = settings.parsed_clock_override()
    if parsed is not None:
        return FixedClock(parsed)
    return SystemClock()


def _resolve_recaptcha_verifier(
    settings: GatewaySettings,
    override: RecaptchaVerifier | None,
) -> tuple[RecaptchaVerifier, bool]:
    if override is not None:
        return override, False
    if not settings.enable_recaptcha:
        return NoopRecaptchaVerifier(), False
    if not settings.google_cloud_project or not settings.recaptcha_site_key:
        msg = "ENABLE_RECAPTCHA=true requires GOOGLE_CLOUD_PROJECT and RECAPTCHA_SITE_KEY."
        raise ValueError(msg)
    return (
        GoogleRecaptchaEnterpriseVerifier(
            project_id=settings.google_cloud_project,
            site_key=settings.recaptcha_site_key,
            min_score=settings.recaptcha_min_score,
            timeout_seconds=settings.recaptcha_timeout_seconds,
        ),
        True,
    )


def _wire_container(
    *,
    settings: GatewaySettings,
    clock: Clock,
    session_service: BaseSessionService,
    session_store: ChatSessionStore,
    lock_store: SessionLockStore,
    db_health_check: Callable[[], Awaitable[bool]],
    api_client: SchedulingApiClient | None = None,
    model: str | BaseLlm | None = None,
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    recaptcha_verifier: RecaptchaVerifier | None = None,
    credential_checker: CredentialChecker | None = None,
    db_handle: DatabaseEngineHandle | None = None,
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
    resolved_recaptcha, owns_recaptcha = _resolve_recaptcha_verifier(settings, recaptcha_verifier)

    return GatewayContainer(
        settings=settings,
        clock=clock,
        hasher=hasher,
        cookie_signer=cookie_signer,
        sealer=sealer,
        session_service=session_service,
        session_store=session_store,
        lock_store=lock_store,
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
        recaptcha_verifier=resolved_recaptcha,
        owns_recaptcha_verifier=owns_recaptcha,
        credential_checker=credential_checker,
        db_health_check=db_health_check,
        db_handle=db_handle,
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
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    recaptcha_verifier: RecaptchaVerifier | None = None,
    credential_checker: CredentialChecker | None = None,
    db_health_check: Callable[[], Awaitable[bool]] | None = None,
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
        db_health_check=db_health_check or _default_healthy,
        api_client=api_client,
        model=model,
        classifier=classifier,
        model_armor=model_armor,
        recaptcha_verifier=recaptcha_verifier,
        credential_checker=credential_checker,
    )


async def build_postgres_container(
    *,
    settings: GatewaySettings,
    clock: Clock | None = None,
    api_client: SchedulingApiClient | None = None,
    model: str | BaseLlm | None = None,
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    recaptcha_verifier: RecaptchaVerifier | None = None,
    credential_checker: CredentialChecker | None = None,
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
            db_health_check=_pg_health,
            api_client=api_client,
            model=model,
            classifier=classifier,
            model_armor=model_armor,
            recaptcha_verifier=recaptcha_verifier,
            credential_checker=credential_checker,
            db_handle=db_handle,
        )
    except Exception:
        await db_handle.dispose()
        raise
