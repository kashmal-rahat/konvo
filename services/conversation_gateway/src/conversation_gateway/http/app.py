"""FastAPI application factory for conversation-gateway."""

from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import structlog
from fastapi import Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google.adk.models.base_llm import BaseLlm
from google.adk.sessions import BaseSessionService
from opentelemetry import metrics
from opentelemetry.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider
from pydantic import TypeAdapter, ValidationError
from starlette.requests import HTTPConnection

from conversation_gateway.chat.service import TurnRequestContext
from conversation_gateway.config import GatewaySettings
from conversation_gateway.http.dependencies import (
    GatewayContainer,
    build_in_memory_container,
    build_postgres_container,
)
from conversation_gateway.http.errors import GatewayHttpError, register_exception_handlers
from conversation_gateway.observability.logging import configure_logging
from conversation_gateway.observability.telemetry import configure_telemetry
from conversation_gateway.persistence.session_lock import SessionLockStore, TurnInProgressError
from conversation_gateway.persistence.session_store import ChatSessionStore
from conversation_gateway.security.client_ip import extract_client_ip_prefix
from conversation_gateway.security.cookies import SESSION_COOKIE_NAME
from conversation_gateway.security.credentials import CredentialChecker, validate_startup_guards
from conversation_gateway.security.csrf import validate_origin
from conversation_gateway.voice.routes import VoiceConnectionHelpers, build_voice_router
from riverbend_agent.client import SchedulingApiClient
from riverbend_agent.clock import Clock
from riverbend_agent.policy.screening import ModelArmorScreener, SafetyClassifier
from riverbend_contracts import (
    ChatActionEventInput,
    ChatHistoryResponse,
    ChatMessageRequest,
    ChatMessageTextInput,
    ChatSessionCreateRequest,
    ChatSessionResponse,
    ErrorCode,
    HealthResponse,
)

logger = structlog.get_logger(__name__)

_CHAT_MESSAGE_ADAPTER: TypeAdapter[ChatMessageRequest] = TypeAdapter(ChatMessageRequest)
_MAX_SESSION_CREATE_BODY_BYTES = 4096


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """Read a request body up to max_bytes, raising 413 problem+json without echoing input."""
    content_length = request.headers.get("content-length")
    if (
        content_length is not None
        and content_length.strip().isdigit()
        and int(content_length.strip()) > max_bytes
    ):
        raise GatewayHttpError(
            status_code=413,
            code=ErrorCode.VALIDATION_ERROR,
            title="Payload Too Large",
            detail="Request body exceeds maximum allowed size.",
        )
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise GatewayHttpError(
                status_code=413,
                code=ErrorCode.VALIDATION_ERROR,
                title="Payload Too Large",
                detail="Request body exceeds maximum allowed size.",
            )
    return bytes(buf)


_WIDGET_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


_ORIGIN_SCHEME_MAP: dict[str, str] = {
    "ws": "http",
    "wss": "https",
}


def _request_origin(connection: HTTPConnection) -> str | None:
    raw_scheme = connection.headers.get("X-Forwarded-Proto") or connection.url.scheme
    host = connection.headers.get("Host") or connection.url.netloc
    if not raw_scheme or not host:
        return None
    scheme = raw_scheme.split(",")[0].strip().lower()
    scheme = _ORIGIN_SCHEME_MAP.get(scheme, scheme)
    if not scheme:
        return None
    return f"{scheme}://{host}"


def _client_ip_hash(connection: HTTPConnection, container: GatewayContainer) -> str:
    xff_headers = connection.headers.getlist("X-Forwarded-For")
    peer_host = connection.client.host if connection.client is not None else None
    prefix = extract_client_ip_prefix(
        mode=container.settings.client_ip_mode,
        xff_headers=xff_headers,
        peer_host=peer_host,
    )
    return container.hasher.hash_client_ip_prefix(prefix)


def _enforce_csrf(connection: HTTPConnection, container: GatewayContainer) -> None:
    origin = connection.headers.get("Origin")
    if not validate_origin(
        origin=origin,
        request_origin=_request_origin(connection),
        allowed_origins=container.settings.cors_allowed_origins,
    ):
        raise GatewayHttpError(
            status_code=403,
            code=ErrorCode.VALIDATION_ERROR,
            title="CSRF Origin Rejected",
            detail="Origin header failed CSRF verification.",
        )


async def _require_active_session(
    connection: HTTPConnection,
    container: GatewayContainer,
    *,
    touch: bool,
) -> tuple[str, str]:
    raw_cookie = connection.cookies.get(SESSION_COOKIE_NAME)
    session_id = container.cookie_signer.verify(raw_cookie)
    if session_id is None:
        raise GatewayHttpError(
            status_code=401,
            code=ErrorCode.SESSION_EXPIRED,
            title="Session Expired",
            detail="Chat session is missing or invalid. Please start a new chat.",
        )

    record = await container.session_store.get(session_id)
    now = container.clock.now()
    if record is None or not record.is_active(
        now=now,
        idle_timeout_seconds=container.settings.idle_timeout_seconds,
    ):
        raise GatewayHttpError(
            status_code=401,
            code=ErrorCode.SESSION_EXPIRED,
            title="Session Expired",
            detail="Your chat session has ended or timed out. Please start a new chat.",
        )

    if touch:
        await container.session_store.touch(session_id, now=now)

    return session_id, record.session_ref_hash


def _get_container(connection: HTTPConnection) -> GatewayContainer:
    container: GatewayContainer = connection.app.state.container
    return container


_AccessCodeResult = Literal["ok", "required", "invalid", "locked"]


def _access_code_required_error() -> GatewayHttpError:
    return GatewayHttpError(
        status_code=403,
        code=ErrorCode.ACCESS_CODE_REQUIRED,
        title="Access Code Required",
        detail="An access code is required to start a chat session.",
    )


def _session_validation_error(detail: str) -> GatewayHttpError:
    return GatewayHttpError(
        status_code=422,
        code=ErrorCode.VALIDATION_ERROR,
        title="Validation Error",
        detail=detail,
    )


def _enforce_session_rate_limit(gw: GatewayContainer, ip_hash: str) -> None:
    rl = gw.session_rate_limiter.check(ip_hash)
    if not rl.allowed:
        raise GatewayHttpError(
            status_code=429,
            code=ErrorCode.RATE_LIMITED,
            title="Too Many Requests",
            detail="Too many chat sessions created from this network. Please wait and retry.",
            headers={"Retry-After": str(rl.retry_after_seconds)},
        )


def _is_missing_access_code(payload: dict[str, Any]) -> bool:
    """An empty body object, or only an absent/blank access_code, counts as "no code"."""
    return payload == {} or (
        set(payload.keys()) == {"access_code"}
        and (
            payload["access_code"] is None
            or (isinstance(payload["access_code"], str) and not payload["access_code"].strip())
        )
    )


async def _read_access_code_payload(
    request: Request,
    ip_hash: str,
    record: Callable[[_AccessCodeResult, str], None],
) -> ChatSessionCreateRequest:
    """Parse the bounded JSON body; a missing code is `access_code_required`, never a failure."""
    raw_bytes = await _read_bounded_body(request, _MAX_SESSION_CREATE_BODY_BYTES)
    if not raw_bytes.strip():
        record("required", ip_hash)
        raise _access_code_required_error()

    try:
        raw_payload: Any = json.loads(raw_bytes)
    except ValueError as exc:
        raise _session_validation_error("Invalid JSON request body.") from exc

    if not isinstance(raw_payload, dict):
        raise _session_validation_error("Request body must be a JSON object.")

    if _is_missing_access_code(raw_payload):
        record("required", ip_hash)
        raise _access_code_required_error()

    try:
        return ChatSessionCreateRequest.model_validate(raw_payload)
    except ValidationError as exc:
        raise _session_validation_error("Access code payload is invalid.") from exc


async def _enforce_access_code(
    request: Request,
    gw: GatewayContainer,
    ip_hash: str,
    record: Callable[[_AccessCodeResult, str], None],
) -> None:
    """Shared chat access code gate (ADR-011): lockout first, then the code check."""
    lock = gw.access_code_lockout.check(ip_hash)
    if not lock.allowed:
        record("locked", ip_hash)
        raise GatewayHttpError(
            status_code=429,
            code=ErrorCode.RATE_LIMITED,
            title="Too Many Requests",
            detail="Too many incorrect access code attempts. Please wait before trying again.",
            headers={"Retry-After": str(lock.retry_after_seconds)},
        )

    parsed_create = await _read_access_code_payload(request, ip_hash, record)
    if not gw.access_code_verifier.verify(parsed_create.access_code):
        gw.access_code_lockout.record_failure(ip_hash)
        record("invalid", ip_hash)
        raise GatewayHttpError(
            status_code=403,
            code=ErrorCode.ACCESS_CODE_INVALID,
            title="Invalid Access Code",
            detail="That access code was not recognized. Please try again.",
        )
    record("ok", ip_hash)


async def _open_chat_session(gw: GatewayContainer, response: Response) -> ChatSessionResponse:
    """Create the anonymous chat + ADK session and set the signed browser-session cookie."""
    session_id = secrets.token_urlsafe(24)
    session_ref_hash = gw.hasher.hash_session_ref(session_id)
    await gw.session_store.create(
        session_id=session_id,
        session_ref_hash=session_ref_hash,
        now=gw.clock.now(),
    )
    await gw.chat_service.ensure_adk_session(session_id)

    signed_cookie = gw.cookie_signer.sign(session_id)
    # Browser session cookie: NO max_age / NO expires so it dies with the browser.
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=signed_cookie,
        httponly=True,
        secure=gw.settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    return ChatSessionResponse(
        session_active=True,
        idle_timeout_seconds=gw.settings.idle_timeout_seconds,
    )


def create_app(  # noqa: C901, PLR0915
    settings: GatewaySettings,
    *,
    container: GatewayContainer | None = None,
    use_postgres: bool = False,
    api_client: SchedulingApiClient | None = None,
    clock: Clock | None = None,
    model: str | BaseLlm | None = None,
    session_service: BaseSessionService | None = None,
    session_store: ChatSessionStore | None = None,
    lock_store: SessionLockStore | None = None,
    classifier: SafetyClassifier | None = None,
    model_armor: ModelArmorScreener | None = None,
    access_code_monotonic_fn: Callable[[], float] | None = None,
    credential_checker: CredentialChecker | None = None,
    db_health_check: Callable[[], Awaitable[bool]] | None = None,
    tracer_provider: TracerProvider | None = None,
    meter_provider: MeterProvider | None = None,
) -> FastAPI:
    """Create the configured conversation-gateway FastAPI application."""
    settings.apply_runtime_env_controls()
    guards_ok, guard_reason = validate_startup_guards(
        settings,
        credential_checker=credential_checker,
    )
    if not guards_ok:
        raise RuntimeError(guard_reason or "Gateway fail-safe startup guard failed.")

    configure_logging(
        log_level=settings.log_level,
        service_name=settings.service_name,
        release=settings.release,
    )

    eager_container: GatewayContainer | None = container
    if eager_container is None and not use_postgres:
        eager_container = build_in_memory_container(
            settings=settings,
            clock=clock,
            api_client=api_client,
            model=model,
            session_service=session_service,
            session_store=session_store,
            lock_store=lock_store,
            classifier=classifier,
            model_armor=model_armor,
            access_code_monotonic_fn=access_code_monotonic_fn,
            credential_checker=credential_checker,
            db_health_check=db_health_check,
        )

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        if not hasattr(app.state, "container") or app.state.container is None:
            app.state.container = await build_postgres_container(
                settings=settings,
                clock=clock,
                api_client=api_client,
                model=model,
                classifier=classifier,
                model_armor=model_armor,
                access_code_monotonic_fn=access_code_monotonic_fn,
                credential_checker=credential_checker,
            )
        if app.state.container.voice_runtime is not None:
            app.state.container.voice_runtime.start()
        try:
            yield
        finally:
            if hasattr(app.state, "container") and app.state.container is not None:
                await app.state.container.close()
            tp: TracerProvider | None = getattr(app.state, "tracer_provider", None)
            if tp is not None:
                tp.shutdown()

    app = FastAPI(
        title="Riverbend Conversation Gateway",
        version=settings.release,
        lifespan=_lifespan,
    )
    if eager_container is not None:
        app.state.container = eager_container

    if settings.cors_allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_allowed_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Content-Type"],
        )

    @app.middleware("http")
    async def _security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if not request.url.path.startswith("/v1/"):
            response.headers.setdefault("Content-Security-Policy", _WIDGET_CSP)
        return response

    register_exception_handlers(app)
    app.state.tracer_provider = configure_telemetry(app, settings, tracer_provider=tracer_provider)
    resolved_meter_provider = meter_provider or metrics.get_meter_provider()
    access_code_attempts_counter = resolved_meter_provider.get_meter(
        "conversation_gateway"
    ).create_counter(
        name="riverbend.access_code.attempts",
        description="Shared chat access code gate attempt outcomes.",
    )

    def _record_access_code_attempt(
        result: _AccessCodeResult,
        client_ip_hash: str,
    ) -> None:
        access_code_attempts_counter.add(1, {"result": result})
        logger.info("chat_access_code_attempt", result=result, client_ip_hash=client_ip_hash)

    @app.get("/health/live", response_model=HealthResponse, tags=["health"])
    async def health_live() -> HealthResponse:
        return HealthResponse(status="ok", service=settings.service_name)

    @app.get("/health/ready", response_model=HealthResponse, tags=["health"])
    async def health_ready(
        gw: GatewayContainer = Depends(_get_container),  # noqa: B008
    ) -> Response:
        ok_guards, reason = validate_startup_guards(
            gw.settings,
            credential_checker=gw.credential_checker,
        )
        if not ok_guards:
            logger.warning("gateway_health_ready_guard_failed", reason=reason)
            return JSONResponse(
                status_code=503,
                content={
                    "status": "degraded",
                    "service": gw.settings.service_name,
                    "detail": "not ready",
                },
            )
        db_ok = await gw.db_health_check()
        if not db_ok:
            logger.warning("gateway_health_ready_db_unavailable")
            return JSONResponse(
                status_code=503,
                content={
                    "status": "degraded",
                    "service": gw.settings.service_name,
                    "detail": "not ready",
                },
            )
        return JSONResponse(
            status_code=200,
            content=HealthResponse(status="ok", service=gw.settings.service_name).model_dump(
                mode="json"
            ),
        )

    @app.post(
        "/v1/chat/sessions",
        response_model=ChatSessionResponse,
        status_code=201,
        tags=["chat"],
    )
    async def create_chat_session(
        request: Request,
        response: Response,
        gw: GatewayContainer = Depends(_get_container),  # noqa: B008
    ) -> ChatSessionResponse:
        # Order of checks (ADR-011): Origin/CSRF -> session-creation rate limit ->
        # access-code lockout and check -> create session.
        _enforce_csrf(request, gw)
        ip_hash = _client_ip_hash(request, gw)
        _enforce_session_rate_limit(gw, ip_hash)
        if gw.settings.chat_access_mode == "required":
            await _enforce_access_code(request, gw, ip_hash, _record_access_code_attempt)
        return await _open_chat_session(gw, response)

    @app.post("/v1/chat/sessions/current:end", tags=["chat"])
    async def end_chat_session(
        request: Request,
        response: Response,
        gw: GatewayContainer = Depends(_get_container),  # noqa: B008
    ) -> dict[str, bool]:
        _enforce_csrf(request, gw)
        raw_cookie = request.cookies.get(SESSION_COOKIE_NAME)
        session_id = gw.cookie_signer.verify(raw_cookie)
        if session_id is not None:
            await gw.session_store.end(session_id, now=gw.clock.now())
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            secure=gw.settings.cookie_secure,
            samesite="lax",
        )
        return {"session_active": False}

    @app.get(
        "/v1/chat/sessions/current/history",
        response_model=ChatHistoryResponse,
        tags=["chat"],
    )
    async def get_chat_history(
        request: Request,
        gw: GatewayContainer = Depends(_get_container),  # noqa: B008
    ) -> ChatHistoryResponse:
        session_id, _ = await _require_active_session(request, gw, touch=False)
        return await gw.chat_service.get_history(session_id)

    @app.post("/v1/chat/sessions/current/messages", tags=["chat"])
    async def post_chat_message(
        request: Request,
        gw: GatewayContainer = Depends(_get_container),  # noqa: B008
    ) -> StreamingResponse:
        _enforce_csrf(request, gw)
        ip_hash = _client_ip_hash(request, gw)

        rl = gw.message_rate_limiter.check(ip_hash)
        if not rl.allowed:
            raise GatewayHttpError(
                status_code=429,
                code=ErrorCode.RATE_LIMITED,
                title="Too Many Requests",
                detail="Too many messages sent in a short time. Please wait a moment.",
                headers={"Retry-After": str(rl.retry_after_seconds)},
            )

        session_id, session_ref_hash = await _require_active_session(request, gw, touch=True)

        try:
            raw_body: Any = await request.json()
            parsed = _CHAT_MESSAGE_ADAPTER.validate_python(raw_body)
        except (ValueError, ValidationError) as exc:
            raise GatewayHttpError(
                status_code=422,
                code=ErrorCode.VALIDATION_ERROR,
                title="Validation Error",
                detail="Message payload must be {text} or {event, pending_action_id}.",
            ) from exc

        try:
            lease = await gw.chat_service.acquire_turn_lease(session_id)
        except TurnInProgressError as exc:
            raise GatewayHttpError(
                status_code=409,
                code=ErrorCode.TURN_IN_PROGRESS,
                title="Turn In Progress",
                detail="Another message is currently being processed for this session.",
            ) from exc

        turn_ctx = TurnRequestContext(
            session_id=session_id,
            session_ref_hash=session_ref_hash,
            client_ip_hash=ip_hash,
        )
        try:
            if isinstance(parsed, ChatActionEventInput):
                stream = gw.chat_service.stream_button_turn(
                    ctx=turn_ctx,
                    action=parsed,
                    lease=lease,
                )
            elif isinstance(parsed, ChatMessageTextInput):
                stream = gw.chat_service.stream_text_turn(
                    ctx=turn_ctx,
                    user_text=parsed.text,
                    lease=lease,
                )
            else:
                raise GatewayHttpError(
                    status_code=422,
                    code=ErrorCode.VALIDATION_ERROR,
                    title="Validation Error",
                    detail="Unsupported chat message payload.",
                )
            return StreamingResponse(
                stream,
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache, no-transform",
                    "X-Accel-Buffering": "no",
                },
            )
        except Exception:
            await gw.chat_service.release_turn_lease(lease)
            raise

    app.include_router(
        build_voice_router(
            VoiceConnectionHelpers(
                get_container=_get_container,
                request_origin=_request_origin,
                client_ip_hash=_client_ip_hash,
                require_active_session=_require_active_session,
            )
        )
    )

    # Same-origin static widget bundle and demo page serving (v1 direct Cloud Run)
    if settings.widget_dist_dir:
        dist_path = Path(settings.widget_dist_dir).resolve()
        if dist_path.is_dir():
            index_html = dist_path / "index.html"
            if index_html.is_file():

                @app.get("/", include_in_schema=False)
                async def widget_demo_index() -> FileResponse:
                    return FileResponse(index_html, media_type="text/html; charset=utf-8")

            app.mount(
                "/widget",
                StaticFiles(directory=str(dist_path), html=True),
                name="chat_widget",
            )

    return app
