"""Per-call LiveIngress holding turns during tools and fast-tracking emergencies (V3.1 §2)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Protocol

import structlog
from google.adk.live import (
    IngressEvent,
    LiveIngress,
    PartialTranscript,
    UserSpeechStarted,
    UserTurnFinished,
)
from google.genai import types

from riverbend_agent.policy.screening import ScreeningAction
from riverbend_agent.policy.voice_turns import VoiceTurnState
from riverbend_agent.voice.screening import VoiceTurnScreener

logger = structlog.get_logger(__name__)

_DONE = object()


class HeldTurnCallbacks(Protocol):
    """Pipeline callbacks invoked by HeldTurnIngress on STT lifecycle transitions."""

    def caller_is_speaking(self) -> bool:
        """Return True when the caller is currently mid-utterance."""
        ...

    def on_speech_started(self) -> None:
        """Called on a real UserSpeechStarted event from STT."""
        ...

    def on_partial_transcript(self) -> None:
        """Called on a PartialTranscript event from STT."""
        ...

    def on_turn_finished(self) -> None:
        """Called on a UserTurnFinished event from STT."""
        ...

    def on_turn_released(self) -> None:
        """Called just before releasing a UserTurnFinished downstream to CascadeLive."""
        ...

    def on_held_emergency(self) -> None:
        """Cut playback without starting resume timer when a held turn is an emergency."""
        ...

    def on_audio_consumed(self, byte_count: int) -> None:
        """Report PCM bytes drained from the audio stream into STT."""
        ...


async def _cancel_and_await(task: asyncio.Task[object] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


class HeldTurnIngress(LiveIngress):
    """Wraps STT for one call: forwards onsets/partials immediately, holds turns during tools.

    One task reads STT and another releases held turns, joined by queues, so speech onsets
    always pass through immediately (F10). Held turns are screened in the background with
    the call's ``VoiceTurnScreener`` so emergencies interrupt immediately (D8, F34).
    """

    def __init__(
        self,
        inner: LiveIngress,
        *,
        turn: VoiceTurnState,
        screener: VoiceTurnScreener,
        callbacks: HeldTurnCallbacks,
        call_id: str = "",
    ) -> None:
        self._inner = inner
        self._turn = turn
        self._screener = screener
        self._callbacks = callbacks
        self._call_id = call_id

        self._holding: bool = False
        self._closing: bool = False
        self._waiting: list[str] = []
        self._out: asyncio.Queue[object] | None = None
        self._hold_wake: asyncio.Event = asyncio.Event()
        self._stt_ended: bool = False
        self._stt_error_type: str | None = None

        self._reader_task: asyncio.Task[None] | None = None
        self._releaser_task: asyncio.Task[None] | None = None
        self._screen_task: asyncio.Task[None] | None = None
        self._active_stream: AsyncGenerator[IngressEvent] | None = None

    @property
    def stt_error_type(self) -> str | None:
        """Return the exception type name if the wrapped STT ingress failed, else None."""
        return self._stt_error_type

    def hold(self) -> None:
        """Start holding finished caller turns while a tool call and its reply are active."""
        self._holding = True

    def open(self) -> None:
        """Allow held turns to be released once the caller is no longer speaking."""
        self._holding = False
        if not self._closing:
            self._hold_wake.set()

    def set_closing(self, enabled: bool) -> None:
        """Suppress non-emergency onsets and hold all finished turns during closing (V3.2 §4)."""
        self._closing = enabled
        if not enabled and not self._holding:
            self._hold_wake.set()

    def notify_caller_stopped(self) -> None:
        """Wake the releaser when the caller stops speaking (e.g., resume wait expired)."""
        self._hold_wake.set()

    def has_waiting_turns(self) -> bool:
        """Return True if one or more finished caller turns are waiting in the hold queue."""
        return bool(self._waiting)

    def maybe_release(self) -> None:
        """Wake the releaser to flush waiting turns if open and caller is not speaking."""
        self._hold_wake.set()

    def _log_lifecycle(
        self,
        event_kind: str,
        *,
        error_type: str | None = None,
    ) -> None:
        logger.debug(
            "voice_stt_lifecycle",
            call_id=self._call_id,
            stt_event=event_kind,
            holding=self._holding,
            waiting_count=len(self._waiting),
            error_type=error_type,
        )

    def _cancel_background_screen(self) -> None:
        if self._screen_task is not None and not self._screen_task.done():
            self._screen_task.cancel()
        self._screen_task = None

    def _release_waiting_now(self, out: asyncio.Queue[object]) -> None:
        if not self._waiting:
            return
        self._cancel_background_screen()
        joined = " ".join(self._waiting)
        self._waiting.clear()
        self._turn.suspend_readback()
        self._callbacks.on_turn_released()
        self._log_lifecycle("turn_released")
        out.put_nowait(UserTurnFinished(text=joined))

    def _start_background_screen(self, out: asyncio.Queue[object]) -> None:
        self._cancel_background_screen()
        snapshot = " ".join(self._waiting)
        if not snapshot:
            return
        self._screen_task = asyncio.create_task(self._screen_waiting(snapshot, out))

    async def _screen_waiting(self, snapshot: str, out: asyncio.Queue[object]) -> None:
        result = await self._screener.screen(snapshot)
        if result.action != ScreeningAction.SHORT_CIRCUIT_EMERGENCY:
            return
        if not self._waiting or self._stt_ended:
            return
        joined = " ".join(self._waiting)
        self._waiting.clear()
        self._callbacks.on_held_emergency()
        self._turn.suspend_readback()
        self._callbacks.on_turn_released()
        self._log_lifecycle("emergency_released")
        out.put_nowait(UserSpeechStarted())
        out.put_nowait(UserTurnFinished(text=joined))

    def _handle_finished_turn(self, text: str, out: asyncio.Queue[object]) -> None:
        if self._closing:
            cleaned = text.strip()
            if not cleaned:
                return
            self._waiting.append(cleaned)
            self._log_lifecycle("turn_held_closing")
            self._start_background_screen(out)
            return
        self._callbacks.on_turn_finished()
        cleaned = text.strip()
        if not cleaned:
            return
        if self._holding:
            self._waiting.append(cleaned)
            self._log_lifecycle("turn_held")
            self._start_background_screen(out)
            self._hold_wake.set()
            return
        if self._waiting:
            self._waiting.append(cleaned)
            self._release_waiting_now(out)
            return
        self._callbacks.on_turn_released()
        self._log_lifecycle("turn_finished")
        out.put_nowait(UserTurnFinished(text=cleaned))

    async def _counted_audio(self, audio: AsyncIterator[types.Blob]) -> AsyncIterator[types.Blob]:
        async for blob in audio:
            self._callbacks.on_audio_consumed(len(blob.data or b""))
            yield blob

    async def _read_stt(
        self,
        audio: AsyncIterator[types.Blob],
        out: asyncio.Queue[object],
    ) -> None:
        stream = self._inner(self._counted_audio(audio))
        self._active_stream = stream
        try:
            async with contextlib.aclosing(stream) as events:
                async for event in events:
                    if isinstance(event, UserSpeechStarted):
                        if self._closing:
                            self._log_lifecycle("speech_started_closing_ignored")
                            continue
                        self._callbacks.on_speech_started()
                        self._log_lifecycle("speech_started")
                        out.put_nowait(event)
                    elif isinstance(event, PartialTranscript):
                        if not self._closing:
                            self._callbacks.on_partial_transcript()
                        out.put_nowait(event)
                    else:
                        self._handle_finished_turn(event.text, out)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._stt_ended = True
            self._stt_error_type = type(exc).__name__
            self._hold_wake.set()
            self._cancel_background_screen()
            self._log_lifecycle("stt_error", error_type=type(exc).__name__)
            out.put_nowait(exc)
            return
        finally:
            self._active_stream = None

        self._stt_ended = True
        self._hold_wake.set()
        self._cancel_background_screen()
        self._log_lifecycle("stt_closed")
        out.put_nowait(_DONE)

    async def _release_loop(self, out: asyncio.Queue[object]) -> None:
        while True:
            await self._hold_wake.wait()
            self._hold_wake.clear()
            if self._stt_ended:
                return
            if (
                not self._holding
                and not self._closing
                and self._waiting
                and not self._callbacks.caller_is_speaking()
            ):
                self._release_waiting_now(out)

    async def __call__(self, audio: AsyncIterator[types.Blob]) -> AsyncGenerator[IngressEvent]:
        """Run reader and releaser tasks, yielding onsets immediately and held turns safely."""
        out: asyncio.Queue[object] = asyncio.Queue()
        self._out = out
        self._stt_ended = False
        self._hold_wake.clear()

        self._reader_task = asyncio.create_task(self._read_stt(audio, out))
        self._releaser_task = asyncio.create_task(self._release_loop(out))
        try:
            while True:
                item = await out.get()
                if item is _DONE:
                    return
                if isinstance(item, Exception):
                    raise item
                if isinstance(item, (UserSpeechStarted, PartialTranscript, UserTurnFinished)):
                    yield item
        finally:
            await self._stop_tasks()

    async def _stop_tasks(self) -> None:
        self._stt_ended = True
        self._hold_wake.set()
        reader, self._reader_task = self._reader_task, None
        releaser, self._releaser_task = self._releaser_task, None
        screen, self._screen_task = self._screen_task, None
        stream, self._active_stream = self._active_stream, None

        for task in (screen, releaser, reader):
            await _cancel_and_await(task)
        if stream is not None:
            with contextlib.suppress(Exception):
                await stream.aclose()
        self._out = None

    async def aclose(self) -> None:
        """Stop reader, releaser, and screening tasks and close any active STT generator."""
        await self._stop_tasks()
