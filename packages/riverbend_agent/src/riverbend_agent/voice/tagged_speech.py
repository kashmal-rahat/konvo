"""Per-call reply numbering and MIME-parameter audio tagging around LiveEgress (V3.1 §3)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator

from google.adk.live import AudioChunk, EgressEvent, LiveEgress
from google.genai import types

DEFAULT_OUTPUT_PCM_RATE = 24000
_END_SILENCE_MS = 20
_BYTES_PER_SAMPLE = 2


class ReplyCounter:
    """Monotonic per-call reply counter shared by agent replies and cached phrases.

    Reply numbers start at 1 and only go up. Cached phrases (V3.2) advance the shared
    counter without altering ``current_reply_id``, which tracks the latest agent reply
    number seen by ``VoiceTurnGate``.
    """

    def __init__(self) -> None:
        self._next: int = 0
        self._current_agent_reply_id: int = 0

    def next_agent_reply(self) -> int:
        """Reserve the next reply number for an agent turn and update current_reply_id."""
        self._next += 1
        self._current_agent_reply_id = self._next
        return self._next

    def next_phrase_reply(self) -> int:
        """Reserve the next reply number for a cached phrase without changing current_reply_id."""
        self._next += 1
        return self._next

    @property
    def current_reply_id(self) -> int:
        """Return the active agent reply number (never a cached phrase number)."""
        return self._current_agent_reply_id

    @property
    def highest_reply_id(self) -> int:
        """Return the highest reply number allocated so far (agent or cached phrase)."""
        return self._next


def tag_audio_mime(
    mime_type: str | None,
    *,
    reply_id: int,
    last: bool = False,
) -> str:
    """Attach ``;reply=N`` (and optionally ``;last=1``) parameters to an audio MIME string."""
    base = (mime_type or f"audio/pcm;rate={DEFAULT_OUTPUT_PCM_RATE}").strip()
    if not base:
        base = f"audio/pcm;rate={DEFAULT_OUTPUT_PCM_RATE}"
    suffix = f";reply={reply_id};last=1" if last else f";reply={reply_id}"
    return f"{base}{suffix}"


def parse_audio_mime(mime_type: str | None) -> tuple[int | None, bool, int]:
    """Parse ``(reply_id, is_last, sample_rate)`` from a tagged PCM MIME type."""
    reply_id: int | None = None
    is_last = False
    rate = DEFAULT_OUTPUT_PCM_RATE
    if not mime_type:
        return reply_id, is_last, rate

    for raw_param in mime_type.split(";")[1:]:
        name, _, value = raw_param.partition("=")
        key = name.strip().lower()
        val = value.strip()
        if key == "reply" and val.isdigit():
            reply_id = int(val)
        elif key == "last" and val == "1":
            is_last = True
        elif key == "rate" and val.isdigit():
            rate = int(val)
    return reply_id, is_last, rate


def _silence_bytes(sample_rate: int, duration_ms: int = _END_SILENCE_MS) -> bytes:
    return bytes(sample_rate * duration_ms // 1000 * _BYTES_PER_SAMPLE)


class TaggedEgress(LiveEgress):
    """Wraps a shared LiveEgress for one call, tagging every audio chunk with its reply number."""

    def __init__(self, inner: LiveEgress, *, counter: ReplyCounter) -> None:
        self._inner = inner
        self._counter = counter
        self._active_streams: set[AsyncGenerator[EgressEvent]] = set()

    async def __call__(
        self,
        text: AsyncIterator[str],
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent]:
        """Take the next reply number before reading text, tag chunks, append 20 ms last=1."""
        reply_id = self._counter.next_agent_reply()
        had_audio = False
        rate = DEFAULT_OUTPUT_PCM_RATE
        stream = self._inner(text, cancel=cancel)
        self._active_streams.add(stream)
        try:
            async with contextlib.aclosing(stream) as egress_events:
                async for event in egress_events:
                    if isinstance(event, AudioChunk):
                        _, _, chunk_rate = parse_audio_mime(event.blob.mime_type)
                        rate = chunk_rate
                        had_audio = True
                        tagged_blob = types.Blob(
                            data=event.blob.data,
                            mime_type=tag_audio_mime(event.blob.mime_type, reply_id=reply_id),
                        )
                        yield AudioChunk(blob=tagged_blob)
                    else:
                        yield event
        finally:
            self._active_streams.discard(stream)

        if had_audio and not cancel.is_set():
            yield AudioChunk(
                blob=types.Blob(
                    data=_silence_bytes(rate),
                    mime_type=tag_audio_mime(
                        f"audio/pcm;rate={rate}",
                        reply_id=reply_id,
                        last=True,
                    ),
                )
            )

    async def aclose(self) -> None:
        """Close any inner TTS async generators that are still open."""
        streams = list(self._active_streams)
        self._active_streams.clear()
        for stream in streams:
            with contextlib.suppress(Exception):
                await stream.aclose()
