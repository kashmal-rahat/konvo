"""Per-call silence, time-warning, time-limit, and closing-playback timers (V3.2 §3-§4)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Protocol

from riverbend_agent.voice.events import EndReason

PLAYBACK_DONE_FALLBACK_SECONDS = 2.0
TIME_WARNING_LEAD_SECONDS = 60.0
TIME_WARNING_MIN_CALL_SECONDS = 120
MAX_TIME_LIMIT_OVERRUN_SECONDS = 30.0


class ClosingKind(StrEnum):
    """Reason a call entered its closing-phrase phase before request_end."""

    SILENCE = "silence"
    TIME_LIMIT = "time_limit"
    TURN_LIMIT = "turn_limit"


def end_reason_for_closing(kind: ClosingKind) -> EndReason:
    """Map a ClosingKind to its terminal EndReason."""
    if kind is ClosingKind.SILENCE:
        return EndReason.SILENCE
    if kind is ClosingKind.TIME_LIMIT:
        return EndReason.TIME_LIMIT
    return EndReason.TURN_LIMIT


class CallTimerCallbacks(Protocol):
    """Pipeline state queries and callbacks driven by CallTimers."""

    def is_tool_running(self) -> bool: ...

    def is_write_running(self) -> bool: ...

    def is_reply_in_flight(self) -> bool: ...

    def is_caller_speaking(self) -> bool: ...

    def has_unplayed_audio(self) -> bool: ...

    def estimated_playback_end_at(self) -> float: ...

    def on_silence_prompt(self) -> None: ...

    def on_silence_goodbye(self) -> None: ...

    def on_time_warning(self) -> None: ...

    def on_time_limit_wait(self) -> None: ...

    def on_time_limit_goodbye(self) -> None: ...

    def on_closing_complete(self, reason: EndReason) -> None: ...

    def on_hard_time_limit(self) -> None: ...


async def _cancel_and_await(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


class CallTimers:
    """Manages silence prompts, time warnings, max_seconds limit, and closing waits."""

    def __init__(
        self,
        *,
        callbacks: CallTimerCallbacks,
        max_seconds: int,
        silence_prompt_seconds: float,
        silence_end_seconds: float,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        playback_fallback_seconds: float = PLAYBACK_DONE_FALLBACK_SECONDS,
        max_overrun_seconds: float = MAX_TIME_LIMIT_OVERRUN_SECONDS,
    ) -> None:
        self._cb = callbacks
        self._max_seconds = max_seconds
        self._silence_prompt_seconds = silence_prompt_seconds
        self._silence_end_seconds = silence_end_seconds
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._playback_fallback_seconds = playback_fallback_seconds
        self._max_overrun_seconds = max_overrun_seconds

        self._started_at: float = monotonic_fn()
        self._stopped: bool = False
        self._silence_stage: int = 0
        self._closing_kind: ClosingKind | None = None
        self._closing_reply_id: int | None = None
        self._time_limit_waiting: bool = False

        self._silence_wake = asyncio.Event()
        self._time_wake = asyncio.Event()
        self._silence_task: asyncio.Task[None] | None = None
        self._time_task: asyncio.Task[None] | None = None
        self._hard_limit_task: asyncio.Task[None] | None = None
        self._closing_fallback_task: asyncio.Task[None] | None = None

    @property
    def closing_kind(self) -> ClosingKind | None:
        """Current closing phase, or None while the call is active."""
        return self._closing_kind

    @property
    def closing_reply_id(self) -> int | None:
        """Reply number whose playback ends the active closing phase, if known."""
        return self._closing_reply_id

    @property
    def is_closing(self) -> bool:
        """Return True while a closing phrase or turn-limit message is active."""
        return self._closing_kind is not None

    @property
    def is_time_limit_waiting(self) -> bool:
        """Return True when max_seconds passed and active work or audio is finishing."""
        return self._time_limit_waiting

    @property
    def is_time_limit_waiting_for_write(self) -> bool:
        """Test hook: alias for ``is_time_limit_waiting`` used by timer tests."""
        return self._time_limit_waiting

    def start(self) -> None:
        """Start the silence, time-limit, and +30 s hard-ceiling background tasks."""
        self._started_at = self._monotonic()
        self._stopped = False
        self._silence_task = asyncio.create_task(self._silence_loop())
        self._time_task = asyncio.create_task(self._time_limit_loop())
        self._hard_limit_task = asyncio.create_task(self._hard_limit_loop())

    def on_state_changed(self) -> None:
        """Notify timers that tool/reply/playback/speaking state changed."""
        if self._stopped:
            return
        self._silence_wake.set()
        self._time_wake.set()

    def on_speech_onset(self) -> None:
        """Reset silence stage to 0 on any speech onset and wake timers."""
        self._silence_stage = 0
        self.on_state_changed()

    def on_caller_activity(self) -> None:
        """Reset silence stage to 0 on caller speech/turn activity and wake timers."""
        self._silence_stage = 0
        self.on_state_changed()

    def enter_closing(
        self,
        kind: ClosingKind,
        *,
        reply_id: int | None,
        audio_end_at: float | None = None,
    ) -> None:
        """Enter closing mode for ``kind``, waiting for ``reply_id`` to finish playing."""
        if self._stopped:
            return
        self._cancel_closing_fallback()
        self._closing_kind = kind
        self._closing_reply_id = reply_id
        self._silence_wake.set()
        self._time_wake.set()
        if reply_id is None:
            self._cb.on_closing_complete(end_reason_for_closing(kind))
            return
        if audio_end_at is not None:
            self._arm_closing_fallback(reply_id=reply_id, audio_end_at=audio_end_at)

    def on_closing_reply_ended(self, reply_id: int, *, audio_end_at: float) -> None:
        """Arm the 2 s playback-done fallback once a closing agent reply emits ReplyEnd."""
        if self._stopped or self._closing_kind is None or self._closing_reply_id != reply_id:
            return
        self._arm_closing_fallback(reply_id=reply_id, audio_end_at=audio_end_at)

    def on_closing_reply_played(self, reply_id: int) -> None:
        """Finish closing immediately once playback_done arrives for the closing reply."""
        if self._stopped or self._closing_kind is None or self._closing_reply_id != reply_id:
            return
        kind = self._closing_kind
        self._cancel_closing_fallback()
        self._closing_reply_id = None
        self._cb.on_closing_complete(end_reason_for_closing(kind))

    def on_closing_emergency(self) -> ClosingKind | None:
        """Handle an emergency during a closing phrase (D8).

        Cancels the active closing fallback. For ``SILENCE`` closing, exits closing mode
        and resets silence stage to 0 so the call continues. For ``TIME_LIMIT`` and
        ``TURN_LIMIT``, keeps closing active while clearing the old reply id so the call
        ends once the emergency message has played.
        """
        previous = self._closing_kind
        if previous is None:
            return None
        self._cancel_closing_fallback()
        self._closing_reply_id = None
        if previous is ClosingKind.SILENCE:
            self._closing_kind = None
            self._silence_stage = 0
            self.on_state_changed()
        return previous

    async def stop(self) -> None:
        """Cancel and await all timer tasks so no background tasks remain."""
        self._stopped = True
        self._silence_wake.set()
        self._time_wake.set()
        tasks = (
            self._closing_fallback_task,
            self._silence_task,
            self._time_task,
            self._hard_limit_task,
        )
        self._closing_fallback_task = None
        self._silence_task = None
        self._time_task = None
        self._hard_limit_task = None
        for task in tasks:
            await _cancel_and_await(task)

    def _cancel_closing_fallback(self) -> None:
        task, self._closing_fallback_task = self._closing_fallback_task, None
        if task is not None and not task.done():
            task.cancel()

    def _arm_closing_fallback(self, *, reply_id: int, audio_end_at: float) -> None:
        self._cancel_closing_fallback()
        self._closing_fallback_task = asyncio.create_task(
            self._closing_fallback_wait(reply_id=reply_id, audio_end_at=audio_end_at)
        )

    async def _closing_fallback_wait(self, *, reply_id: int, audio_end_at: float) -> None:
        delay = max(0.0, (audio_end_at + self._playback_fallback_seconds) - self._monotonic())
        await self._sleep(delay)
        if self._stopped or self._closing_kind is None or self._closing_reply_id != reply_id:
            return
        kind = self._closing_kind
        self._closing_reply_id = None
        self._cb.on_closing_complete(end_reason_for_closing(kind))

    async def _wait_wake_or_sleep(self, wake: asyncio.Event, delay: float) -> bool:
        """Return True if ``wake`` fired before ``delay`` elapsed; False if delay completed."""
        if delay <= 0:
            return False

        async def _run_sleep() -> None:
            await self._sleep(delay)

        wake_task: asyncio.Task[bool] = asyncio.create_task(wake.wait())
        sleep_task: asyncio.Task[None] = asyncio.create_task(_run_sleep())
        try:
            done, pending = await asyncio.wait(
                {wake_task, sleep_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            return wake_task in done and sleep_task not in done
        except asyncio.CancelledError:
            for task in (wake_task, sleep_task):
                if not task.done():
                    task.cancel()
            for task in (wake_task, sleep_task):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            raise

    def _audio_fallback_remaining(self) -> float:
        if not self._cb.has_unplayed_audio():
            return 0.0
        fallback_at = self._cb.estimated_playback_end_at() + self._playback_fallback_seconds
        return max(0.0, fallback_at - self._monotonic())

    def _is_idle_for_silence(self) -> bool:
        return (
            self._closing_kind is None
            and not self._time_limit_waiting
            and not self._cb.is_tool_running()
            and not self._cb.is_reply_in_flight()
            and not self._cb.is_caller_speaking()
        )

    async def _silence_loop(self) -> None:
        while not self._stopped:
            self._silence_wake.clear()
            if not self._is_idle_for_silence():
                await self._silence_wake.wait()
                continue

            audio_wait = self._audio_fallback_remaining()
            if audio_wait > 0.0:
                await self._wait_wake_or_sleep(self._silence_wake, audio_wait)
                continue

            delay = (
                self._silence_prompt_seconds
                if self._silence_stage == 0
                else self._silence_end_seconds
            )
            woken = await self._wait_wake_or_sleep(self._silence_wake, delay)
            if woken or self._stopped or not self._is_idle_for_silence():
                continue

            if self._silence_stage == 0:
                self._silence_stage = 1
                self._cb.on_silence_prompt()
            else:
                self._silence_stage = 2
                self._cb.on_silence_goodbye()

    async def _run_time_warning_phase(self, limit_at: float) -> None:
        if self._max_seconds < TIME_WARNING_MIN_CALL_SECONDS:
            return
        warn_at = self._started_at + (self._max_seconds - TIME_WARNING_LEAD_SECONDS)
        wait_until_warn = warn_at - self._monotonic()
        if wait_until_warn > 0.0:
            await self._sleep(wait_until_warn)

        while not self._should_stop_time_loop():
            self._time_wake.clear()
            now = self._monotonic()
            if now >= limit_at:
                return
            remaining_to_limit = max(0.0, limit_at - now)
            if self._closing_kind is ClosingKind.SILENCE:
                await self._wait_wake_or_sleep(self._time_wake, remaining_to_limit)
                continue
            busy = (
                self._cb.is_caller_speaking()
                or self._cb.is_reply_in_flight()
                or self._cb.is_tool_running()
            )
            audio_wait = self._audio_fallback_remaining()
            if not busy and audio_wait <= 0.0:
                self._cb.on_time_warning()
                return
            step = min(remaining_to_limit, audio_wait) if not busy else remaining_to_limit
            await self._wait_wake_or_sleep(self._time_wake, step)

    async def _wait_for_active_turn(self) -> None:
        self._time_limit_waiting = True
        self._cb.on_time_limit_wait()
        try:
            while not self._should_stop_time_loop():
                self._time_wake.clear()
                busy = self._cb.is_write_running() or self._cb.is_reply_in_flight()
                audio_wait = self._audio_fallback_remaining()
                if not busy and audio_wait <= 0.0:
                    return
                if not busy:
                    await self._wait_wake_or_sleep(self._time_wake, audio_wait)
                else:
                    await self._time_wake.wait()
        finally:
            self._time_limit_waiting = False

    def _should_stop_time_loop(self) -> bool:
        return self._stopped or self._closing_kind in (
            ClosingKind.TIME_LIMIT,
            ClosingKind.TURN_LIMIT,
        )

    async def _time_limit_loop(self) -> None:
        limit_at = self._started_at + self._max_seconds
        await self._run_time_warning_phase(limit_at)
        if self._should_stop_time_loop():
            return

        remaining = limit_at - self._monotonic()
        if remaining > 0.0:
            await self._sleep(remaining)

        while not self._should_stop_time_loop() and self._closing_kind is ClosingKind.SILENCE:
            self._time_wake.clear()
            await self._time_wake.wait()
        if self._should_stop_time_loop():
            return

        if (
            self._cb.is_write_running()
            or self._cb.is_reply_in_flight()
            or self._audio_fallback_remaining() > 0.0
        ):
            await self._wait_for_active_turn()
        if self._should_stop_time_loop():
            return
        self._cb.on_time_limit_goodbye()

    async def _hard_limit_loop(self) -> None:
        hard_at = self._started_at + self._max_seconds + self._max_overrun_seconds
        delay = hard_at - self._monotonic()
        if delay > 0.0:
            await self._sleep(delay)
        if not self._stopped:
            self._cb.on_hard_time_limit()
