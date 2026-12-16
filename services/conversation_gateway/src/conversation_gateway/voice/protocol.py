"""WebSocket voice message protocol, binary framing, and audio rate limiting (voice plan §5.4)."""

from __future__ import annotations

import json
import math
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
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
    VoiceEvent,
)

MAX_UPSTREAM_AUDIO_FRAME_BYTES = 6400
MAX_CLIENT_JSON_BYTES = 1024
UPSTREAM_PCM_BYTES_PER_SECOND = 32_000  # 16 kHz * 2 bytes/sample (PCM16LE mono)
AUDIO_RATE_LIMIT_MULTIPLIER = 1.5
AUDIO_RATE_LIMIT_BURST_SECONDS = 5.0
AUDIO_RATE_LIMIT_BYTES_PER_SECOND = UPSTREAM_PCM_BYTES_PER_SECOND * AUDIO_RATE_LIMIT_MULTIPLIER
AUDIO_RATE_LIMIT_BURST_BYTES = UPSTREAM_PCM_BYTES_PER_SECOND * AUDIO_RATE_LIMIT_BURST_SECONDS
MAX_CLIENT_LATENCY_MS = 60_000.0
_MAX_UINT32 = 0xFFFF_FFFF

WS_CLOSE_NORMAL = 1000
WS_CLOSE_POLICY = 1008
WS_CLOSE_UNAVAILABLE = 1011
WS_CLOSE_SERVICE_RESTART = 1012
WS_CLOSE_INVALID_MESSAGE = 4400
WS_CLOSE_SESSION_EXPIRED = 4401
WS_CLOSE_RATE_LIMITED = 4408
WS_CLOSE_TURN_IN_PROGRESS = 4409
WS_CLOSE_VOICE_LIMIT_REACHED = 4429
WS_CLOSE_VOICE_BUSY = 4503

ERROR_CODE_FOR_CLOSE_CODE: dict[int, str | None] = {
    WS_CLOSE_NORMAL: None,
    WS_CLOSE_INVALID_MESSAGE: "invalid_message",
    WS_CLOSE_SESSION_EXPIRED: "session_expired",
    WS_CLOSE_RATE_LIMITED: "rate_limited",
    WS_CLOSE_TURN_IN_PROGRESS: "turn_in_progress",
    WS_CLOSE_VOICE_LIMIT_REACHED: "voice_limit_reached",
    WS_CLOSE_VOICE_BUSY: "voice_busy",
    WS_CLOSE_UNAVAILABLE: "voice_unavailable",
}

CLOSE_CODE_FOR_ERROR: dict[str, int] = {
    err_code: close_code
    for close_code, err_code in ERROR_CODE_FOR_CLOSE_CODE.items()
    if err_code is not None
}


class VoiceProtocolError(ValueError):
    """Raised when an incoming WebSocket frame violates the §5.4 voice protocol."""


@dataclass(frozen=True, slots=True)
class PlaybackDoneMessage:
    """Widget acknowledgment that reply_id finished playing out of the speaker."""

    reply_id: int


@dataclass(frozen=True, slots=True)
class LatencyMessage:
    """Browser-measured end-of-speech to first-audio latency report."""

    reply_id: int
    ms: float


@dataclass(frozen=True, slots=True)
class EndMessage:
    """Caller-initiated hangup message."""


type ClientVoiceMessage = PlaybackDoneMessage | LatencyMessage | EndMessage


def _require_strict_positive_int(payload: dict[str, Any], field: str) -> int:
    value = payload.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        msg = f"Field {field!r} must be a positive integer."
        raise VoiceProtocolError(msg)
    return value


def _require_finite_number(payload: dict[str, Any], field: str) -> float:
    value = payload.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"Field {field!r} must be a number."
        raise VoiceProtocolError(msg)
    as_float = float(value)
    if not math.isfinite(as_float):
        msg = f"Field {field!r} must be finite."
        raise VoiceProtocolError(msg)
    return as_float


def validate_audio_frame(data: bytes) -> bytes:
    """Validate an upstream PCM16LE frame (<= 6,400 bytes, even length)."""
    if len(data) > MAX_UPSTREAM_AUDIO_FRAME_BYTES:
        msg = "Audio frame exceeds maximum allowed size."
        raise VoiceProtocolError(msg)
    if len(data) % 2 != 0:
        msg = "Audio frame has odd byte length."
        raise VoiceProtocolError(msg)
    return data


def parse_client_message(raw_text: str) -> ClientVoiceMessage:
    """Parse and strictly validate a widget-to-gateway JSON message (<= 1,024 UTF-8 bytes)."""
    if len(raw_text.encode("utf-8")) > MAX_CLIENT_JSON_BYTES:
        msg = "JSON message exceeds maximum allowed size."
        raise VoiceProtocolError(msg)
    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        msg = "Invalid JSON message."
        raise VoiceProtocolError(msg) from exc
    if not isinstance(parsed, dict):
        msg = "JSON message must be an object."
        raise VoiceProtocolError(msg)

    msg_type = parsed.get("type")
    if msg_type == "playback_done":
        if set(parsed.keys()) != {"type", "reply_id"}:
            msg = "playback_done accepts only type and reply_id."
            raise VoiceProtocolError(msg)
        return PlaybackDoneMessage(reply_id=_require_strict_positive_int(parsed, "reply_id"))
    if msg_type == "latency":
        if set(parsed.keys()) != {"type", "reply_id", "ms"}:
            msg = "latency accepts only type, reply_id, and ms."
            raise VoiceProtocolError(msg)
        return LatencyMessage(
            reply_id=_require_strict_positive_int(parsed, "reply_id"),
            ms=_require_finite_number(parsed, "ms"),
        )
    if msg_type == "end":
        if set(parsed.keys()) != {"type"}:
            msg = "end accepts no extra fields."
            raise VoiceProtocolError(msg)
        return EndMessage()

    msg = "Unknown voice message type."
    raise VoiceProtocolError(msg)


def encode_audio_frame(reply_id: int, pcm: bytes) -> bytes:
    """Encode a downstream binary frame: 4-byte LE unsigned reply_id + 24 kHz PCM16LE."""
    if isinstance(reply_id, bool) or reply_id < 0 or reply_id > _MAX_UINT32:
        msg = "reply_id must fit in an unsigned 32-bit integer."
        raise VoiceProtocolError(msg)
    return struct.pack("<I", reply_id) + pcm


def decode_audio_frame(frame: bytes) -> tuple[int, bytes]:
    """Decode a downstream binary frame into (reply_id, pcm)."""
    if len(frame) < 4:
        msg = "Downstream audio frame is too short for 4-byte header."
        raise VoiceProtocolError(msg)
    reply_id = int(struct.unpack("<I", frame[:4])[0])
    return reply_id, frame[4:]


def encode_ready_message(max_seconds: int) -> dict[str, Any]:
    """Build the §5.4 ready payload."""
    return {"type": "ready", "max_seconds": int(max_seconds)}


def encode_error_message(code: str, message: str) -> dict[str, Any]:
    """Build the §5.4 error payload."""
    return {"type": "error", "code": code, "message": message}


def encode_voice_event(event: VoiceEvent) -> bytes | dict[str, Any] | None:
    """Translate a pipeline VoiceEvent into a §5.4 binary or JSON frame (None for CallEnded)."""
    if isinstance(event, AudioOut):
        return encode_audio_frame(event.reply_id, event.pcm)
    if isinstance(event, CallEnded):
        return None
    if isinstance(event, StateChanged):
        return {"type": "state", "state": event.state.value}
    if isinstance(event, CallerCaption):
        return {"type": "caller_caption", "text": event.text, "final": event.final}
    if isinstance(event, AgentCaption):
        return {
            "type": "agent_caption",
            "reply_id": event.reply_id,
            "text": event.text,
            "final": event.final,
        }
    if isinstance(event, ReplyEnd):
        return {"type": "reply_end", "reply_id": event.reply_id}
    if isinstance(event, ClearAudio):
        return {"type": "clear"}
    if isinstance(event, Proposal):
        return {"type": "proposal", "summary": event.summary.model_dump(mode="json")}
    if isinstance(event, Outcome):
        return {"type": "outcome", "outcome": dict(event.payload)}
    return {"type": "ending", "reason": event.reason.value}


def is_loggable_latency_ms(ms: float) -> bool:
    """Return True iff client-reported latency ms is within [0, 60_000]."""
    return math.isfinite(ms) and 0.0 <= ms <= MAX_CLIENT_LATENCY_MS


class AudioRateLimiter:
    """Token-bucket limiter enforcing <= 1.5x real-time audio with a 5 s burst allowance."""

    def __init__(
        self,
        *,
        rate_bytes_per_second: float = AUDIO_RATE_LIMIT_BYTES_PER_SECOND,
        burst_bytes: float = AUDIO_RATE_LIMIT_BURST_BYTES,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rate = rate_bytes_per_second
        self._capacity = burst_bytes
        self._tokens = burst_bytes
        self._monotonic = monotonic_fn
        self._last_refill = monotonic_fn()

    def allow(self, num_bytes: int) -> bool:
        """Consume num_bytes tokens if available; return False when the client floods audio."""
        now = self._monotonic()
        elapsed = max(0.0, now - self._last_refill)
        self._last_refill = now
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        if num_bytes > self._tokens:
            return False
        self._tokens -= num_bytes
        return True
