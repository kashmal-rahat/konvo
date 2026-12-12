"""Local-only fake STT and TTS adapters for VOICE_SPEECH_MODE=fake (V5.2 §6)."""

from __future__ import annotations

import asyncio
import math
import struct
from collections.abc import AsyncGenerator, AsyncIterator, Sequence

from google.adk.live import (
    AgentSpokenOutput,
    AudioChunk,
    EgressEvent,
    IngressEvent,
    LiveEgress,
    LiveIngress,
    UserSpeechStarted,
    UserTurnFinished,
)
from google.genai import types

DEFAULT_FAKE_VOICE_SCRIPT: tuple[str, ...] = (
    "I'd like to book a follow-up",
    "The first one, for Alex Chen, 1988-04-12",
    "Yes",
)

_INPUT_SAMPLE_RATE = 16_000
_OUTPUT_SAMPLE_RATE = 24_000
_DEFAULT_LOUDNESS_THRESHOLD = 0.02
_DEFAULT_ONSET_MS = 300.0
_DEFAULT_END_SILENCE_MS = 500.0
_DEFAULT_MS_PER_WORD = 40
_DEFAULT_TONE_HZ = 440.0
_DEFAULT_TONE_AMPLITUDE = 0.03
_CHUNK_MS = 200
_BYTES_PER_SAMPLE = 2


def _pcm16le_rms(pcm: bytes) -> float:
    sample_count = len(pcm) // _BYTES_PER_SAMPLE
    if sample_count <= 0:
        return 0.0
    samples = struct.unpack(f"<{sample_count}h", pcm[: sample_count * _BYTES_PER_SAMPLE])
    mean_sq = sum(s * s for s in samples) / sample_count
    return math.sqrt(mean_sq) / 32_768.0


def _quiet_tone_pcm(
    sample_count: int,
    *,
    sample_offset: int,
    sample_rate: int = _OUTPUT_SAMPLE_RATE,
    freq_hz: float = _DEFAULT_TONE_HZ,
    amplitude: float = _DEFAULT_TONE_AMPLITUDE,
) -> bytes:
    if sample_count <= 0:
        return b""
    scale = amplitude * 32_767.0
    step = 2.0 * math.pi * freq_hz / sample_rate
    samples = [int(scale * math.sin(step * (sample_offset + i))) for i in range(sample_count)]
    return struct.pack(f"<{sample_count}h", *samples)


class FakeVoiceStt(LiveIngress):
    """Process-shared fake STT turning loud/quiet audio bursts into scripted lines per call."""

    def __init__(
        self,
        *,
        script: Sequence[str] = DEFAULT_FAKE_VOICE_SCRIPT,
        loudness_threshold: float = _DEFAULT_LOUDNESS_THRESHOLD,
        onset_ms: float = _DEFAULT_ONSET_MS,
        end_silence_ms: float = _DEFAULT_END_SILENCE_MS,
    ) -> None:
        if not script:
            msg = "FakeVoiceStt requires at least one scripted line."
            raise ValueError(msg)
        self._script = tuple(script)
        self._loudness_threshold = loudness_threshold
        self._onset_ms = onset_ms
        self._end_silence_ms = end_silence_ms

    async def __call__(self, audio: AsyncIterator[types.Blob]) -> AsyncGenerator[IngressEvent]:
        """Track script index locally per call so shared adapters reset for every new call."""
        script_idx = 0
        in_speech = False
        loud_ms = 0.0
        quiet_ms = 0.0
        async for blob in audio:
            data = blob.data
            if not data:
                continue
            chunk_ms = (len(data) // _BYTES_PER_SAMPLE) * 1000.0 / _INPUT_SAMPLE_RATE
            is_loud = _pcm16le_rms(data) >= self._loudness_threshold
            if not in_speech:
                if is_loud:
                    loud_ms += chunk_ms
                    if loud_ms >= self._onset_ms:
                        in_speech = True
                        quiet_ms = 0.0
                        yield UserSpeechStarted()
                else:
                    loud_ms = 0.0
            elif is_loud:
                quiet_ms = 0.0
            else:
                quiet_ms += chunk_ms
                if quiet_ms >= self._end_silence_ms:
                    line = self._script[min(script_idx, len(self._script) - 1)]
                    script_idx += 1
                    in_speech = False
                    loud_ms = 0.0
                    quiet_ms = 0.0
                    yield UserTurnFinished(text=line)


class FakeVoiceTts(LiveEgress):
    """Process-shared fake TTS emitting a quiet 24 kHz tone (40 ms/word) and spoken text."""

    def __init__(
        self,
        *,
        ms_per_word: int = _DEFAULT_MS_PER_WORD,
        tone_hz: float = _DEFAULT_TONE_HZ,
        amplitude: float = _DEFAULT_TONE_AMPLITUDE,
    ) -> None:
        self._ms_per_word = ms_per_word
        self._tone_hz = tone_hz
        self._amplitude = amplitude

    async def __call__(
        self,
        text: AsyncIterator[str],
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent]:
        """Generate quiet 24 kHz PCM chunks and report spoken text like GeminiTTS."""
        sample_offset = 0
        chunk_samples = _OUTPUT_SAMPLE_RATE * _CHUNK_MS // 1000
        mime = f"audio/pcm;rate={_OUTPUT_SAMPLE_RATE}"
        async for piece in text:
            if cancel.is_set():
                return
            if not piece:
                continue
            words = len(piece.split())
            if words > 0:
                total_samples = _OUTPUT_SAMPLE_RATE * (words * self._ms_per_word) // 1000
                remaining = total_samples
                while remaining > 0:
                    if cancel.is_set():
                        return
                    take = min(remaining, chunk_samples)
                    pcm = _quiet_tone_pcm(
                        take,
                        sample_offset=sample_offset,
                        freq_hz=self._tone_hz,
                        amplitude=self._amplitude,
                    )
                    sample_offset += take
                    remaining -= take
                    yield AudioChunk(blob=types.Blob(data=pcm, mime_type=mime))
            if cancel.is_set():
                return
            yield AgentSpokenOutput(text=piece)
