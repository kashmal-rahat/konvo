"""Unit tests for TaggedEgress, ReplyCounter, speech.py builders, and policy/outcomes.py."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from uuid import UUID

import pytest
from google.adk.live import AgentSpokenOutput, AudioChunk, EgressEvent, LiveEgress
from google.genai import types
from pydantic import SecretStr

from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.outcomes import (
    build_outcome_payload,
    format_commit_outcome,
    resolve_commit_action_type,
)
from riverbend_agent.voice.speech import (
    MAX_STT_CUSTOM_VOCABULARY_TERMS,
    build_voice_stt,
    build_voice_tts,
)
from riverbend_agent.voice.tagged_speech import (
    ReplyCounter,
    TaggedEgress,
    parse_audio_mime,
    tag_audio_mime,
)
from riverbend_contracts import PendingActionType

from .fakes import TimedEgress


async def _iter_text(*pieces: str) -> AsyncIterator[str]:
    for piece in pieces:
        yield piece


class _SilentEgress(LiveEgress):
    """Fake egress that yields nothing (simulates a tool-only turn with no audio)."""

    async def __call__(
        self,
        text: AsyncIterator[str],
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent]:
        async for _ in text:
            pass
        if cancel.is_set() and not cancel.is_set():
            yield AgentSpokenOutput(text="")


class _CancellableEgress(LiveEgress):
    """Fake egress that sets cancel mid-stream to verify no ;last=1 chunk is emitted."""

    async def __call__(
        self,
        text: AsyncIterator[str],
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent]:
        async for _ in text:
            yield AudioChunk(
                blob=types.Blob(data=b"\x01\x02" * 48, mime_type="audio/pcm;rate=24000")
            )
            cancel.set()
            return


# --- TaggedEgress & ReplyCounter ------------------------------------------------------------


def test_reply_counter_monotonic_and_phrase_does_not_change_current_reply_id() -> None:
    counter = ReplyCounter()
    assert counter.current_reply_id == 0
    assert counter.highest_reply_id == 0

    assert counter.next_phrase_reply() == 1
    assert counter.current_reply_id == 0
    assert counter.highest_reply_id == 1

    assert counter.next_agent_reply() == 2
    assert counter.current_reply_id == 2
    assert counter.highest_reply_id == 2

    assert counter.next_phrase_reply() == 3
    assert counter.current_reply_id == 2
    assert counter.highest_reply_id == 3

    assert counter.next_agent_reply() == 4
    assert counter.current_reply_id == 4
    assert counter.highest_reply_id == 4


def test_mime_tag_and_parse_roundtrip() -> None:
    tagged = tag_audio_mime("audio/pcm;rate=24000", reply_id=7)
    assert tagged == "audio/pcm;rate=24000;reply=7"
    assert parse_audio_mime(tagged) == (7, False, 24000)

    last_tagged = tag_audio_mime("audio/pcm;rate=24000", reply_id=7, last=True)
    assert last_tagged == "audio/pcm;rate=24000;reply=7;last=1"
    assert parse_audio_mime(last_tagged) == (7, True, 24000)

    assert parse_audio_mime("audio/pcm;rate=16000") == (None, False, 16000)
    assert parse_audio_mime(None) == (None, False, 24000)


async def test_tagged_egress_claims_reply_id_before_reading_text_and_adds_last_silence() -> None:
    counter = ReplyCounter()
    observed_during_text_read: list[int] = []

    async def _observing_text() -> AsyncIterator[str]:
        observed_during_text_read.append(counter.current_reply_id)
        yield "Hello there."

    egress = TaggedEgress(TimedEgress(ms_per_char=1.0), counter=counter)
    cancel = asyncio.Event()
    events = [ev async for ev in egress(_observing_text(), cancel=cancel)]

    assert observed_during_text_read == [1]
    audio_chunks = [ev for ev in events if isinstance(ev, AudioChunk)]
    spoken = [ev for ev in events if isinstance(ev, AgentSpokenOutput)]
    assert len(audio_chunks) >= 2
    assert len(spoken) == 1
    assert spoken[0].text == "Hello there."

    for chunk in audio_chunks[:-1]:
        reply_id, is_last, rate = parse_audio_mime(chunk.blob.mime_type)
        assert reply_id == 1
        assert is_last is False
        assert rate == 24000

    # Last chunk is 20 ms of silence at 24 kHz 16-bit mono = 960 zero bytes with ;last=1.
    last_chunk = audio_chunks[-1]
    assert parse_audio_mime(last_chunk.blob.mime_type) == (1, True, 24000)
    assert last_chunk.blob.data == b"\x00" * 960


async def test_tagged_egress_tool_only_turn_skips_number_and_emits_no_last_chunk() -> None:
    counter = ReplyCounter()
    egress = TaggedEgress(_SilentEgress(), counter=counter)
    events = [ev async for ev in egress(_iter_text(), cancel=asyncio.Event())]
    assert events == []
    assert counter.current_reply_id == 1
    assert counter.highest_reply_id == 1

    # Next reply takes number 2.
    egress2 = TaggedEgress(TimedEgress(ms_per_char=1.0), counter=counter)
    events2 = [ev async for ev in egress2(_iter_text("Done."), cancel=asyncio.Event())]
    audio2 = [ev for ev in events2 if isinstance(ev, AudioChunk)]
    assert parse_audio_mime(audio2[-1].blob.mime_type) == (2, True, 24000)


async def test_tagged_egress_cancelled_reply_omits_last_chunk() -> None:
    counter = ReplyCounter()
    egress = TaggedEgress(_CancellableEgress(), counter=counter)
    cancel = asyncio.Event()
    events = [ev async for ev in egress(_iter_text("Readback."), cancel=cancel)]
    audio_chunks = [ev for ev in events if isinstance(ev, AudioChunk)]
    assert len(audio_chunks) == 1
    assert parse_audio_mime(audio_chunks[0].blob.mime_type) == (1, False, 24000)


# --- AC 13: speech.py without network -------------------------------------------------------


def _local_settings(**overrides: object) -> AgentSettings:
    base: dict[str, object] = {
        "app_env": "local",
        "hash_hmac_key": SecretStr("speech-test-hash-hmac-key-32-bytes!!"),
        "google_cloud_project": "test-project-id",
    }
    base.update(overrides)
    return AgentSettings(**base)  # type: ignore[arg-type]


def test_speech_builders_configure_models_voice_language_vocab_and_vertex_without_network() -> None:
    settings = _local_settings(
        voice_stt_model="gemini-3.5-transcribe-live",
        voice_tts_model="gemini-3.8-flash-lite-tts",
        voice_stt_location="us",
        voice_tts_location="global",
        voice_tts_voice="Aoede",
    )
    vocab = [
        "New Patient Visit",
        "Follow-up Visit",
        "Annual Physical",
        "Specialist Consultation",
        "Aetna",
        "Health First Colorado",
        "Anthem BCBS",
        "Aetna",  # duplicate deduplicated
        "   ",  # blank ignored
    ]

    stt = build_voice_stt(settings, custom_vocabulary=vocab)
    tts = build_voice_tts(settings)

    assert stt._llm.model == "gemini-3.5-transcribe-live"
    assert stt._llm.client_kwargs == {
        "enterprise": True,
        "project": "test-project-id",
        "location": "us",
    }
    transcription = stt._config.input_audio_transcription
    assert transcription is not None
    assert transcription.language_codes == ["en-US"]
    assert transcription.custom_vocabulary == [
        "New Patient Visit",
        "Follow-up Visit",
        "Annual Physical",
        "Specialist Consultation",
        "Aetna",
        "Health First Colorado",
        "Anthem BCBS",
    ]
    assert len(transcription.custom_vocabulary) < 100

    assert tts._llm.model == "gemini-3.8-flash-lite-tts"
    assert tts._llm.client_kwargs == {
        "enterprise": True,
        "project": "test-project-id",
        "location": "global",
    }
    assert tts._config.speech_config == "Aoede"


def test_speech_stt_rejects_100_or_more_vocabulary_terms_and_missing_project() -> None:
    settings = _local_settings()
    # 99 terms allowed
    stt_99 = build_voice_stt(
        settings,
        custom_vocabulary=[f"term-{i}" for i in range(MAX_STT_CUSTOM_VOCABULARY_TERMS)],
    )
    assert stt_99._config.input_audio_transcription is not None
    assert len(stt_99._config.input_audio_transcription.custom_vocabulary or []) == 99

    # 100 terms rejected
    with pytest.raises(ValueError, match="100"):
        build_voice_stt(settings, custom_vocabulary=[f"term-{i}" for i in range(100)])

    # Missing project rejected cleanly
    no_proj = _local_settings(google_cloud_project=None)
    with pytest.raises(ValueError, match="GOOGLE_CLOUD_PROJECT"):
        build_voice_stt(no_proj)
    with pytest.raises(ValueError, match="GOOGLE_CLOUD_PROJECT"):
        build_voice_tts(no_proj)


def test_voice_resume_seconds_setting_default_and_bounds() -> None:
    settings = _local_settings()
    assert settings.voice_resume_seconds == 2.5

    custom = _local_settings(voice_resume_seconds=0.1)
    assert custom.voice_resume_seconds == 0.1


# --- AC 14: policy/outcomes.py --------------------------------------------------------------


def test_policy_outcomes_formats_all_actions_and_builds_voice_payload() -> None:
    appt_id = str(UUID("01930000-0000-7000-8000-000000000201"))
    book_result = {
        "status": "ok",
        "action_type": "book",
        "confirmation_code": "7KQ4M2XD",
        "appointment": {
            "id": appt_id,
            "type_name": "Follow-up Visit",
            "display_time": "Thursday, December 3, 2026 at 9:00 AM MT",
            "confirmation_code": "7KQ4M2XD",
        },
    }
    msg, meta = format_commit_outcome(PendingActionType.BOOK, book_result)
    assert "Booked: Follow-up Visit" in msg
    assert "7KQ4M2XD" in msg
    assert meta == {
        "status": "succeeded",
        "action_type": "book",
        "confirmation_code": "7KQ4M2XD",
        "appointment_id": appt_id,
    }

    payload = build_outcome_payload(book_result)
    assert payload == {**meta, "message": msg}

    assert (
        resolve_commit_action_type({}, {"last_action_outcome": {"action_type": "cancel"}})
        is PendingActionType.CANCEL
    )

    unknown_payload = build_outcome_payload({"status": "unknown", "action_type": "cancel"})
    assert unknown_payload["status"] == "unknown"
    assert unknown_payload["action_type"] == "cancel"
    assert "message" in unknown_payload

    err_payload = build_outcome_payload(
        {"status": "error", "action_type": "book", "code": "slot_unavailable"}
    )
    assert err_payload["status"] == "failed"
    assert err_payload["code"] == "slot_unavailable"
    assert "no longer available" in err_payload["message"]


@dataclass(frozen=True)
class _Cached:
    text: str
    pcm: bytes
    sample_rate: int = 24000


_CACHED = _Cached(text="Call 911 now.", pcm=b"\x07\x00" * 480)


def _lookup(text: str) -> _Cached | None:
    return _CACHED if text == _CACHED.text else None


async def test_tagged_egress_plays_cached_audio_without_calling_tts() -> None:
    tts = TimedEgress(ms_per_char=1.0)
    egress = TaggedEgress(tts, counter=ReplyCounter(), cached_audio=_lookup)
    events = [ev async for ev in egress(_iter_text("Call 911 now."), cancel=asyncio.Event())]

    assert tts.call_count == 0
    audio = [ev for ev in events if isinstance(ev, AudioChunk)]
    assert audio[0].blob.data == _CACHED.pcm
    assert parse_audio_mime(audio[0].blob.mime_type) == (1, False, 24000)
    assert parse_audio_mime(audio[-1].blob.mime_type) == (1, True, 24000)
    assert [ev.text for ev in events if isinstance(ev, AgentSpokenOutput)] == ["Call 911 now."]


async def test_tagged_egress_speaks_text_after_a_cached_phrase_and_other_replies_live() -> None:
    tts = TimedEgress(ms_per_char=1.0)
    egress = TaggedEgress(tts, counter=ReplyCounter(), cached_audio=_lookup)
    cancel = asyncio.Event()
    events = [ev async for ev in egress(_iter_text("Call 911 now.", " Bye."), cancel=cancel)]
    assert tts.reply_pieces == [[" Bye."]]
    assert [ev.text for ev in events if isinstance(ev, AgentSpokenOutput)] == [
        "Call 911 now.",
        " Bye.",
    ]
    other = [ev async for ev in egress(_iter_text("Hello there."), cancel=cancel)]
    assert tts.reply_pieces[-1] == ["Hello there."]
    assert parse_audio_mime(
        [ev for ev in other if isinstance(ev, AudioChunk)][-1].blob.mime_type
    ) == (2, True, 24000)


async def test_tagged_egress_with_cache_says_nothing_when_cancelled_before_text() -> None:
    tts = TimedEgress(ms_per_char=1.0)
    egress = TaggedEgress(tts, counter=ReplyCounter(), cached_audio=_lookup)
    never: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def _waiting_text() -> AsyncIterator[str]:
        yield await never

    cancel = asyncio.Event()
    cancel.set()
    assert [ev async for ev in egress(_waiting_text(), cancel=cancel)] == []
    empty = [ev async for ev in egress(_iter_text(), cancel=asyncio.Event())]
    assert empty == []
    assert tts.call_count == 0
