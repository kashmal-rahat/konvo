"""Per-call CascadeLive voice pipeline: event translation, barge-in, resume, and teardown (V3.1)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any

import structlog
from google.adk.agents import RunConfig
from google.adk.events import Event
from google.adk.live import LiveEgress, LiveIngress, LiveRequest, LiveRequestQueue
from google.adk.runners import Runner
from google.genai import types

from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.outcomes import build_outcome_payload
from riverbend_agent.policy.voice_turns import VoiceTurnState
from riverbend_agent.resilience import (
    CapturedCommitOutcome,
    capture_answering_model,
    capture_reconciled_commit,
)
from riverbend_agent.state import build_temp_request_context_delta, get_pending_action
from riverbend_agent.voice.call_timers import (
    MAX_TIME_LIMIT_OVERRUN_SECONDS,
    PLAYBACK_DONE_FALLBACK_SECONDS,
    CallTimers,
    ClosingKind,
    end_reason_for_closing,
)
from riverbend_agent.voice.events import (
    AgentCaption,
    AudioOut,
    CallEnded,
    CallEnding,
    CallerCaption,
    ClearAudio,
    EndReason,
    Outcome,
    Proposal,
    ReplyEnd,
    StateChanged,
    VoiceCallContext,
    VoiceCallState,
    VoiceEvent,
)
from riverbend_agent.voice.held_turns import HeldTurnIngress
from riverbend_agent.voice.latency import TurnLatencyTracker
from riverbend_agent.voice.phrase_bank import CachedPhrase, PhraseBank
from riverbend_agent.voice.phrases import PhraseKey, filler_key_for_tool
from riverbend_agent.voice.screening import VoiceTurnScreener
from riverbend_agent.voice.tagged_speech import ReplyCounter, TaggedEgress, parse_audio_mime
from riverbend_contracts import PendingActionType

logger = structlog.get_logger(__name__)

DEFAULT_END_DRAIN_TIMEOUT_SECONDS = 12.0
# 10 seconds of 16 kHz PCM16LE mono (32,000 bytes/s).
MAX_QUEUED_AUDIO_BYTES = 16_000 * 2 * 10
_INPUT_AUDIO_MIME = "audio/pcm;rate=16000"
_CASCADE_TURN_FAILED_CODE = "CASCADE_TURN_FAILED"
_BYTES_PER_SAMPLE = 2
_EVENTS_DONE = object()


class _VoiceEventQueue:
    """Async FIFO event queue supporting in-place removal of queued audio on barge-in."""

    def __init__(self) -> None:
        self._items: deque[object] = deque()
        self._has_item = asyncio.Event()

    def put(self, item: object) -> None:
        self._items.append(item)
        self._has_item.set()

    def drop_audio_and_clear(self, cut_up_to: int) -> None:
        kept: deque[object] = deque()
        for item in self._items:
            if isinstance(item, (AudioOut, ReplyEnd)) and item.reply_id <= cut_up_to:
                continue
            kept.append(item)
        kept.append(ClearAudio())
        self._items = kept
        self._has_item.set()

    async def get(self) -> object:
        while not self._items:
            self._has_item.clear()
            await self._has_item.wait()
        item = self._items.popleft()
        if not self._items:
            self._has_item.clear()
        return item


def _remove_open_call(
    open_calls: list[tuple[str | None, str]],
    call_id: str | None,
    name: str,
) -> None:
    for idx, (open_id, open_name) in enumerate(open_calls):
        if call_id is not None and open_id is not None:
            if open_id == call_id:
                open_calls.pop(idx)
                return
        elif open_name == name:
            open_calls.pop(idx)
            return


class CascadeVoicePipeline:
    """Runs one voice call over ADK Runner.run_live with held turns, barge-in, and safe teardown."""

    def __init__(
        self,
        *,
        call: VoiceCallContext,
        settings: AgentSettings,
        turn: VoiceTurnState,
        screener: VoiceTurnScreener,
        stt: LiveIngress,
        tts: LiveEgress,
        phrase_bank: PhraseBank | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        end_drain_timeout_seconds: float = DEFAULT_END_DRAIN_TIMEOUT_SECONDS,
        playback_fallback_seconds: float = PLAYBACK_DONE_FALLBACK_SECONDS,
        max_overrun_seconds: float = MAX_TIME_LIMIT_OVERRUN_SECONDS,
    ) -> None:
        self._call = call
        self._settings = settings
        self._turn = turn
        self._screener = screener
        self._phrase_bank = phrase_bank
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._end_drain_timeout_seconds = end_drain_timeout_seconds
        self._started_at = monotonic_fn()

        self._counter = ReplyCounter()
        self._ingress = HeldTurnIngress(
            stt,
            turn=turn,
            screener=screener,
            callbacks=self,
            call_id=call.call_id,
        )
        self._egress = TaggedEgress(
            tts, counter=self._counter, cached_audio=self._cached_reply_audio
        )
        self._live_queue = LiveRequestQueue()
        self._out = _VoiceEventQueue()
        self._timers = CallTimers(
            callbacks=self,
            max_seconds=call.max_seconds,
            silence_prompt_seconds=settings.voice_silence_prompt_seconds,
            silence_end_seconds=settings.voice_silence_end_seconds,
            monotonic_fn=monotonic_fn,
            sleep_fn=sleep_fn,
            playback_fallback_seconds=playback_fallback_seconds,
            max_overrun_seconds=max_overrun_seconds,
        )
        self._latency = TurnLatencyTracker(call_id=call.call_id, monotonic_fn=monotonic_fn)

        self._init_runtime_state()

    def _init_runtime_state(self) -> None:
        self._state: VoiceCallState = VoiceCallState.LISTENING
        self._speaking_active: bool = False
        self._last_speech_activity_at: float | None = None

        self._reply_in_flight: bool = False
        self._latest_audio_reply_id: int = 0
        self._cut_up_to: int = 0
        self._unplayed_replies: set[int] = set()
        self._ended_replies: set[int] = set()
        self._phrase_replies: set[int] = set()
        self._estimated_playback_end_at: float = 0.0
        self._reply_audio_end_at: dict[int, float] = {}

        self._open_tool_calls: list[tuple[str | None, str]] = []
        self._last_pending_action_type: PendingActionType = PendingActionType.BOOK
        self._commit_outcome_sent: bool = False
        self._captured_commits: list[CapturedCommitOutcome] = []
        self._answering_models: list[str] = []

        self._last_filler_text: str | None = None
        self._filler_played_this_turn: bool = False
        self._slow_played_this_turn: bool = False
        self._agent_spoke_this_turn: bool = False
        self._awaiting_emergency_reply: bool = False
        self._resume_should_send_marker: bool = False

        self._pending_audio_bytes: int = 0
        self._dropped_audio_frames: int = 0

        self._end_reason: EndReason | None = None
        self._ending: bool = False
        self._shutdown_started: bool = False
        self._error_type: str | None = None

        self._resume_timer: asyncio.Task[None] | None = None
        self._run_live_task: asyncio.Task[None] | None = None
        self._shutdown_task: asyncio.Task[None] | None = None

    @property
    def ingress(self) -> HeldTurnIngress:
        """Per-call HeldTurnIngress wrapping the shared STT adapter."""
        return self._ingress

    @property
    def egress(self) -> TaggedEgress:
        """Per-call TaggedEgress wrapping the shared TTS adapter."""
        return self._egress

    @property
    def turn(self) -> VoiceTurnState:
        """Per-call VoiceTurnState tracking turns, readbacks, and unheard outcomes."""
        return self._turn

    def start(self, runner: Runner) -> None:
        """Seed per-call temp request hashes, start run_live + call timers, and play greeting."""
        self._live_queue.send(
            LiveRequest(
                state_delta=build_temp_request_context_delta(
                    client_ip_hash=self._call.client_ip_hash,
                    session_ref_hash=self._call.session_ref_hash,
                )
            )
        )
        self._run_live_task = asyncio.create_task(self._consume_run_live(runner))
        self._timers.start()
        if self._phrase_bank is not None:
            greeting = self._phrase_bank.get(PhraseKey.GREETING)
            if greeting is not None:
                self._play_phrase(greeting)

    # --- VoicePipeline public API -----------------------------------------------------------

    async def events(self) -> AsyncIterator[VoiceEvent]:
        """Yield call events until CallEnded, then wait for all teardown tasks to finish."""
        while True:
            item = await self._out.get()
            if item is _EVENTS_DONE:
                break
            yield item  # type: ignore[misc]
        if self._shutdown_task is not None:
            await self._shutdown_task
        if self._run_live_task is not None and self._run_live_task is not asyncio.current_task():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._run_live_task

    def send_audio(self, pcm: bytes) -> None:
        """Forward 16 kHz PCM16LE mono frames; drop once 10 s of audio is already waiting."""
        if self._ending or not pcm:
            return
        if self._pending_audio_bytes + len(pcm) > MAX_QUEUED_AUDIO_BYTES:
            self._dropped_audio_frames += 1
            if self._dropped_audio_frames == 1 or self._dropped_audio_frames % 50 == 0:
                logger.warning(
                    "voice_audio_dropped",
                    call_id=self._call.call_id,
                    dropped_audio_frames=self._dropped_audio_frames,
                )
            return
        self._pending_audio_bytes += len(pcm)
        self._live_queue.send_realtime(types.Blob(data=pcm, mime_type=_INPUT_AUDIO_MIME))

    def playback_done(self, reply_id: int) -> None:
        """Mark reply_id as played only if ReplyEnd was sent and the reply was not cut."""
        if reply_id <= self._cut_up_to or reply_id not in self._ended_replies:
            return
        self._ended_replies.discard(reply_id)
        self._unplayed_replies.discard(reply_id)
        self._reply_audio_end_at.pop(reply_id, None)
        self._turn.mark_played(reply_id)
        self._timers.on_closing_reply_played(reply_id)
        if not self._ending and not self._unplayed_replies:
            self._restore_idle_or_busy_state()
        self._timers.on_state_changed()

    def request_end(self, reason: EndReason) -> None:
        """Gracefully end the call (idempotent; first reason wins)."""
        if self._end_reason is not None:
            return
        self._end_reason = reason
        self._ending = True
        self._shutdown_started = True
        self._emit(CallEnding(reason=reason))
        self._cancel_resume_timer()
        self._close_live_queue()
        self._shutdown_task = asyncio.create_task(self._drain_and_finalize(reason))

    def _close_live_queue(self) -> None:
        if not self._live_queue.closed:
            self._live_queue.close()

    # --- VoiceTurnHooks implementation ------------------------------------------------------

    def current_reply_id(self) -> int:
        """Return the active agent reply number (never a cached phrase number)."""
        return self._counter.current_reply_id

    def caller_is_speaking(self) -> bool:
        """True if an onset has no final since and activity occurred within voice_resume_seconds."""
        if not self._speaking_active or self._last_speech_activity_at is None:
            return False
        elapsed = self._monotonic() - self._last_speech_activity_at
        return elapsed < self._settings.voice_resume_seconds

    def on_tool_requested(self) -> None:
        """Hold finished caller turns from the moment the gate releases a tool call."""
        self._ingress.hold()

    def on_tool_started(self, tool_name: str) -> None:
        """Transition to WORKING, mark tool latency, and play at most one filler per turn."""
        self._latency.on_tool_started()
        if not self._ending:
            self._set_state(VoiceCallState.WORKING)
        self._maybe_play_tool_filler(tool_name)
        self._timers.on_state_changed()

    def on_reply_deferred(self) -> None:
        """Start the resume timer when the gate stayed silent because the caller is speaking."""
        if self._ending:
            return
        if self._resume_timer is None:
            self._start_resume_timer(delay=self._remaining_speech_window(), send_marker=True)

    def on_slow_reply(self) -> None:
        """Play cached `slow` phrase unless a filler or `slow` has already played this turn."""
        if self._ending or self._timers.is_closing or self._phrase_bank is None:
            return
        if self._filler_played_this_turn or self._slow_played_this_turn:
            return
        phrase = self._phrase_bank.get(PhraseKey.SLOW)
        if phrase is None:
            return
        self._slow_played_this_turn = True
        self._play_phrase(phrase, is_filler=True)

    def on_turn_limit(self) -> None:
        """Suppress non-emergency onsets and end with turn_limit once the reply finishes playing."""
        if self._ending:
            return
        self._ingress.set_closing(True)
        self._awaiting_emergency_reply = False
        kind = (
            self._timers.closing_kind
            if self._timers.closing_kind is ClosingKind.TIME_LIMIT
            else ClosingKind.TURN_LIMIT
        )
        self._timers.enter_closing(
            kind,
            reply_id=self._counter.current_reply_id,
        )

    # --- HeldTurnCallbacks implementation ---------------------------------------------------

    def on_speech_started(self) -> None:
        """Update speaking state, reset silence, cut playback, and start speech/resume timer."""
        self._speaking_active = True
        self._last_speech_activity_at = self._monotonic()
        self._timers.on_speech_onset()
        if self._ending:
            return
        if self._has_unplayed_or_preparing():
            needs_resume = self._reply_in_flight or any(
                rid not in self._phrase_replies for rid in self._unplayed_replies
            )
            self._cut_playback(start_resume_timer=True, send_resume_marker=needs_resume)
        else:
            self._start_resume_timer(send_marker=False)

    def on_partial_transcript(self) -> None:
        """Refresh speech activity timestamp and restart an active resume timer."""
        self._speaking_active = True
        self._last_speech_activity_at = self._monotonic()
        self._timers.on_caller_activity()
        if self._resume_timer is not None and not self._ending:
            self._start_resume_timer(send_marker=self._resume_should_send_marker)

    def on_turn_finished(self) -> None:
        """Clear speaking state, record STT final time, cancel resume timer, enter THINKING."""
        self._speaking_active = False
        self._cancel_resume_timer()
        self._latency.on_stt_final()
        self._timers.on_caller_activity()
        if not self._ending and not self._open_tool_calls:
            self._set_state(VoiceCallState.THINKING)

    def on_turn_released(self) -> None:
        """Reset per-turn filler/latency flags and mark a reply in flight for a released turn."""
        self._latency.on_turn_released(previous_model=self._current_answering_model())
        self._answering_models.clear()
        self._filler_played_this_turn = False
        self._slow_played_this_turn = False
        self._agent_spoke_this_turn = False
        self._reply_in_flight = True
        if not self._ending and not self._open_tool_calls:
            self._set_state(VoiceCallState.THINKING)
        self._timers.on_state_changed()

    def on_held_emergency(self) -> None:
        """Cut playback without starting the resume timer, handling closing-phrase D8 rules."""
        self._cancel_resume_timer()
        prev_closing = self._timers.on_closing_emergency()
        if prev_closing is ClosingKind.SILENCE:
            self._ingress.set_closing(False)
        elif prev_closing in (ClosingKind.TIME_LIMIT, ClosingKind.TURN_LIMIT):
            self._awaiting_emergency_reply = True
        if not self._ending and self._has_unplayed_or_preparing():
            self._cut_playback(start_resume_timer=False)
        else:
            self._cut_up_to = max(self._cut_up_to, self._counter.highest_reply_id)
        self._timers.on_state_changed()

    def on_audio_consumed(self, byte_count: int) -> None:
        """Decrement queued audio counter as HeldTurnIngress drains frames into STT."""
        self._pending_audio_bytes = max(0, self._pending_audio_bytes - byte_count)

    # --- CallTimerCallbacks implementation --------------------------------------------------

    def is_tool_running(self) -> bool:
        """Return True while any tool call is open."""
        return bool(self._open_tool_calls)

    def is_write_running(self) -> bool:
        """Return True while commit_pending_action is open."""
        return any(name == "commit_pending_action" for _, name in self._open_tool_calls)

    def is_reply_in_flight(self) -> bool:
        """Return True while an agent reply is being prepared or streamed."""
        return self._reply_in_flight

    def is_caller_speaking(self) -> bool:
        """Return True while caller speech onset has not yet ended or timed out."""
        return self._speaking_active

    def has_unplayed_audio(self) -> bool:
        """Return True if any emitted reply has not yet been reported via playback_done."""
        return bool(self._unplayed_replies)

    def estimated_playback_end_at(self) -> float:
        """Return estimated monotonic end time of the latest still-unplayed reply."""
        if not self._unplayed_replies:
            return 0.0
        return max(self._reply_audio_end_at.get(rid, 0.0) for rid in self._unplayed_replies)

    def on_silence_prompt(self) -> None:
        """Suspend any open readback and play cached `still_there` phrase."""
        if self._ending:
            return
        self._turn.suspend_readback()
        self._play_phrase_key(PhraseKey.STILL_THERE)

    def on_silence_goodbye(self) -> None:
        """Suspend readback, enter closing mode, and play cached `goodbye_silence`."""
        if self._ending:
            return
        self._turn.suspend_readback()
        self._ingress.set_closing(True)
        reply_id = self._play_phrase_key(PhraseKey.GOODBYE_SILENCE)
        audio_end = self._reply_audio_end_at.get(reply_id) if reply_id is not None else None
        self._timers.enter_closing(ClosingKind.SILENCE, reply_id=reply_id, audio_end_at=audio_end)

    def on_time_warning(self) -> None:
        """Suspend readback and play cached `time_warning` phrase when nobody is speaking."""
        if self._ending:
            return
        self._turn.suspend_readback()
        self._play_phrase_key(PhraseKey.TIME_WARNING)

    def on_time_limit_wait(self) -> None:
        """Suspend readback and block new non-emergency turns while active work/audio finishes."""
        self._turn.suspend_readback()
        self._speaking_active = False
        self._cancel_resume_timer()
        self._ingress.set_closing(True)

    def on_time_limit_goodbye(self) -> None:
        """Suspend readback, enter closing mode, and play cached `goodbye_time` without cutting."""
        if self._ending:
            return
        self._turn.suspend_readback()
        self._speaking_active = False
        self._cancel_resume_timer()
        self._ingress.set_closing(True)
        reply_id = self._play_phrase_key(PhraseKey.GOODBYE_TIME)
        audio_end = self._reply_audio_end_at.get(reply_id) if reply_id is not None else None
        self._timers.enter_closing(
            ClosingKind.TIME_LIMIT, reply_id=reply_id, audio_end_at=audio_end
        )

    def on_closing_complete(self, reason: EndReason) -> None:
        """End the call once a closing phrase or turn-limit reply has finished playing."""
        self.request_end(reason)

    def on_hard_time_limit(self) -> None:
        """Enforce the hard +30 s overrun ceiling at max_seconds."""
        self.request_end(EndReason.TIME_LIMIT)

    # --- Internal event & timer helpers -----------------------------------------------------

    def _emit(self, event: VoiceEvent) -> None:
        self._out.put(event)

    def _set_state(self, state: VoiceCallState) -> None:
        if state is self._state:
            return
        self._state = state
        self._emit(StateChanged(state=state))

    def _has_unplayed_or_preparing(self) -> bool:
        return bool(self._unplayed_replies) or self._reply_in_flight

    def _current_answering_model(self) -> str | None:
        return self._answering_models[-1] if self._answering_models else None

    def _restore_idle_or_busy_state(self) -> None:
        if self._open_tool_calls:
            self._set_state(VoiceCallState.WORKING)
        elif self._reply_in_flight:
            self._set_state(VoiceCallState.THINKING)
        else:
            self._set_state(VoiceCallState.LISTENING)

    def _record_audio_duration(self, reply_id: int, duration_seconds: float) -> float:
        now = self._monotonic()
        end_at = max(self._estimated_playback_end_at, now) + max(0.0, duration_seconds)
        self._estimated_playback_end_at = end_at
        self._reply_audio_end_at[reply_id] = end_at
        return end_at

    def _play_phrase_key(self, key: PhraseKey, *, is_filler: bool = False) -> int | None:
        if self._phrase_bank is None:
            return None
        phrase = self._phrase_bank.get(key)
        if phrase is None:
            return None
        return self._play_phrase(phrase, is_filler=is_filler)

    def _maybe_play_tool_filler(self, tool_name: str) -> None:
        if self._ending or self._timers.is_closing or self._phrase_bank is None:
            return
        if self._filler_played_this_turn or self._agent_spoke_this_turn:
            return
        kind = filler_key_for_tool(tool_name)
        if kind is None:
            return
        phrase = self._phrase_bank.pick(kind, exclude_text=self._last_filler_text)
        if phrase is None:
            return
        self._filler_played_this_turn = True
        self._last_filler_text = phrase.text
        self._play_phrase(phrase, is_filler=True)

    def _cached_reply_audio(self, text: str) -> CachedPhrase | None:
        """Cached audio for a fixed agent reply that must not depend on live TTS (911/988)."""
        if self._phrase_bank is None:
            return None
        phrase = self._phrase_bank.get(PhraseKey.EMERGENCY)
        if phrase is None or " ".join(text.split()) != phrase.text:
            return None
        return phrase

    def _play_phrase(self, phrase: CachedPhrase, *, is_filler: bool = False) -> int | None:
        if self._ending:
            return None
        reply_id = self._counter.next_phrase_reply()
        self._phrase_replies.add(reply_id)
        self._unplayed_replies.add(reply_id)
        self._ended_replies.add(reply_id)
        self._record_audio_duration(reply_id, phrase.duration_seconds)
        self._set_state(VoiceCallState.SPEAKING)
        self._emit(AudioOut(reply_id=reply_id, pcm=phrase.pcm))
        self._emit(AgentCaption(reply_id=reply_id, text=phrase.text, final=True))
        self._emit(ReplyEnd(reply_id=reply_id))
        if is_filler:
            self._latency.on_audio(
                reply_id=reply_id,
                is_filler=True,
                model=self._current_answering_model(),
            )
        elif phrase.key is PhraseKey.TROUBLE:
            self._latency.on_audio(
                reply_id=reply_id,
                is_filler=False,
                model=self._current_answering_model(),
            )
        self._timers.on_state_changed()
        return reply_id

    def _cut_playback(
        self,
        *,
        start_resume_timer: bool,
        send_resume_marker: bool = True,
    ) -> None:
        self._cut_up_to = max(self._cut_up_to, self._counter.highest_reply_id)
        self._unplayed_replies.clear()
        self._reply_audio_end_at = {
            rid: ts for rid, ts in self._reply_audio_end_at.items() if rid > self._cut_up_to
        }
        self._reply_in_flight = False
        self._estimated_playback_end_at = self._monotonic()
        self._out.drop_audio_and_clear(self._cut_up_to)
        if not self._open_tool_calls:
            self._set_state(VoiceCallState.LISTENING)
        if start_resume_timer:
            self._start_resume_timer(send_marker=send_resume_marker)
        else:
            self._cancel_resume_timer()

    def _remaining_speech_window(self) -> float:
        if self._last_speech_activity_at is None:
            return self._settings.voice_resume_seconds
        elapsed = self._monotonic() - self._last_speech_activity_at
        return max(0.0, self._settings.voice_resume_seconds - elapsed)

    def _start_resume_timer(
        self,
        *,
        delay: float | None = None,
        send_marker: bool = True,
    ) -> None:
        self._cancel_resume_timer()
        if self._ending:
            return
        self._resume_should_send_marker = send_marker
        wait = self._settings.voice_resume_seconds if delay is None else max(0.0, delay)
        self._resume_timer = asyncio.create_task(self._resume_after(wait, send_marker=send_marker))

    def _cancel_resume_timer(self) -> None:
        timer, self._resume_timer = self._resume_timer, None
        self._resume_should_send_marker = False
        if timer is not None and not timer.done():
            timer.cancel()

    async def _resume_after(self, delay: float, *, send_marker: bool) -> None:
        try:
            await self._sleep(delay)
        except asyncio.CancelledError:
            return
        self._resume_timer = None
        self._resume_should_send_marker = False
        self._speaking_active = False
        self._timers.on_state_changed()
        if self._ending or self._open_tool_calls or self._timers.is_closing:
            return
        if self._ingress.has_waiting_turns():
            self._ingress.notify_caller_stopped()
            return
        if not send_marker:
            return
        self._reply_in_flight = True
        self._live_queue.send_content(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=self._turn.resume_marker)],
            )
        )

    # --- run_live consumer & translation ----------------------------------------------------

    async def _consume_run_live(self, runner: Runner) -> None:
        run_config = RunConfig(
            response_modalities=[types.Modality.AUDIO],
            save_live_blob=False,
        )
        clean_exit = False
        try:
            with capture_reconciled_commit() as captured, capture_answering_model() as models:
                self._captured_commits = captured
                self._answering_models = models
                async for event in runner.run_live(
                    user_id=self._call.user_id,
                    session_id=self._call.call_id,
                    live_request_queue=self._live_queue,
                    run_config=run_config,
                ):
                    self._handle_live_event(event)
            clean_exit = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error_type = type(exc).__name__
            logger.warning(
                "voice_run_live_error",
                call_id=self._call.call_id,
                error_type=self._error_type,
            )
        finally:
            if not self._shutdown_started:
                await self._handle_run_live_exit(clean_exit=clean_exit)

    async def _handle_run_live_exit(self, *, clean_exit: bool) -> None:
        if clean_exit and self._timers.closing_kind is not None:
            closing_reply_id = self._timers.closing_reply_id
            if closing_reply_id is not None and closing_reply_id in self._ended_replies:
                self._close_live_queue()
                return
            reason = end_reason_for_closing(self._timers.closing_kind)
        else:
            if clean_exit and self._error_type is None:
                self._error_type = (
                    "SttSessionClosed"
                    if self._ingress.stt_error_type is not None
                    else "LiveStreamClosed"
                )
            reason = EndReason.ERROR

        self._end_reason = reason
        self._ending = True
        self._shutdown_started = True
        self._emit(CallEnding(reason=reason))
        self._cancel_resume_timer()
        self._close_live_queue()
        await self._finalize(reason)

    def _handle_live_event(self, event: Event) -> None:
        self._handle_transcriptions(event)
        self._handle_audio_parts(event)
        self._handle_tool_events(event)
        self._handle_control_flags(event)

    def _handle_transcriptions(self, event: Event) -> None:
        if event.input_transcription and event.input_transcription.text:
            text = event.input_transcription.text
            if text != self._turn.resume_marker:
                self._emit(
                    CallerCaption(
                        text=text,
                        final=bool(event.input_transcription.finished),
                    )
                )
        if event.output_transcription and event.output_transcription.text:
            reply_id = self._latest_audio_reply_id or self._counter.current_reply_id
            self._emit(
                AgentCaption(
                    reply_id=reply_id,
                    text=event.output_transcription.text,
                    final=bool(event.output_transcription.finished),
                )
            )

    def _allow_audio_reply(self, reply_id: int) -> bool:
        if reply_id <= self._cut_up_to:
            return False
        if not self._timers.is_closing:
            return True
        if self._awaiting_emergency_reply:
            self._awaiting_emergency_reply = False
            kind = self._timers.closing_kind
            if kind is not None:
                self._timers.enter_closing(kind, reply_id=reply_id)
            return True
        return reply_id == self._timers.closing_reply_id

    def _handle_audio_parts(self, event: Event) -> None:
        if self._ending or not event.content or not event.content.parts:
            return
        for part in event.content.parts:
            inline = part.inline_data
            if inline is None or inline.data is None:
                continue
            reply_id, is_last, rate = parse_audio_mime(inline.mime_type)
            resolved_id = reply_id if reply_id is not None else self._counter.current_reply_id
            if not self._allow_audio_reply(resolved_id):
                continue
            self._latest_audio_reply_id = resolved_id
            pcm = bytes(inline.data)
            duration_s = len(pcm) / (rate * _BYTES_PER_SAMPLE) if rate > 0 else 0.0
            end_at = self._record_audio_duration(resolved_id, duration_s)
            if resolved_id not in self._unplayed_replies and resolved_id not in self._ended_replies:
                self._unplayed_replies.add(resolved_id)
                self._agent_spoke_this_turn = True
                self._set_state(VoiceCallState.SPEAKING)
                self._latency.on_audio(
                    reply_id=resolved_id,
                    is_filler=False,
                    model=self._current_answering_model(),
                )
            self._emit(AudioOut(reply_id=resolved_id, pcm=pcm))
            if is_last:
                self._ended_replies.add(resolved_id)
                self._reply_in_flight = False
                self._emit(ReplyEnd(reply_id=resolved_id))
                self._timers.on_closing_reply_ended(resolved_id, audio_end_at=end_at)
                self._timers.on_state_changed()

    def _handle_tool_events(self, event: Event) -> None:
        for fc in event.get_function_calls():
            name = fc.name or ""
            self._open_tool_calls.append((fc.id or None, name))
            self._reply_in_flight = False
            if name == "commit_pending_action":
                self._commit_outcome_sent = False

        responses = event.get_function_responses()
        if not responses:
            return
        for fr in responses:
            name = fr.name or ""
            _remove_open_call(self._open_tool_calls, fr.id or None, name)
            resp = fr.response if isinstance(fr.response, Mapping) else {}
            self._emit_tool_side_effect(name, resp)

        if not self._open_tool_calls and not self._ending:
            self._reply_in_flight = True
            self._set_state(VoiceCallState.THINKING)
        self._timers.on_state_changed()

    def _emit_tool_side_effect(self, name: str, resp: Mapping[str, Any]) -> None:
        status = resp.get("status")
        if name.startswith("propose_") and status == "pending_confirmation":
            if self._turn.session_state is not None:
                pending = get_pending_action(self._turn.session_state)
                if pending is not None:
                    self._last_pending_action_type = pending.action_type
                    self._emit(Proposal(summary=pending.to_summary()))
            return
        if name == "commit_pending_action" and status in ("ok", "unknown", "error"):
            payload = build_outcome_payload(
                resp,
                fallback_action_type=self._last_pending_action_type,
            )
            self._commit_outcome_sent = True
            self._emit(Outcome(payload=payload))

    def _discard_incomplete_replies(self) -> None:
        """Drop replies that streamed partial audio before a turn failure or cut without ending."""
        aborted = self._unplayed_replies - self._ended_replies
        if not aborted:
            return
        cut_limit = max(self._cut_up_to, max(aborted))
        self._cut_up_to = cut_limit
        self._unplayed_replies = {rid for rid in self._unplayed_replies if rid > cut_limit}
        self._ended_replies = {rid for rid in self._ended_replies if rid > cut_limit}
        self._reply_audio_end_at = {
            rid: ts for rid, ts in self._reply_audio_end_at.items() if rid > cut_limit
        }
        self._estimated_playback_end_at = self._monotonic()
        self._out.drop_audio_and_clear(cut_limit)

    def _handle_control_flags(self, event: Event) -> None:
        if not (event.interrupted or event.turn_complete or event.error_code):
            return
        self._reply_in_flight = False
        self._discard_incomplete_replies()
        if event.error_code == _CASCADE_TURN_FAILED_CODE and not self._ending:
            trouble_id = self._play_phrase_key(PhraseKey.TROUBLE)
            if self._timers.is_closing and self._timers.closing_kind in (
                ClosingKind.TIME_LIMIT,
                ClosingKind.TURN_LIMIT,
            ):
                audio_end = (
                    self._reply_audio_end_at.get(trouble_id) if trouble_id is not None else None
                )
                self._timers.enter_closing(
                    self._timers.closing_kind,
                    reply_id=trouble_id,
                    audio_end_at=audio_end,
                )
        if not self._open_tool_calls:
            self._ingress.open()
            if not self._unplayed_replies and not self._ending:
                self._set_state(VoiceCallState.LISTENING)
        self._timers.on_state_changed()

    # --- Teardown steps 3-6 (V3.1 §7) -------------------------------------------------------

    async def _drain_and_finalize(self, reason: EndReason) -> None:
        if self._run_live_task is not None and not self._run_live_task.done():
            try:
                async with asyncio.timeout(self._end_drain_timeout_seconds):
                    with contextlib.suppress(Exception):
                        await self._run_live_task
            except TimeoutError:
                self._run_live_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._run_live_task
        await self._finalize(reason)

    async def _finalize(self, reason: EndReason) -> None:
        # Step 4: send any commit outcome captured after cancellation if not already sent.
        if self._captured_commits and not self._commit_outcome_sent:
            captured = self._captured_commits[-1]
            payload = build_outcome_payload(
                captured.result,
                state_delta=captured.state_delta,
                fallback_action_type=self._last_pending_action_type,
            )
            self._commit_outcome_sent = True
            self._emit(Outcome(payload=payload))

        # Step 5: stop timers, close TTS & STT generators, cancel screener tasks.
        await self._timers.stop()
        self._latency.flush(model=self._current_answering_model())
        timer, self._resume_timer = self._resume_timer, None
        if timer is not None:
            if not timer.done():
                timer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await timer
        await self._egress.aclose()
        await self._ingress.aclose()
        await self._screener.aclose()

        # Step 6: log call summary (zero PII), emit CallEnded, close events().
        logger.info(
            "voice_call_ended",
            call_id=self._call.call_id,
            reason=reason.value,
            duration_seconds=round(max(0.0, self._monotonic() - self._started_at), 3),
            turns=self._turn.turn,
            error_type=self._error_type,
            dropped_audio_frames=self._dropped_audio_frames,
        )
        self._emit(CallEnded(reason=reason))
        self._out.put(_EVENTS_DONE)
