"""Shared VoicePipeline protocols, context, end reasons, and VoiceEvent union (voice plan §5.3)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from riverbend_contracts import PendingActionSummary


class VoiceCallState(StrEnum):
    """High-level call activity state emitted via StateChanged."""

    LISTENING = "listening"
    THINKING = "thinking"
    WORKING = "working"
    SPEAKING = "speaking"


class EndReason(StrEnum):
    """Deterministic call-ending reasons emitted via CallEnding and CallEnded."""

    CALLER_ENDED = "caller_ended"
    DISCONNECTED = "disconnected"
    SILENCE = "silence"
    TIME_LIMIT = "time_limit"
    TURN_LIMIT = "turn_limit"
    SESSION_ENDED = "session_ended"
    LEASE_LOST = "lease_lost"
    SLOW_CLIENT = "slow_client"
    ERROR = "error"


@dataclass(frozen=True)
class VoiceCallContext:
    """Per-call identity, request-scoping hashes, and duration budget."""

    user_id: str
    call_id: str
    client_ip_hash: str
    session_ref_hash: str
    max_seconds: int


@dataclass(frozen=True, slots=True)
class AudioOut:
    """A 24 kHz PCM16LE mono audio chunk tagged with its reply number."""

    reply_id: int
    pcm: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ReplyEnd:
    """Marks the end of an uncut reply's audio stream (after the 20 ms last=1 chunk)."""

    reply_id: int


@dataclass(frozen=True, slots=True)
class ClearAudio:
    """Instructs the client to stop playback and drop queued audio immediately."""


@dataclass(frozen=True, slots=True)
class CallerCaption:
    """Partial or final caption of the caller's spoken words."""

    text: str
    final: bool


@dataclass(frozen=True, slots=True)
class AgentCaption:
    """Partial or final caption of an agent reply, linked by reply_id."""

    reply_id: int
    text: str
    final: bool


@dataclass(frozen=True, slots=True)
class StateChanged:
    """Emitted only when the call's VoiceCallState transitions to a different state."""

    state: VoiceCallState


@dataclass(frozen=True, slots=True)
class Proposal:
    """Emitted when a propose_* tool creates a pending confirmation."""

    summary: PendingActionSummary


@dataclass(frozen=True, slots=True)
class Outcome:
    """Emitted when commit_pending_action returns ok, unknown, or error (or reconciles)."""

    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CallEnding:
    """Emitted as soon as graceful call teardown begins (first reason wins)."""

    reason: EndReason


@dataclass(frozen=True, slots=True)
class CallEnded:
    """Final event emitted right before VoicePipeline.events() terminates."""

    reason: EndReason


type VoiceEvent = (
    AudioOut
    | ReplyEnd
    | ClearAudio
    | CallerCaption
    | AgentCaption
    | StateChanged
    | Proposal
    | Outcome
    | CallEnding
    | CallEnded
)


class VoicePipeline(Protocol):
    """Per-call voice pipeline contract between gateway/evals and CascadeLive."""

    def events(self) -> AsyncIterator[VoiceEvent]:
        """Yield call events, ending immediately after CallEnded."""
        ...

    def send_audio(self, pcm: bytes) -> None:
        """Accept raw 16 kHz PCM16LE mono microphone bytes from the caller."""
        ...

    def playback_done(self, reply_id: int) -> None:
        """Acknowledge that every audio sample of reply_id has finished playing."""
        ...

    def request_end(self, reason: EndReason) -> None:
        """Request graceful call termination (idempotent; first reason wins)."""
        ...


class VoicePipelineFactory(Protocol):
    """Process-shared factory starting isolated per-call VoicePipeline instances."""

    async def start_call(self, call: VoiceCallContext) -> VoicePipeline:
        """Create the ADK session and start one live voice call."""
        ...
