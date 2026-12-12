"""Voice HTTP config route and WebSocket call route behind VOICE_ENABLED (V4.2 §3)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

import structlog
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection

from conversation_gateway.http.errors import GatewayHttpError
from conversation_gateway.persistence.session_lock import SessionLease, TurnInProgressError
from conversation_gateway.persistence.voice_calls import VoiceLimitReached, VoiceLimits
from conversation_gateway.security.csrf import validate_origin
from conversation_gateway.voice.call_session import VoiceCallSession
from conversation_gateway.voice.protocol import (
    WS_CLOSE_POLICY,
    WS_CLOSE_RATE_LIMITED,
    WS_CLOSE_SESSION_EXPIRED,
    WS_CLOSE_TURN_IN_PROGRESS,
    WS_CLOSE_UNAVAILABLE,
    WS_CLOSE_VOICE_BUSY,
    WS_CLOSE_VOICE_LIMIT_REACHED,
    encode_error_message,
    encode_ready_message,
)
from conversation_gateway.voice.runtime import VoiceRuntime
from riverbend_agent.voice import (
    EndReason,
    VoiceCallContext,
    VoicePipeline,
    VoiceUnavailableError,
)

if TYPE_CHECKING:
    from conversation_gateway.http.dependencies import GatewayContainer

logger = structlog.get_logger(__name__)


class RequireActiveSessionFn(Protocol):
    """Protocol matching http/app.py's _require_active_session(connection, container, *, touch)."""

    async def __call__(
        self,
        connection: HTTPConnection,
        container: GatewayContainer,
        *,
        touch: bool,
    ) -> tuple[str, str]: ...


@dataclass(frozen=True, slots=True)
class VoiceConnectionHelpers:
    """Shared HTTPConnection helpers injected from http/app.py (zero duplication)."""

    get_container: Callable[[HTTPConnection], GatewayContainer]
    request_origin: Callable[[HTTPConnection], str | None]
    client_ip_hash: Callable[[HTTPConnection, GatewayContainer], str]
    require_active_session: RequireActiveSessionFn


@dataclass(slots=True)
class _ReservedCall:
    call_id: str
    session_id: str
    session_ref_hash: str
    ip_hash: str
    granted_seconds: int
    lease: SessionLease
    runtime: VoiceRuntime


async def _reject_accepted(
    websocket: WebSocket,
    *,
    close_code: int,
    error_code: str,
    message: str,
) -> None:
    """Send a §5.4 error JSON frame then close with the matching close code (F30)."""
    with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
        await websocket.send_text(json.dumps(encode_error_message(error_code, message)))
        await websocket.close(code=close_code)


async def _undo_reservation(
    gw: GatewayContainer,
    *,
    runtime: VoiceRuntime,
    lease: SessionLease | None,
    call_id: str | None,
) -> None:
    """Shielded rollback of partial setup steps, each independent of prior failures."""

    async def _do_undo() -> None:
        if call_id is not None:
            with contextlib.suppress(Exception):
                await gw.voice_call_store.finish(call_id, connected=False)
        if lease is not None:
            with contextlib.suppress(Exception):
                await gw.lock_store.release(lease)
        runtime.release_call_slot()

    task = asyncio.create_task(_do_undo())
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


def _build_voice_limits(gw: GatewayContainer) -> VoiceLimits:
    s = gw.settings
    return VoiceLimits(
        max_call_seconds=s.voice_max_call_seconds,
        calls_per_session=s.voice_max_calls_per_session_per_day,
        seconds_per_session=s.voice_max_minutes_per_session_per_day * 60,
        seconds_total=s.voice_max_minutes_per_day * 60,
    )


async def _authenticate_and_reserve(
    websocket: WebSocket,
    gw: GatewayContainer,
    helpers: VoiceConnectionHelpers,
) -> _ReservedCall | None:
    """Run acceptance steps 3-7; reject with error+close code and undo earlier steps on failure."""
    # Step 3: Check cookie and active session
    try:
        session_id, session_ref_hash = await helpers.require_active_session(
            websocket, gw, touch=True
        )
    except GatewayHttpError:
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_SESSION_EXPIRED,
            error_code="session_expired",
            message="Your chat session has expired. Please start a new chat.",
        )
        return None
    except Exception as exc:
        logger.warning("voice_session_check_failed", error_type=type(exc).__name__)
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_UNAVAILABLE,
            error_code="voice_unavailable",
            message="Voice isn't available right now. Please type instead.",
        )
        return None

    # Step 4: message_rate_limiter for client IP hash
    ip_hash = helpers.client_ip_hash(websocket, gw)
    if not gw.message_rate_limiter.check(ip_hash).allowed:
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_RATE_LIMITED,
            error_code="rate_limited",
            message="Too many attempts. Please wait a minute and try again.",
        )
        return None

    runtime = gw.voice_runtime
    if runtime is None:
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_UNAVAILABLE,
            error_code="voice_unavailable",
            message="Voice isn't available right now. Please type instead.",
        )
        return None

    # Step 5: Check and count open calls with no await between
    if not runtime.try_acquire_call_slot():
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_VOICE_BUSY,
            error_code="voice_busy",
            message="All voice lines are busy right now. Please type instead.",
        )
        return None

    return await _acquire_lease_and_reserve_usage(
        websocket=websocket,
        gw=gw,
        runtime=runtime,
        session_id=session_id,
        session_ref_hash=session_ref_hash,
        ip_hash=ip_hash,
    )


async def _acquire_lease_and_reserve_usage(
    *,
    websocket: WebSocket,
    gw: GatewayContainer,
    runtime: VoiceRuntime,
    session_id: str,
    session_ref_hash: str,
    ip_hash: str,
) -> _ReservedCall | None:
    """Run acceptance steps 6-7, undoing step 5 (and step 6) on any failure."""
    lease: SessionLease | None = None
    try:
        lease = await gw.lock_store.acquire(
            session_id,
            ttl_seconds=gw.settings.session_lock_ttl_seconds,
            retry_interval_seconds=gw.settings.session_lock_retry_seconds,
            wait_timeout_seconds=gw.settings.session_lock_wait_timeout_seconds,
        )
    except TurnInProgressError:
        await _undo_reservation(gw, runtime=runtime, lease=None, call_id=None)
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_TURN_IN_PROGRESS,
            error_code="turn_in_progress",
            message="Please wait for the current reply to finish, then try again.",
        )
        return None
    except Exception as exc:
        logger.warning("voice_lease_acquire_failed", error_type=type(exc).__name__)
        await _undo_reservation(gw, runtime=runtime, lease=None, call_id=None)
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_UNAVAILABLE,
            error_code="voice_unavailable",
            message="Voice isn't available right now. Please type instead.",
        )
        return None
    except BaseException:
        await _undo_reservation(gw, runtime=runtime, lease=None, call_id=None)
        raise

    call_id = f"voice-{uuid4().hex}"
    try:
        granted_seconds = await gw.voice_call_store.reserve(
            call_id=call_id,
            session_id=session_id,
            limits=_build_voice_limits(gw),
        )
    except VoiceLimitReached:
        await _undo_reservation(gw, runtime=runtime, lease=lease, call_id=None)
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_VOICE_LIMIT_REACHED,
            error_code="voice_limit_reached",
            message="Today's voice limit has been reached. Please type instead.",
        )
        return None
    except Exception as exc:
        logger.warning("voice_call_reserve_failed", error_type=type(exc).__name__)
        await _undo_reservation(gw, runtime=runtime, lease=lease, call_id=None)
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_UNAVAILABLE,
            error_code="voice_unavailable",
            message="Voice isn't available right now. Please type instead.",
        )
        return None
    except BaseException:
        await _undo_reservation(gw, runtime=runtime, lease=lease, call_id=None)
        raise

    return _ReservedCall(
        call_id=call_id,
        session_id=session_id,
        session_ref_hash=session_ref_hash,
        ip_hash=ip_hash,
        granted_seconds=granted_seconds,
        lease=lease,
        runtime=runtime,
    )


async def _start_pipeline(
    websocket: WebSocket,
    gw: GatewayContainer,
    reserved: _ReservedCall,
) -> VoicePipeline | None:
    """Run acceptance step 8 (start_call within 15 s) and step 9 (send ready)."""
    call_ctx = VoiceCallContext(
        user_id=reserved.session_id,
        call_id=reserved.call_id,
        client_ip_hash=reserved.ip_hash,
        session_ref_hash=reserved.session_ref_hash,
        max_seconds=reserved.granted_seconds,
    )
    try:
        async with asyncio.timeout(reserved.runtime.timing.start_call_timeout_seconds):
            pipeline = await reserved.runtime.factory.start_call(call_ctx)
    except (VoiceUnavailableError, TimeoutError, Exception) as exc:
        logger.warning(
            "voice_start_call_failed",
            call_id=reserved.call_id,
            session_ref_hash=reserved.session_ref_hash,
            error_type=type(exc).__name__,
        )
        await _undo_reservation(
            gw,
            runtime=reserved.runtime,
            lease=reserved.lease,
            call_id=reserved.call_id,
        )
        await _reject_accepted(
            websocket,
            close_code=WS_CLOSE_UNAVAILABLE,
            error_code="voice_unavailable",
            message="Voice isn't available right now. Please type instead.",
        )
        return None
    except BaseException:
        await _undo_reservation(
            gw,
            runtime=reserved.runtime,
            lease=reserved.lease,
            call_id=reserved.call_id,
        )
        raise

    # Step 9: Send ready
    try:
        async with asyncio.timeout(reserved.runtime.timing.send_timeout_seconds):
            await websocket.send_text(json.dumps(encode_ready_message(reserved.granted_seconds)))
    except (WebSocketDisconnect, RuntimeError, OSError, TimeoutError):
        pipeline.request_end(EndReason.DISCONNECTED)
        with contextlib.suppress(TimeoutError, Exception):
            async with asyncio.timeout(reserved.runtime.timing.end_drain_timeout_seconds):
                async for _ in pipeline.events():
                    pass
        await _undo_reservation(
            gw,
            runtime=reserved.runtime,
            lease=reserved.lease,
            call_id=reserved.call_id,
        )
        return None

    return pipeline


def build_voice_router(helpers: VoiceConnectionHelpers) -> APIRouter:
    """Build the FastAPI router exposing /v1/voice/config and /v1/chat/sessions/current/voice."""
    router = APIRouter(tags=["voice"])

    @router.get("/v1/voice/config")
    async def get_voice_config(
        gw: Any = Depends(helpers.get_container),  # noqa: ANN401, B008
    ) -> JSONResponse:
        container: GatewayContainer = gw
        return JSONResponse(
            status_code=200,
            content={"enabled": container.settings.voice_enabled},
            headers={"Cache-Control": "no-store"},
        )

    @router.websocket("/v1/chat/sessions/current/voice")
    async def voice_call_websocket(
        websocket: WebSocket,
        gw: Any = Depends(helpers.get_container),  # noqa: ANN401, B008
    ) -> None:
        container: GatewayContainer = gw
        # Step 1: Voice enabled -> close before accepting
        if not container.settings.voice_enabled:
            await websocket.close(code=WS_CLOSE_POLICY)
            return

        # Step 2: Origin check (ws->http, wss->https, X-Forwarded-Proto) -> close before accept
        origin = websocket.headers.get("Origin")
        if not validate_origin(
            origin=origin,
            request_origin=helpers.request_origin(websocket),
            allowed_origins=container.settings.cors_allowed_origins,
        ):
            await websocket.close(code=WS_CLOSE_POLICY)
            return

        # Step 3a: Accept socket so patient-facing refusals carry an error frame + close code
        await websocket.accept()

        reserved = await _authenticate_and_reserve(websocket, container, helpers)
        if reserved is None:
            return

        pipeline = await _start_pipeline(websocket, container, reserved)
        if pipeline is None:
            return

        session = VoiceCallSession(
            websocket=websocket,
            pipeline=pipeline,
            runtime=reserved.runtime,
            call_id=reserved.call_id,
            session_id=reserved.session_id,
            session_ref_hash=reserved.session_ref_hash,
            lease=reserved.lease,
            lock_store=container.lock_store,
            session_store=container.session_store,
            voice_call_store=container.voice_call_store,
            clock=container.clock,
            idle_timeout_seconds=container.settings.idle_timeout_seconds,
            lease_ttl_seconds=container.settings.session_lock_ttl_seconds,
        )
        await session.run()

    return router
