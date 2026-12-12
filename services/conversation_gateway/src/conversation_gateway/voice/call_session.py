"""Active WebSocket voice call session: receive, send, heartbeat, drain, and cleanup (V4.2 §4-5)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Mapping
from typing import Any

import structlog
from fastapi import WebSocket, WebSocketDisconnect

from conversation_gateway.persistence.session_lock import SessionLease, SessionLockStore
from conversation_gateway.persistence.session_store import ChatSessionStore
from conversation_gateway.persistence.voice_calls import VoiceCallStore
from conversation_gateway.voice.protocol import (
    WS_CLOSE_INVALID_MESSAGE,
    WS_CLOSE_NORMAL,
    WS_CLOSE_SERVICE_RESTART,
    WS_CLOSE_SESSION_EXPIRED,
    WS_CLOSE_UNAVAILABLE,
    AudioRateLimiter,
    EndMessage,
    LatencyMessage,
    PlaybackDoneMessage,
    VoiceProtocolError,
    encode_error_message,
    encode_voice_event,
    is_loggable_latency_ms,
    parse_client_message,
    validate_audio_frame,
)
from conversation_gateway.voice.runtime import VoiceRuntime
from riverbend_agent.clock import Clock
from riverbend_agent.voice import CallEnded, CallEnding, EndReason, VoiceEvent, VoicePipeline

logger = structlog.get_logger(__name__)

_OK_END_REASONS = frozenset(
    {
        EndReason.CALLER_ENDED,
        EndReason.SILENCE,
        EndReason.TIME_LIMIT,
        EndReason.TURN_LIMIT,
        EndReason.SESSION_ENDED,
    }
)


def _classify_call_result(
    final_reason: EndReason | None,
    *,
    protocol_error: bool,
) -> str:
    """Start at 'error'; map normal ends to 'ok' and disconnects out of failures."""
    if protocol_error or final_reason is None:
        return "error"
    if final_reason in _OK_END_REASONS:
        return "ok"
    if final_reason is EndReason.DISCONNECTED:
        return "disconnected"
    if final_reason is EndReason.SLOW_CLIENT:
        return "slow_client"
    return "error"


def _close_outcome_for_call(
    final_reason: EndReason | None,
    *,
    protocol_error: bool,
    shutdown_requested: bool = False,
) -> tuple[int, tuple[str, str] | None]:
    """Select final WebSocket close code and optional error payload."""
    if protocol_error:
        return WS_CLOSE_INVALID_MESSAGE, (
            "invalid_message",
            "Invalid voice message received.",
        )
    if final_reason is EndReason.SESSION_ENDED:
        return WS_CLOSE_SESSION_EXPIRED, (
            "session_expired",
            "Your chat session has ended. Please start a new chat.",
        )
    if final_reason in (None, EndReason.ERROR, EndReason.LEASE_LOST):
        return WS_CLOSE_UNAVAILABLE, (
            "voice_unavailable",
            "Voice isn't available right now. Please type instead.",
        )
    if shutdown_requested:
        return WS_CLOSE_SERVICE_RESTART, None
    return WS_CLOSE_NORMAL, None


async def _cancel_task(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


class VoiceCallSession:
    """Runs one accepted voice WebSocket call across receive, send, and heartbeat tasks."""

    def __init__(
        self,
        *,
        websocket: WebSocket,
        pipeline: VoicePipeline,
        runtime: VoiceRuntime,
        call_id: str,
        session_id: str,
        session_ref_hash: str,
        lease: SessionLease,
        lock_store: SessionLockStore,
        session_store: ChatSessionStore,
        voice_call_store: VoiceCallStore,
        clock: Clock,
        idle_timeout_seconds: int,
        lease_ttl_seconds: float,
    ) -> None:
        self._ws = websocket
        self._pipeline = pipeline
        self._runtime = runtime
        self._call_id = call_id
        self._session_id = session_id
        self._session_ref_hash = session_ref_hash
        self._lease = lease
        self._lock_store = lock_store
        self._session_store = session_store
        self._voice_call_store = voice_call_store
        self._clock = clock
        self._idle_timeout_seconds = idle_timeout_seconds
        self._lease_ttl_seconds = lease_ttl_seconds

        timing = runtime.timing
        self._monotonic = timing.monotonic_fn
        self._send_timeout_seconds = timing.send_timeout_seconds
        self._heartbeat_interval_seconds = timing.heartbeat_interval_seconds
        self._end_drain_timeout_seconds = timing.end_drain_timeout_seconds

        self._audio_limiter = AudioRateLimiter(monotonic_fn=self._monotonic)
        self._started_at = self._monotonic()
        self._last_lease_renewed_at = self._started_at

        self._socket_writable: bool = True
        self._slow_client: bool = False
        self._protocol_error: bool = False
        self._shutdown_requested: bool = False
        self._end_requested = asyncio.Event()
        self._end_triggered_at: float | None = None
        self._final_reason: EndReason | None = None
        self._finished_event = asyncio.Event()

    def request_shutdown(self) -> None:
        """Initiate graceful non-error shutdown safety net on gateway lifespan teardown."""
        self._shutdown_requested = True
        self._trigger_end(EndReason.DISCONNECTED)

    async def wait_finished(self) -> None:
        """Wait until the session has finished draining and releasing resources."""
        await self._finished_event.wait()

    def _trigger_end(self, reason: EndReason) -> None:
        if self._end_triggered_at is None:
            self._end_triggered_at = self._monotonic()
            self._end_requested.set()
        self._pipeline.request_end(reason)

    async def run(self) -> None:
        """Coordinate receive, send, and heartbeat tasks until end, then run shielded cleanup."""
        result = "error"
        self._runtime.register_session(self)
        recv_task = asyncio.create_task(self._receive_loop())
        send_task = asyncio.create_task(self._send_loop())
        hb_task = asyncio.create_task(self._heartbeat_loop())
        try:
            await send_task
            result = _classify_call_result(
                self._final_reason,
                protocol_error=self._protocol_error,
            )
            await self._close_socket()
        except asyncio.CancelledError:
            self._trigger_end(EndReason.ERROR)
            raise
        except Exception as exc:
            logger.warning(
                "voice_call_session_error",
                call_id=self._call_id,
                session_ref_hash=self._session_ref_hash,
                error_type=type(exc).__name__,
            )
            self._trigger_end(EndReason.ERROR)
            await self._close_socket()
        finally:
            await _cancel_task(recv_task)
            await _cancel_task(hb_task)
            if not send_task.done():
                await _cancel_task(send_task)
            await self._run_shielded_cleanup()
            logger.info(
                "voice_call_result",
                call_id=self._call_id,
                session_ref_hash=self._session_ref_hash,
                result=result,
                reason=(
                    self._final_reason.value
                    if self._final_reason is not None
                    else EndReason.ERROR.value
                ),
                duration_ms=round(max(0.0, (self._monotonic() - self._started_at) * 1000.0), 1),
            )
            self._runtime.unregister_session(self)
            self._finished_event.set()

    # --- Receive task -----------------------------------------------------------------------

    async def _receive_loop(self) -> None:
        try:
            while True:
                raw = await self._ws.receive()
                msg_type = raw.get("type")
                if msg_type == "websocket.disconnect":
                    self._socket_writable = False
                    self._trigger_end(EndReason.DISCONNECTED)
                    return
                if msg_type != "websocket.receive":
                    continue
                should_stop = self._handle_incoming_frame(raw)
                if should_stop:
                    return
        except WebSocketDisconnect:
            self._socket_writable = False
            self._trigger_end(EndReason.DISCONNECTED)
        except RuntimeError:
            self._socket_writable = False
            self._trigger_end(EndReason.DISCONNECTED)

    def _handle_incoming_frame(self, raw: Mapping[str, Any]) -> bool:
        """Process one WebSocket receive dict; return True to stop reading further frames."""
        raw_bytes = raw.get("bytes")
        raw_text = raw.get("text")
        try:
            if raw_bytes is not None:
                pcm = validate_audio_frame(raw_bytes)
                if not self._audio_limiter.allow(len(pcm)):
                    msg = "Upstream audio rate exceeded limit."
                    raise VoiceProtocolError(msg)
                if not self._end_requested.is_set():
                    self._pipeline.send_audio(pcm)
                return False
            if raw_text is not None:
                parsed = parse_client_message(raw_text)
                return self._dispatch_client_message(parsed)
        except VoiceProtocolError:
            self._protocol_error = True
            self._trigger_end(EndReason.ERROR)
            return True
        return False

    def _dispatch_client_message(
        self, msg: PlaybackDoneMessage | LatencyMessage | EndMessage
    ) -> bool:
        if isinstance(msg, PlaybackDoneMessage):
            self._pipeline.playback_done(msg.reply_id)
            return False
        if isinstance(msg, LatencyMessage):
            if is_loggable_latency_ms(msg.ms):
                logger.info(
                    "voice_client_latency",
                    call_id=self._call_id,
                    session_ref_hash=self._session_ref_hash,
                    reply_id=msg.reply_id,
                    ms=msg.ms,
                )
            return False
        self._trigger_end(EndReason.CALLER_ENDED)
        return True

    # --- Send task --------------------------------------------------------------------------

    async def _send_loop(self) -> None:
        events_iter = aiter(self._pipeline.events())
        async with contextlib.aclosing(events_iter):  # type: ignore[type-var]
            while True:
                event = await self._next_event_with_drain_budget(events_iter)
                if event is None:
                    return
                if isinstance(event, CallEnded):
                    self._final_reason = event.reason
                    return
                if isinstance(event, CallEnding) and self._end_triggered_at is None:
                    self._end_triggered_at = self._monotonic()
                    self._end_requested.set()
                await self._forward_event(event)

    async def _next_event_with_drain_budget(
        self,
        events_iter: Any,  # noqa: ANN401
    ) -> VoiceEvent | None:
        next_task: asyncio.Task[VoiceEvent] = asyncio.create_task(anext(events_iter))
        try:
            while not next_task.done():
                if self._end_triggered_at is None:
                    end_wait = asyncio.create_task(self._end_requested.wait())
                    done, _ = await asyncio.wait(
                        {next_task, end_wait},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if end_wait not in done:
                        await _cancel_task(end_wait)
                    continue

                remaining = (
                    self._end_triggered_at + self._end_drain_timeout_seconds - self._monotonic()
                )
                if remaining <= 0.0:
                    await _cancel_task(next_task)
                    return None
                done, _ = await asyncio.wait({next_task}, timeout=remaining)
                if not done:
                    await _cancel_task(next_task)
                    return None

            return next_task.result()
        except StopAsyncIteration:
            return None
        except asyncio.CancelledError:
            await _cancel_task(next_task)
            raise

    async def _forward_event(self, event: VoiceEvent) -> None:
        if not self._socket_writable or self._slow_client:
            return
        encoded = encode_voice_event(event)
        if encoded is None:
            return
        try:
            async with asyncio.timeout(self._send_timeout_seconds):
                if isinstance(encoded, bytes):
                    await self._ws.send_bytes(encoded)
                else:
                    await self._ws.send_text(json.dumps(encoded))
        except TimeoutError:
            self._slow_client = True
            self._socket_writable = False
            self._trigger_end(EndReason.SLOW_CLIENT)
        except (WebSocketDisconnect, RuntimeError, OSError):
            self._socket_writable = False
            self._trigger_end(EndReason.DISCONNECTED)

    # --- Heartbeat task ---------------------------------------------------------------------

    async def _heartbeat_loop(self) -> None:
        while not self._end_requested.is_set():
            try:
                await asyncio.wait_for(
                    self._end_requested.wait(),
                    timeout=self._heartbeat_interval_seconds,
                )
                return
            except TimeoutError:
                pass
            if not await self._run_heartbeat_once():
                return

    async def _run_heartbeat_once(self) -> bool:
        """Run one heartbeat beat; return False when the call must terminate."""
        if not await self._renew_lease_step():
            return False
        await self._usage_heartbeat_step()
        return await self._check_session_active_step()

    async def _renew_lease_step(self) -> bool:
        try:
            renewed = await self._lock_store.renew(
                self._lease,
                ttl_seconds=self._lease_ttl_seconds,
            )
        except Exception as exc:
            logger.warning(
                "voice_heartbeat_db_error",
                call_id=self._call_id,
                session_ref_hash=self._session_ref_hash,
                step="renew_lease",
                error_type=type(exc).__name__,
            )
            elapsed = self._monotonic() - self._last_lease_renewed_at
            if elapsed + self._heartbeat_interval_seconds >= self._lease_ttl_seconds:
                self._trigger_end(EndReason.LEASE_LOST)
                return False
            return True

        if renewed is None:
            self._trigger_end(EndReason.LEASE_LOST)
            return False
        self._lease = renewed
        self._last_lease_renewed_at = self._monotonic()
        return True

    async def _usage_heartbeat_step(self) -> None:
        try:
            await self._voice_call_store.heartbeat(self._call_id)
        except Exception as exc:
            logger.warning(
                "voice_heartbeat_db_error",
                call_id=self._call_id,
                session_ref_hash=self._session_ref_hash,
                step="voice_call_heartbeat",
                error_type=type(exc).__name__,
            )

    async def _check_session_active_step(self) -> bool:
        try:
            now = self._clock.now()
            record = await self._session_store.get(self._session_id)
            if record is None or not record.is_active(
                now=now,
                idle_timeout_seconds=self._idle_timeout_seconds,
            ):
                self._trigger_end(EndReason.SESSION_ENDED)
                return False
            await self._session_store.touch(self._session_id, now=now)
            return True
        except Exception as exc:
            logger.warning(
                "voice_heartbeat_db_error",
                call_id=self._call_id,
                session_ref_hash=self._session_ref_hash,
                step="session_touch",
                error_type=type(exc).__name__,
            )
            return True

    # --- Socket close & shielded cleanup ----------------------------------------------------

    async def _close_socket(self) -> None:
        if not self._socket_writable:
            return
        self._socket_writable = False
        close_code, error_info = _close_outcome_for_call(
            self._final_reason,
            protocol_error=self._protocol_error,
            shutdown_requested=self._shutdown_requested,
        )
        with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError, TimeoutError):
            async with asyncio.timeout(self._send_timeout_seconds):
                if error_info is not None:
                    err_code, err_msg = error_info
                    await self._ws.send_text(json.dumps(encode_error_message(err_code, err_msg)))
                await self._ws.close(code=close_code)

    async def _run_shielded_cleanup(self) -> None:
        cleanup_task = asyncio.create_task(self._cleanup_resources())
        cancelled = False
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def _cleanup_resources(self) -> None:
        try:
            await self._voice_call_store.finish(self._call_id, connected=True)
        except Exception as exc:
            logger.warning(
                "voice_cleanup_step_failed",
                call_id=self._call_id,
                session_ref_hash=self._session_ref_hash,
                step="finish",
                error_type=type(exc).__name__,
            )
        try:
            await self._lock_store.release(self._lease)
        except Exception as exc:
            logger.warning(
                "voice_cleanup_step_failed",
                call_id=self._call_id,
                session_ref_hash=self._session_ref_hash,
                step="release_lease",
                error_type=type(exc).__name__,
            )
        self._runtime.release_call_slot()
