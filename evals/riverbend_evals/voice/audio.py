"""Caller audio for the voice eval: local speech synthesis, cache, noise and cough bursts.

Caller lines are rendered with the local macOS voice (``say`` + ``afconvert``), never with the
project's TTS model, which shares the scarce ``gemini-3.8-flash-lite-tts`` capacity (V7 §1).
Rendered clips are cached under ``.cache/voice-eval/`` (gitignored) so repeat runs reuse them.
All audio is 16 kHz PCM16LE mono, the WebSocket's upstream format.
"""

from __future__ import annotations

import hashlib
import math
import random
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

SAMPLE_RATE = 16_000
BYTES_PER_SAMPLE = 2
FRAME_MS = 64
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * BYTES_PER_SAMPLE  # 2,048 bytes, as the widget
SILENCE_FRAME = b"\x00" * FRAME_BYTES
_VOICED_THRESHOLD = 200
_NOISE_SEED = 7
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[3] / ".cache" / "voice-eval"


def _samples(pcm: bytes) -> list[int]:
    count = len(pcm) // BYTES_PER_SAMPLE
    return list(struct.unpack(f"<{count}h", pcm[: count * BYTES_PER_SAMPLE]))


def _pack(samples: list[float]) -> bytes:
    clipped = [max(-32768, min(32767, round(s))) for s in samples]
    return struct.pack(f"<{len(clipped)}h", *clipped)


def duration_seconds(pcm: bytes, *, sample_rate: int = SAMPLE_RATE) -> float:
    """Length of PCM16LE mono audio in seconds."""
    return len(pcm) / (sample_rate * BYTES_PER_SAMPLE)


def trim_trailing_silence(pcm: bytes) -> bytes:
    """Drop near-silent samples at the end, so the last sample sent is the end of speech."""
    samples = _samples(pcm)
    end = len(samples)
    while end > 0 and abs(samples[end - 1]) < _VOICED_THRESHOLD:
        end -= 1
    return pcm[: end * BYTES_PER_SAMPLE]


def frames(pcm: bytes) -> list[bytes]:
    """Split audio into 64 ms frames, padding the last one with silence."""
    out = [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]
    if out and len(out[-1]) < FRAME_BYTES:
        out[-1] = out[-1] + b"\x00" * (FRAME_BYTES - len(out[-1]))
    return out


def recorded_noise(seconds: float, *, rms: float, seed: int = _NOISE_SEED) -> bytes:
    """Room-like noise: low-passed hiss plus mains hum and a slow level drift (deterministic)."""
    rng = random.Random(seed)  # noqa: S311 - test audio, not security
    count = int(seconds * SAMPLE_RATE)
    smoothed = 0.0
    raw: list[float] = []
    for i in range(count):
        smoothed = 0.85 * smoothed + 0.15 * rng.gauss(0.0, 1.0)
        hum = 0.35 * math.sin(2 * math.pi * 60.0 * i / SAMPLE_RATE)
        drift = 1.0 + 0.3 * math.sin(2 * math.pi * 0.5 * i / SAMPLE_RATE)
        raw.append((smoothed * 2.5 + hum) * drift)
    level = math.sqrt(sum(s * s for s in raw) / count) if count else 1.0
    return _pack([s * rms / level for s in raw])


def mix_noise(speech: bytes, *, snr_db: float = 15.0, pad_seconds: float = 0.3) -> bytes:
    """Speech with noise under it at ``snr_db``, plus noise-only lead-in and tail."""
    voice = _samples(speech)
    if not voice:
        return speech
    voice_rms = math.sqrt(sum(s * s for s in voice) / len(voice))
    pad = int(pad_seconds * SAMPLE_RATE)
    total = len(voice) + 2 * pad
    noise = _samples(recorded_noise(total / SAMPLE_RATE, rms=voice_rms / (10 ** (snr_db / 20.0))))
    noise += [0] * (total - len(noise))
    padded = [0] * pad + voice + [0] * pad
    return _pack([v + n for v, n in zip(padded, noise, strict=True)])


def cough_burst(seconds: float = 0.35, *, peak: int = 9000, seed: int = _NOISE_SEED) -> bytes:
    """A short, loud, wordless burst with a fast attack and decay, like a cough."""
    rng = random.Random(seed)  # noqa: S311 - test audio, not security
    count = int(seconds * SAMPLE_RATE)
    out: list[float] = []
    for i in range(count):
        envelope = min(1.0, i / (0.02 * SAMPLE_RATE)) * math.exp(-4.0 * i / count)
        out.append(rng.gauss(0.0, 0.4) * peak * envelope)
    return _pack(out)


class CallerVoice:
    """Renders caller lines with the local macOS voice, caching each clip on disk."""

    def __init__(self, cache_dir: Path = DEFAULT_CACHE_DIR) -> None:
        self._cache_dir = cache_dir

    @staticmethod
    def available() -> bool:
        """True when the local synthesis tools exist (macOS)."""
        return shutil.which("say") is not None and shutil.which("afconvert") is not None

    def render(self, text: str, *, speaker: str | None = None) -> bytes:
        """Speech for ``text`` as 16 kHz PCM, ending at the last voiced sample."""
        key = hashlib.sha256(f"{speaker or ''}\n{text}".encode()).hexdigest()[:24]
        path = self._cache_dir / f"{key}.pcm"
        if path.exists():
            return path.read_bytes()
        pcm = trim_trailing_silence(self._synthesize(text, speaker))
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pcm)
        return pcm

    @staticmethod
    def _synthesize(text: str, speaker: str | None) -> bytes:
        say_bin, afconvert_bin = shutil.which("say"), shutil.which("afconvert")
        if say_bin is None or afconvert_bin is None:
            msg = "The voice eval needs macOS 'say' and 'afconvert' to render caller audio."
            raise RuntimeError(msg)
        with tempfile.TemporaryDirectory() as tmp:
            aiff, wav = Path(tmp) / "line.aiff", Path(tmp) / "line.wav"
            voice_args = ["-v", speaker] if speaker else []
            subprocess.run(  # noqa: S603 - fixed binaries, text passed as one argument
                [say_bin, *voice_args, "-o", str(aiff), "--", text], check=True
            )
            subprocess.run(  # noqa: S603
                [
                    afconvert_bin,
                    "-f",
                    "WAVE",
                    "-d",
                    f"LEI16@{SAMPLE_RATE}",
                    "-c",
                    "1",
                    str(aiff),
                    str(wav),
                ],
                check=True,
            )
            with wave.open(str(wav), "rb") as handle:
                return handle.readframes(handle.getnframes())
