"""Unit tests for V5.2 VOICE_SPEECH_MODE=fake guards, fake STT/TTS, and StubChatLlm."""

from __future__ import annotations

import asyncio
import math
import struct
from collections.abc import AsyncIterator

import pytest
from google.adk.live import AgentSpokenOutput, AudioChunk, UserSpeechStarted, UserTurnFinished
from google.adk.models.llm_request import LlmRequest
from google.genai import types
from pydantic import ValidationError

from conversation_gateway.config import GatewaySettings, LlmMode, VoiceSpeechMode
from conversation_gateway.security.credentials import validate_startup_guards
from conversation_gateway.stub_llm import StubChatLlm
from conversation_gateway.voice.fake_speech import (
    DEFAULT_FAKE_VOICE_SCRIPT,
    FakeVoiceStt,
    FakeVoiceTts,
)
from riverbend_agent.voice.phrase_bank import PhraseBank
from riverbend_agent.voice.phrases import PhraseKey


def _prod_kwargs() -> dict[str, object]:
    return {
        "app_env": "production",
        "llm_mode": "live",
        "google_genai_use_enterprise": True,
        "google_api_key": None,
        "google_cloud_project": "example-project",
        "google_cloud_location": "us",
        "gcp_region": "us-central1",
        "model_armor_template_id": "riverbend-armor",
        "scheduling_api_url": "https://scheduling-api.internal.example",
        "id_token_audience": "https://scheduling-api.internal.example",
        "hash_hmac_key": "test-hash-hmac-key",
        "session_cookie_key": "test-session-cookie-key",
        "client_ip_mode": "direct_cloud_run",
        "cors_allowed_origins": ["https://chat.riverbend.example"],
        "chat_access_code": "TEST-CODE-0000-0000",
    }


def _local_stub_kwargs(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "app_env": "local",
        "llm_mode": "stub",
        "scheduling_api_url": "http://localhost:8001",
        "hash_hmac_key": "test-hash-hmac-key",
        "session_cookie_key": "test-session-cookie-key",
        "client_ip_mode": "local_peer",
    }
    base.update(overrides)
    return base


def _pcm16_tone(duration_ms: int, *, amplitude: float = 0.25, sample_rate: int = 16_000) -> bytes:
    n_samples = int(sample_rate * duration_ms / 1000)
    samples = [
        int(
            max(-1.0, min(1.0, amplitude * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)))
            * 32767
        )
        for i in range(n_samples)
    ]
    return struct.pack(f"<{n_samples}h", *samples)


def _pcm16_silence(duration_ms: int, *, sample_rate: int = 16_000) -> bytes:
    n_samples = int(sample_rate * duration_ms / 1000)
    return b"\x00\x00" * n_samples


def _frame_chunks(pcm: bytes, chunk_bytes: int = 2048) -> list[types.Blob]:
    return [
        types.Blob(data=pcm[i : i + chunk_bytes], mime_type="audio/pcm;rate=16000")
        for i in range(0, len(pcm), chunk_bytes)
    ]


@pytest.mark.unit
def test_voice_speech_mode_defaults_to_live_and_refuses_fake_outside_local_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 8: VOICE_SPEECH_MODE=fake is refused outside local stub mode or on Cloud Run."""
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)
    prod = GatewaySettings(**_prod_kwargs())  # type: ignore[arg-type]
    assert prod.voice_speech_mode == VoiceSpeechMode.LIVE

    # Refused in production
    with pytest.raises(ValidationError, match="VOICE_SPEECH_MODE"):
        GatewaySettings(**{**_prod_kwargs(), "voice_speech_mode": "fake"})  # type: ignore[arg-type]

    # Refused in APP_ENV=local with LLM_MODE=live
    with pytest.raises(ValidationError, match="VOICE_SPEECH_MODE"):
        GatewaySettings(
            **_local_stub_kwargs(llm_mode=LlmMode.LIVE, voice_speech_mode=VoiceSpeechMode.FAKE)  # type: ignore[arg-type]
        )

    # Refused in APP_ENV=local + LLM_MODE=stub when K_SERVICE is set
    with pytest.raises(ValidationError):
        GatewaySettings(
            **_local_stub_kwargs(  # type: ignore[arg-type]
                k_service="conversation-gateway",
                voice_enabled=True,
                voice_speech_mode=VoiceSpeechMode.FAKE,
            )
        )

    # Mutated settings are also caught by validate_startup_guards
    local_live = GatewaySettings(**_local_stub_kwargs(llm_mode=LlmMode.LIVE))  # type: ignore[arg-type]
    local_live.voice_speech_mode = VoiceSpeechMode.FAKE
    ok, reason = validate_startup_guards(local_live, credential_checker=lambda: True, environ={})
    assert ok is False
    assert reason is not None
    assert "VOICE_SPEECH_MODE" in reason

    # Allowed in local stub mode with no GOOGLE_CLOUD_PROJECT
    allowed = GatewaySettings(
        **_local_stub_kwargs(voice_enabled=True, voice_speech_mode=VoiceSpeechMode.FAKE)  # type: ignore[arg-type]
    )
    assert allowed.voice_enabled is True
    assert allowed.voice_speech_mode == VoiceSpeechMode.FAKE
    assert allowed.google_cloud_project is None
    ok_allowed, reason_allowed = validate_startup_guards(
        allowed,
        credential_checker=lambda: False,
        environ={},
    )
    assert ok_allowed is True
    assert reason_allowed is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fake_voice_stt_detects_onset_and_silence_and_resets_script_per_call() -> None:
    """V5.2 §6: >= 300 ms loud -> onset, >= 500 ms quiet -> next script line, resets per call."""
    stt = FakeVoiceStt()

    async def _run_call(blobs: list[types.Blob]) -> list[object]:
        async def _audio() -> AsyncIterator[types.Blob]:
            for blob in blobs:
                yield blob

        return [event async for event in stt(_audio())]

    # Short loud burst (< 300 ms) + silence produces no events
    short_events = await _run_call(_frame_chunks(_pcm16_tone(192) + _pcm16_silence(640)))
    assert short_events == []

    # Three utterances in one call emit onset + exact scripted booking lines
    three_turns = (
        _pcm16_tone(320)
        + _pcm16_silence(512)
        + _pcm16_tone(320)
        + _pcm16_silence(512)
        + _pcm16_tone(320)
        + _pcm16_silence(512)
    )
    events = await _run_call(_frame_chunks(three_turns))
    assert [type(ev) for ev in events] == [
        UserSpeechStarted,
        UserTurnFinished,
        UserSpeechStarted,
        UserTurnFinished,
        UserSpeechStarted,
        UserTurnFinished,
    ]
    turns = [ev.text for ev in events if isinstance(ev, UserTurnFinished)]
    assert tuple(turns) == DEFAULT_FAKE_VOICE_SCRIPT
    assert turns == [
        "I'd like to book a follow-up",
        "The first one, for Alex Chen, 1988-04-12",
        "Yes",
    ]

    # A second call on the same shared adapter starts again at line 0
    second_call = await _run_call(_frame_chunks(_pcm16_tone(320) + _pcm16_silence(512)))
    second_turns = [ev.text for ev in second_call if isinstance(ev, UserTurnFinished)]
    assert second_turns == ["I'd like to book a follow-up"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fake_voice_tts_emits_quiet_40ms_per_word_tone_and_loads_phrase_bank() -> None:
    """V5.2 §6: Fake TTS generates a quiet 24 kHz tone (40 ms/word), reports text, honors cancel."""
    tts = FakeVoiceTts()
    text = "One two three four five"

    async def _text_iter() -> AsyncIterator[str]:
        yield text

    cancel = asyncio.Event()
    pcm_chunks: list[bytes] = []
    spoken: list[str] = []
    async for event in tts(_text_iter(), cancel=cancel):
        if isinstance(event, AudioChunk):
            assert event.blob.mime_type == "audio/pcm;rate=24000"
            assert event.blob.data is not None
            pcm_chunks.append(bytes(event.blob.data))
        elif isinstance(event, AgentSpokenOutput):
            spoken.append(event.text)

    pcm = b"".join(pcm_chunks)
    # 5 words * 40 ms * 24 samples/ms * 2 bytes/sample = 9,600 bytes
    assert len(pcm) == 5 * 40 * 24 * 2
    assert "".join(spoken) == text
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    peak = max(abs(s) for s in samples) / 32768.0
    assert 0.005 < peak < 0.15

    # Pre-cancelled stream yields nothing
    cancelled = asyncio.Event()
    cancelled.set()
    cancelled_events = [ev async for ev in tts(_text_iter(), cancel=cancelled)]
    assert cancelled_events == []

    # PhraseBank loads cleanly over FakeVoiceTts
    bank = PhraseBank(tts)
    await bank.wait_ready(timeout_seconds=5.0)
    assert bank.is_loaded is True
    greeting = bank.get(PhraseKey.GREETING)
    assert greeting is not None
    assert len(greeting.pcm) > 0
    await bank.aclose()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stub_chat_llm_picks_first_offered_slot_for_the_first_one() -> None:
    """V5.2 §6: StubChatLlm picks the first offered slot for 'the first one' with name + DOB."""
    llm = StubChatLlm()
    offered_slot_ref = "slot-1"
    request = LlmRequest(
        model=llm.model,
        contents=[
            types.Content(
                role="user",
                parts=[types.Part.from_text(text="I'd like to book a follow-up")],
            ),
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc-1",
                            name="find_available_slots",
                            args={"type_id": "follow-up"},
                        )
                    )
                ],
            ),
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id="fc-1",
                            name="find_available_slots",
                            response={
                                "status": "ok",
                                "slots": [
                                    {
                                        "slot_id": "slot:v1:first",
                                        "slot_ref": offered_slot_ref,
                                        "display_label": "Tue Dec 1, 2026, 10:00 AM MST",
                                    },
                                    {
                                        "slot_id": "slot:v1:second",
                                        "slot_ref": "slot-2",
                                        "display_label": "Tue Dec 1, 2026, 10:30 AM MST",
                                    },
                                ],
                            },
                        )
                    )
                ],
            ),
            types.Content(
                role="model",
                parts=[types.Part.from_text(text="Here are upcoming available times.")],
            ),
            types.Content(
                role="user",
                parts=[types.Part.from_text(text="The first one, for Alex Chen, 1988-04-12")],
            ),
        ],
    )

    responses = [resp async for resp in llm.generate_content_async(request, stream=False)]
    assert len(responses) == 1
    parts = responses[0].content.parts if responses[0].content else []
    assert parts
    fc = parts[0].function_call
    assert fc is not None
    assert fc.name == "propose_booking"
    assert fc.args == {
        "slot_ref": offered_slot_ref,
        "patient_name": "Alex Chen",
        "patient_dob": "1988-04-12",
    }
