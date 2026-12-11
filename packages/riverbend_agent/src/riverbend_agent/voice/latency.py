"""Per-turn server-side voice latency measurement and PII-free logging (V3.2 §5).

Measurements start at the STT final transcript, NOT end of speech. Never compare
these figures with ADR-012's end-of-speech target or add a fixed offset to them.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class TurnLatencyRecord:
    """Measured server-side latency fields emitted in ``voice_turn_latency`` (zero text/PII)."""

    call_id: str
    reply_id: int
    first_audio_ms: float
    first_audio_was_filler: bool
    first_non_filler_audio_ms: float | None
    tool_ran: bool
    model: str | None


@dataclass(slots=True)
class _ActiveTurnMetrics:
    stt_final_at: float
    first_audio_at: float | None = None
    first_audio_reply_id: int | None = None
    first_audio_was_filler: bool = False
    first_non_filler_audio_at: float | None = None
    tool_ran: bool = False
    logged: bool = False


class TurnLatencyTracker:
    """Tracks per-caller-turn server-side latency from STT final to first audio."""

    def __init__(
        self,
        *,
        call_id: str,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._call_id = call_id
        self._monotonic = monotonic_fn
        self._active: _ActiveTurnMetrics | None = None
        self._pending_stt_final_at: float | None = None

    def on_stt_final(self) -> None:
        """Record the monotonic timestamp when STT emitted UserTurnFinished."""
        self._pending_stt_final_at = self._monotonic()

    def on_turn_released(self, *, previous_model: str | None = None) -> TurnLatencyRecord | None:
        """Flush any unlogged prior turn with audio and start tracking a released caller turn."""
        flushed = self.flush(model=previous_model)
        started_at = (
            self._pending_stt_final_at
            if self._pending_stt_final_at is not None
            else self._monotonic()
        )
        self._pending_stt_final_at = None
        self._active = _ActiveTurnMetrics(stt_final_at=started_at)
        return flushed

    def on_tool_started(self) -> None:
        """Mark that at least one tool ran during the active caller turn."""
        if self._active is not None:
            self._active.tool_ran = True

    def on_audio(
        self,
        *,
        reply_id: int,
        is_filler: bool,
        model: str | None,
    ) -> TurnLatencyRecord | None:
        """Record first audio (filler or non-filler); logs once non-filler audio arrives."""
        turn = self._active
        if turn is None or turn.logged:
            return None
        now = self._monotonic()
        if turn.first_audio_at is None:
            turn.first_audio_at = now
            turn.first_audio_reply_id = reply_id
            turn.first_audio_was_filler = is_filler
        if is_filler:
            return None

        turn.first_non_filler_audio_at = now
        return self._emit(turn, reply_id=reply_id, model=model)

    def flush(self, *, model: str | None = None) -> TurnLatencyRecord | None:
        """Log an unlogged active turn if it already played filler audio before ending/cutting."""
        turn = self._active
        self._active = None
        if turn is None or turn.logged or turn.first_audio_at is None:
            return None
        reply_id = turn.first_audio_reply_id or 0
        return self._emit(turn, reply_id=reply_id, model=model)

    def _emit(
        self,
        turn: _ActiveTurnMetrics,
        *,
        reply_id: int,
        model: str | None,
    ) -> TurnLatencyRecord:
        turn.logged = True
        first_audio_at = (
            turn.first_audio_at if turn.first_audio_at is not None else turn.stt_final_at
        )
        first_ms = round(max(0.0, (first_audio_at - turn.stt_final_at) * 1000.0), 1)
        non_filler_ms = (
            round(max(0.0, (turn.first_non_filler_audio_at - turn.stt_final_at) * 1000.0), 1)
            if turn.first_non_filler_audio_at is not None
            else None
        )
        record = TurnLatencyRecord(
            call_id=self._call_id,
            reply_id=reply_id,
            first_audio_ms=first_ms,
            first_audio_was_filler=turn.first_audio_was_filler,
            first_non_filler_audio_ms=non_filler_ms,
            tool_ran=turn.tool_ran,
            model=model,
        )
        logger.info(
            "voice_turn_latency",
            call_id=record.call_id,
            reply_id=record.reply_id,
            first_audio_ms=record.first_audio_ms,
            first_audio_was_filler=record.first_audio_was_filler,
            first_non_filler_audio_ms=record.first_non_filler_audio_ms,
            tool_ran=record.tool_ran,
            model=record.model,
        )
        return record
