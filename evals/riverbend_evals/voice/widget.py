"""A simulated widget: records what the caller heard and acknowledges playback honestly.

It mirrors the browser widget's contract (docs/history/voice-plan/README.md §5.4): audio for
one reply plays after the previous reply, ``playback_done`` is sent only once every sample of a
reply has really had time to play (``ReplyEnd`` received and the audio's real length elapsed),
and ``clear`` stops playback and drops queued audio, so cut replies are never acknowledged.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from riverbend_agent.voice.events import (
    AgentCaption,
    AudioOut,
    CallEnded,
    CallerCaption,
    ClearAudio,
    Outcome,
    Proposal,
    ReplyEnd,
    StateChanged,
    VoiceCallState,
    VoiceEvent,
)

OUTPUT_SAMPLE_RATE = 24_000
_BYTES_PER_SAMPLE = 2


@dataclass
class ReplyRecord:
    """One reply the caller could hear: its words, audio timing and whether it fully played."""

    reply_id: int
    first_audio_at: float | None = None  # monotonic
    playback_end_at: float = 0.0  # monotonic, when its last queued sample finishes
    audio_seconds: float = 0.0
    text: str = ""
    ended: bool = False
    played: bool = False
    played_at: float | None = None  # monotonic, when playback_done was sent
    cut: bool = False


@dataclass
class TimelineEntry:
    """A caller line, agent line or control signal, in the order it happened."""

    kind: str  # caller | agent | proposal | outcome | clear | state | ended
    at: float  # monotonic
    wall: float  # time.time(), comparable with ADK event timestamps
    text: str = ""
    reply_id: int | None = None
    payload: dict[str, Any] = field(default_factory=dict)


class SimulatedWidget:
    """Consumes ``VoicePipeline.events()`` and plays audio on a single virtual speaker."""

    def __init__(
        self,
        playback_done: Callable[[int], None],
        *,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._ack = playback_done
        self._now = monotonic
        self._sleep = sleep
        self._wall = wall
        self._speaker_free_at = 0.0
        self._ack_tasks: dict[int, asyncio.Task[None]] = {}
        self.replies: dict[int, ReplyRecord] = {}
        self.timeline: list[TimelineEntry] = []
        self.state: VoiceCallState = VoiceCallState.LISTENING
        self.state_changed_at = monotonic()
        self.proposal_open = False
        self.ended_reason: str | None = None
        self.clears = 0

    # --- event handling -----------------------------------------------------------------

    def handle(self, event: VoiceEvent) -> None:
        """Apply one pipeline event."""
        if isinstance(event, AudioOut):
            self._on_audio(event)
        elif isinstance(event, ReplyEnd):
            self._on_reply_end(event.reply_id)
        elif isinstance(event, ClearAudio):
            self._on_clear()
        elif isinstance(event, AgentCaption):
            if event.final:
                self._reply(event.reply_id).text = event.text
                self._log("agent", text=event.text, reply_id=event.reply_id)
        elif isinstance(event, CallerCaption):
            if event.final and event.text.strip():
                self._log("caller", text=event.text.strip())
        elif isinstance(event, StateChanged):
            self.state = event.state
            self.state_changed_at = self._now()
            self._log("state", text=event.state.value)
        elif isinstance(event, Proposal):
            self.proposal_open = True
            self._log("proposal", payload=event.summary.model_dump(mode="json"))
        elif isinstance(event, Outcome):
            self.proposal_open = False
            self._log("outcome", payload=dict(event.payload))
        elif isinstance(event, CallEnded):
            self.ended_reason = event.reason.value
            self._log("ended", text=event.reason.value)

    def _reply(self, reply_id: int) -> ReplyRecord:
        return self.replies.setdefault(reply_id, ReplyRecord(reply_id=reply_id))

    def _log(
        self,
        kind: str,
        *,
        text: str = "",
        reply_id: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.timeline.append(
            TimelineEntry(
                kind=kind,
                at=self._now(),
                wall=self._wall(),
                text=text,
                reply_id=reply_id,
                payload=payload or {},
            )
        )

    def _on_audio(self, event: AudioOut) -> None:
        reply = self._reply(event.reply_id)
        if reply.cut:
            return
        now = self._now()
        seconds = len(event.pcm) / (OUTPUT_SAMPLE_RATE * _BYTES_PER_SAMPLE)
        if reply.first_audio_at is None:
            reply.first_audio_at = now
            reply.playback_end_at = max(now, self._speaker_free_at)
        # Audio that arrives after the speaker ran dry starts playing on arrival.
        reply.playback_end_at = max(reply.playback_end_at, now) + seconds
        reply.audio_seconds += seconds
        self._speaker_free_at = reply.playback_end_at

    def _on_reply_end(self, reply_id: int) -> None:
        reply = self._reply(reply_id)
        reply.ended = True
        if reply.cut or reply.first_audio_at is None or reply_id in self._ack_tasks:
            return
        self._ack_tasks[reply_id] = asyncio.create_task(self._ack_when_played(reply))

    async def _ack_when_played(self, reply: ReplyRecord) -> None:
        await self._sleep(max(0.0, reply.playback_end_at - self._now()))
        if reply.cut:
            return
        reply.played = True
        reply.played_at = self._now()
        self._ack(reply.reply_id)

    def _on_clear(self) -> None:
        self.clears += 1
        now = self._now()
        for reply in self.replies.values():
            if not reply.played and reply.first_audio_at is not None:
                reply.cut = True
                task = self._ack_tasks.pop(reply.reply_id, None)
                if task is not None:
                    task.cancel()
        self._speaker_free_at = now
        self._log("clear")

    # --- queries for the caller driver ---------------------------------------------------

    def is_playing(self) -> bool:
        """True while any reply's audio is still coming out of the virtual speaker."""
        return self._now() < self._speaker_free_at or any(
            not r.cut and not r.played and r.first_audio_at is not None
            for r in self.replies.values()
        )

    def replies_started_after(self, at: float) -> list[ReplyRecord]:
        """Replies whose first audio arrived after ``at`` (monotonic), in order."""
        return sorted(
            (
                r
                for r in self.replies.values()
                if r.first_audio_at is not None and r.first_audio_at > at
            ),
            key=lambda r: r.first_audio_at or 0.0,
        )

    async def aclose(self) -> None:
        """Stop pending acknowledgements."""
        for task in self._ack_tasks.values():
            task.cancel()
        for task in self._ack_tasks.values():
            with contextlib.suppress(asyncio.CancelledError):
                await task
