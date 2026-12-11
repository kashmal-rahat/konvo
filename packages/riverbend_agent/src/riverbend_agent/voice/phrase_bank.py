"""Process-shared cached phrase synthesis using the shared LiveEgress adapter (V3.2 §1)."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field

import structlog
from google.adk.live import AgentSpokenOutput, AudioChunk, LiveEgress

from riverbend_agent.voice.phrases import (
    PHRASE_TEXTS,
    REQUIRED_PHRASE_KEYS,
    PhraseKey,
)
from riverbend_agent.voice.tagged_speech import DEFAULT_OUTPUT_PCM_RATE, parse_audio_mime

logger = structlog.get_logger(__name__)

DEFAULT_PHRASE_CONCURRENCY = 4
DEFAULT_PHRASE_WAIT_TIMEOUT_SECONDS = 10.0
DEFAULT_PHRASE_SYNTHESIS_TIMEOUT_SECONDS = 10.0
_BYTES_PER_SAMPLE = 2


class VoiceUnavailableError(RuntimeError):
    """Raised when required voice phrases (greeting or trouble) could not be prepared."""


@dataclass(frozen=True, slots=True)
class CachedPhrase:
    """Pre-synthesized 24 kHz PCM audio for one fixed phrase."""

    key: PhraseKey
    text: str
    pcm: bytes = field(repr=False)
    sample_rate: int = DEFAULT_OUTPUT_PCM_RATE

    @property
    def duration_seconds(self) -> float:
        """Estimated audio playback duration in seconds."""
        bytes_per_second = self.sample_rate * _BYTES_PER_SAMPLE
        if bytes_per_second <= 0:
            return 0.0
        return len(self.pcm) / bytes_per_second


async def _single_text_stream(text: str) -> AsyncIterator[str]:
    yield text


def _normalize_spoken_text(text: str) -> str:
    return " ".join(text.split())


async def _synthesize_phrase(
    tts: LiveEgress,
    *,
    key: PhraseKey,
    text: str,
    semaphore: asyncio.Semaphore,
    synthesis_timeout_seconds: float,
) -> CachedPhrase | None:
    cancel = asyncio.Event()
    chunks: list[bytes] = []
    spoken_parts: list[str] = []
    rate = DEFAULT_OUTPUT_PCM_RATE
    async with semaphore:
        stream = tts(_single_text_stream(text), cancel=cancel)
        try:
            async with contextlib.aclosing(stream) as events:
                try:
                    async with asyncio.timeout(synthesis_timeout_seconds):
                        async for event in events:
                            if isinstance(event, AudioChunk):
                                if event.blob.data:
                                    chunks.append(bytes(event.blob.data))
                                _, _, parsed_rate = parse_audio_mime(event.blob.mime_type)
                                rate = parsed_rate
                            elif isinstance(event, AgentSpokenOutput):
                                spoken_parts.append(event.text)
                except BaseException:
                    cancel.set()
                    raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "voice_phrase_synthesis_failed",
                phrase_key=key.value,
                error_type=type(exc).__name__,
            )
            return None

    pcm = b"".join(chunks)
    if not pcm:
        logger.warning("voice_phrase_empty_audio", phrase_key=key.value)
        return None
    if _normalize_spoken_text("".join(spoken_parts)) != _normalize_spoken_text(text):
        logger.warning("voice_phrase_incomplete_text", phrase_key=key.value)
        return None
    return CachedPhrase(key=key, text=text, pcm=pcm, sample_rate=rate)


class PhraseBank:
    """Loads and caches fixed voice phrases once per process over the shared LiveEgress."""

    def __init__(
        self,
        tts: LiveEgress,
        *,
        max_concurrency: int = DEFAULT_PHRASE_CONCURRENCY,
        synthesis_timeout_seconds: float = DEFAULT_PHRASE_SYNTHESIS_TIMEOUT_SECONDS,
        choose_fn: Callable[[Sequence[CachedPhrase]], CachedPhrase] | None = None,
    ) -> None:
        if max_concurrency < 1:
            msg = "max_concurrency must be at least 1."
            raise ValueError(msg)
        if synthesis_timeout_seconds <= 0.0:
            msg = "synthesis_timeout_seconds must be positive."
            raise ValueError(msg)
        self._tts = tts
        self._max_concurrency = max_concurrency
        self._synthesis_timeout_seconds = synthesis_timeout_seconds
        self._choose = choose_fn or secrets.choice

        self._loaded: bool = False
        self._phrases: dict[PhraseKey, tuple[CachedPhrase, ...]] = {}
        self._load_task: asyncio.Task[None] | None = None
        self._last_error: VoiceUnavailableError | None = None

    @property
    def is_loaded(self) -> bool:
        """Return True once all required phrases are cached in memory."""
        return self._loaded

    def start_loading(self) -> None:
        """Start loading all phrases in the background if not already loaded or in flight."""
        if self._loaded:
            return
        if self._load_task is None or self._load_task.done():
            self._last_error = None
            self._load_task = asyncio.create_task(self._load_all())

    async def wait_ready(
        self,
        *,
        timeout_seconds: float = DEFAULT_PHRASE_WAIT_TIMEOUT_SECONDS,
    ) -> None:
        """Wait for phrases to finish loading (starting a load if needed), up to timeout."""
        if self._loaded:
            return
        self.start_loading()
        task = self._load_task
        if task is None:
            raise VoiceUnavailableError("Voice phrase bank failed to start loading.")

        try:
            async with asyncio.timeout(timeout_seconds):
                await asyncio.shield(task)
        except TimeoutError as exc:
            raise VoiceUnavailableError("Voice phrase bank load timed out.") from exc

        if not self._loaded:
            raise self._last_error or VoiceUnavailableError(
                "Required voice phrases are unavailable."
            )

    def get(self, key: PhraseKey) -> CachedPhrase | None:
        """Return the first cached phrase for ``key``, or None if missing."""
        variants = self._phrases.get(key)
        return variants[0] if variants else None

    def pick(self, key: PhraseKey, *, exclude_text: str | None = None) -> CachedPhrase | None:
        """Pick a random variant for ``key``, avoiding ``exclude_text`` when alternatives exist."""
        variants = self._phrases.get(key)
        if not variants:
            return None
        if len(variants) == 1 or exclude_text is None:
            return self._choose(variants)
        filtered = [item for item in variants if item.text != exclude_text]
        return self._choose(filtered if filtered else variants)

    async def aclose(self) -> None:
        """Cancel and await any background loading task."""
        task, self._load_task = self._load_task, None
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _load_all(self) -> None:
        semaphore = asyncio.Semaphore(self._max_concurrency)
        work: list[tuple[PhraseKey, str]] = [
            (key, text) for key, variants in PHRASE_TEXTS.items() for text in variants
        ]
        results = await asyncio.gather(
            *(
                _synthesize_phrase(
                    self._tts,
                    key=key,
                    text=text,
                    semaphore=semaphore,
                    synthesis_timeout_seconds=self._synthesis_timeout_seconds,
                )
                for key, text in work
            )
        )

        grouped: dict[PhraseKey, list[CachedPhrase]] = {}
        missing_count = 0
        for phrase in results:
            if phrase is None:
                missing_count += 1
                continue
            grouped.setdefault(phrase.key, []).append(phrase)

        missing_required = sorted(key.value for key in REQUIRED_PHRASE_KEYS if not grouped.get(key))
        if missing_required:
            self._phrases = {}
            self._loaded = False
            self._last_error = VoiceUnavailableError(
                f"Required voice phrases unavailable: {', '.join(missing_required)}"
            )
            logger.warning(
                "voice_phrase_bank_unavailable",
                missing_required=missing_required,
                missing_count=missing_count,
            )
            return

        self._phrases = {key: tuple(items) for key, items in grouped.items()}
        self._loaded = True
        self._last_error = None
        logger.info(
            "voice_phrase_bank_loaded",
            loaded_count=len(work) - missing_count,
            missing_count=missing_count,
        )
