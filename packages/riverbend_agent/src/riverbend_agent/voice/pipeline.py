"""Per-call CascadeLive voice pipeline: event translation, barge-in, resume, and teardown (V3.1)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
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
from riverbend_agent.resilience import CapturedCommitOutcome, capture_reconciled_commit
from riverbend_agent.state import build_temp_request_context_delta, get_pending_action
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
from riverbend_agent.voice.screening import VoiceTurnScreener
from riverbend_agent.voice.tagged_speech import ReplyCounter, TaggedEgress, parse_audio_mime
from riverbend_contracts import PendingActionType

logger = structlog.get_logger(__name__)

DEFAULT_END_DRAIN_TIMEOUT_SECONDS = 12.0
# 10 seconds of 16 kHz PCM16LE mono (32,000 bytes/s).
MAX_QUEUED_AUDIO_BYTES = 16_000 * 2 * 10
_INPUT_AUDIO_MIME = "audio/pcm;rate=16000"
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
        monotonic_fn: Callable[[], float] = time.monotonic,
        end_drain_timeout_seconds: float = DEFAULT_END_DRAIN_TIMEOUT_SECONDS,
    ) -> None:
        self._call = call
        self._settings = settings
        self._turn = turn
        self._screener = screener
        self._monotonic = monotonic_fn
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
        self._egress = TaggedEgress(tts, counter=self._counter)
        self._live_queue = LiveRequestQueue()
        self._out = _VoiceEventQueue()

        self._state: VoiceCallState = VoiceCallState.LISTENING
        self._speaking_active: bool = False
        self._last_speech_activity_at: float | None = None

        self._reply_in_flight: bool = False
        self._latest_audio_reply_id: int = 0
        self._cut_up_to: int = 0
        self._unplayed_replies: set[int] = set()
        self._ended_replies: set[int] = set()
        self._open_tool_calls: list[tuple[str | None, str]] = []
        self._last_pending_action_type: PendingActionType = PendingActionType.BOOK
        self._commit_outcome_sent: bool = False
        self._captured_commits: list[CapturedCommitOutcome] = []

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
        """Seed per-call temp request hashes and start reading Runner.run_live."""
        self._live_queue.send(
            LiveRequest(
                state_delta=build_temp_request_context_delta(
                    client_ip_hash=self._call.client_ip_hash,
                    session_ref_hash=self._call.session_ref_hash,
                )
            )
        )
        self._run_live_task = asyncio.create_task(self._consume_run_live(runner))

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
        self._turn.mark_played(reply_id)
        if (
            not self._ending
            and not self._unplayed_replies
            and not self._reply_in_flight
            and not self._open_tool_calls
        ):
            self._set_state(VoiceCallState.LISTENING)

    def request_end(self, reason: EndReason) -> None:
        """Gracefully end the call (idempotent; first reason wins)."""
        if self._end_reason is not None:
            return
        self._end_reason = reason
        self._ending = True
        self._shutdown_started = True
        self._emit(CallEnding(reason=reason))
        self._cancel_resume_timer()
        if not self._live_queue.closed:
            self._live_queue.close()
        self._shutdown_task = asyncio.create_task(self._drain_and_finalize(reason))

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
        """Transition state to WORKING once every tool gate allows execution."""
        _ = tool_name
        if not self._ending:
            self._set_state(VoiceCallState.WORKING)

    def on_reply_deferred(self) -> None:
        """Start the resume timer when the gate stayed silent because the caller is speaking."""
        if self._ending:
            return
        if self._resume_timer is None:
            self._start_resume_timer(delay=self._remaining_speech_window())

    def on_slow_reply(self) -> None:
        """No-op in V3.1 (V3.2 plays the cached slow phrase here)."""

    def on_turn_limit(self) -> None:
        """No-op in V3.1 (V3.2 ends with turn_limit once the reply finishes playing)."""

    # --- HeldTurnCallbacks implementation ---------------------------------------------------

    def on_speech_started(self) -> None:
        """Update speaking state, cut any unplayed/preparing reply, and start resume timer."""
        self._speaking_active = True
        self._last_speech_activity_at = self._monotonic()
        if not self._ending and self._has_unplayed_or_preparing():
            self._cut_playback(start_resume_timer=True)

    def on_partial_transcript(self) -> None:
        """Refresh speech activity timestamp and restart an active resume timer."""
        self._speaking_active = True
        self._last_speech_activity_at = self._monotonic()
        if self._resume_timer is not None and not self._ending:
            self._start_resume_timer()

    def on_turn_finished(self) -> None:
        """Clear speaking state, cancel any resume timer, and enter THINKING if idle."""
        self._speaking_active = False
        self._cancel_resume_timer()
        if not self._ending and not self._open_tool_calls:
            self._set_state(VoiceCallState.THINKING)

    def on_turn_released(self) -> None:
        """Mark that a reply is now being prepared for a released caller turn."""
        self._reply_in_flight = True
        if not self._ending and not self._open_tool_calls:
            self._set_state(VoiceCallState.THINKING)

    def on_held_emergency(self) -> None:
        """Cut playback without starting the resume timer, and stop it if running (D8)."""
        self._cancel_resume_timer()
        if not self._ending and self._has_unplayed_or_preparing():
            self._cut_playback(start_resume_timer=False)
        else:
            self._cut_up_to = max(self._cut_up_to, self._counter.highest_reply_id)

    def on_audio_consumed(self, byte_count: int) -> None:
        """Decrement queued audio counter as HeldTurnIngress drains frames into STT."""
        self._pending_audio_bytes = max(0, self._pending_audio_bytes - byte_count)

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

    def _cut_playback(self, *, start_resume_timer: bool) -> None:
        self._cut_up_to = max(self._cut_up_to, self._counter.highest_reply_id)
        self._unplayed_replies.clear()
        self._reply_in_flight = False
        self._out.drop_audio_and_clear(self._cut_up_to)
        if not self._open_tool_calls:
            self._set_state(VoiceCallState.LISTENING)
        if start_resume_timer:
            self._start_resume_timer()
        else:
            self._cancel_resume_timer()

    def _remaining_speech_window(self) -> float:
        if self._last_speech_activity_at is None:
            return self._settings.voice_resume_seconds
        elapsed = self._monotonic() - self._last_speech_activity_at
        return max(0.0, self._settings.voice_resume_seconds - elapsed)

    def _start_resume_timer(self, *, delay: float | None = None) -> None:
        self._cancel_resume_timer()
        if self._ending:
            return
        wait = self._settings.voice_resume_seconds if delay is None else max(0.0, delay)
        self._resume_timer = asyncio.create_task(self._resume_after(wait))

    def _cancel_resume_timer(self) -> None:
        timer, self._resume_timer = self._resume_timer, None
        if timer is not None and not timer.done():
            timer.cancel()

    async def _resume_after(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._resume_timer = None
        self._speaking_active = False
        if self._ending or self._open_tool_calls:
            return
        if self._ingress.has_waiting_turns():
            self._ingress.notify_caller_stopped()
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
        try:
            with capture_reconciled_commit() as captured:
                self._captured_commits = captured
                async for event in runner.run_live(
                    user_id=self._call.user_id,
                    session_id=self._call.call_id,
                    live_request_queue=self._live_queue,
                    run_config=run_config,
                ):
                    self._handle_live_event(event)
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
                self._end_reason = EndReason.ERROR
                self._ending = True
                self._shutdown_started = True
                self._cancel_resume_timer()
                if not self._live_queue.closed:
                    self._live_queue.close()
                await self._finalize(EndReason.ERROR)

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

    def _handle_audio_parts(self, event: Event) -> None:
        if not event.content or not event.content.parts:
            return
        for part in event.content.parts:
            inline = part.inline_data
            if inline is None or inline.data is None:
                continue
            reply_id, is_last, _ = parse_audio_mime(inline.mime_type)
            resolved_id = reply_id if reply_id is not None else self._counter.current_reply_id
            if resolved_id <= self._cut_up_to:
                continue
            self._latest_audio_reply_id = resolved_id
            if resolved_id not in self._unplayed_replies and resolved_id not in self._ended_replies:
                self._unplayed_replies.add(resolved_id)
                if not self._ending:
                    self._set_state(VoiceCallState.SPEAKING)
            self._emit(AudioOut(reply_id=resolved_id, pcm=bytes(inline.data)))
            if is_last:
                self._ended_replies.add(resolved_id)
                self._reply_in_flight = False
                self._emit(ReplyEnd(reply_id=resolved_id))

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

    def _handle_control_flags(self, event: Event) -> None:
        if not (event.interrupted or event.turn_complete or event.error_code):
            return
        self._reply_in_flight = False
        if not self._open_tool_calls:
            self._ingress.open()
            if not self._unplayed_replies and not self._ending:
                self._set_state(VoiceCallState.LISTENING)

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

        # Step 5: cancel resume timer, close TTS & STT generators, cancel screener tasks.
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
