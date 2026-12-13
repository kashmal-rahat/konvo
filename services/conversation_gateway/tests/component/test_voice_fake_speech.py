"""Component test proving VOICE_SPEECH_MODE=fake starts and books with no GOOGLE_CLOUD_PROJECT."""

from __future__ import annotations

import json
import math
import struct
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.testclient import WebSocketTestSession

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode, VoiceSpeechMode
from conversation_gateway.http.app import create_app
from conversation_gateway.voice import runtime as voice_runtime_mod
from conversation_gateway.voice.protocol import decode_audio_frame
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import (
    build_in_memory_container as build_scheduling_container,
)
from scheduling_api.config import SchedulingApiSettings

DENVER = ZoneInfo("America/Denver")
FROZEN_NOW = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
ORIGIN = "http://localhost:8000"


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
    return b"\x00\x00" * int(sample_rate * duration_ms / 1000)


def _send_utterance(ws: WebSocketTestSession) -> None:
    pcm = _pcm16_tone(320) + _pcm16_silence(512)
    for offset in range(0, len(pcm), 2048):
        ws.send_bytes(pcm[offset : offset + 2048])


def _recv_until(
    ws: WebSocketTestSession,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    max_frames: int = 400,
) -> list[dict[str, Any]]:
    json_msgs: list[dict[str, Any]] = []
    for _ in range(max_frames):
        raw = ws.receive()
        if raw.get("type") == "websocket.close":
            raise AssertionError(f"WebSocket closed early: {raw}")
        if raw.get("bytes") is not None:
            reply_id, pcm = decode_audio_frame(raw["bytes"])
            assert reply_id >= 1
            assert len(pcm) % 2 == 0
            continue
        text = raw.get("text")
        if text is None:
            continue
        msg = json.loads(text)
        json_msgs.append(msg)
        if msg.get("type") == "reply_end":
            ws.send_text(json.dumps({"type": "playback_done", "reply_id": msg["reply_id"]}))
        if predicate(msg):
            return json_msgs
    raise AssertionError(f"Timed out waiting for expected voice event; got {json_msgs[-10:]}")


@pytest.mark.unit
def test_fake_speech_mode_starts_with_no_gcp_project_and_completes_booking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 8: VOICE_SPEECH_MODE=fake never calls live speech/model builders and books over WS."""
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)

    def _forbid(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("Live Vertex AI speech/model builders must not be called in fake mode")

    monkeypatch.setattr(voice_runtime_mod, "build_voice_stt", _forbid)
    monkeypatch.setattr(voice_runtime_mod, "build_voice_tts", _forbid)
    monkeypatch.setattr(voice_runtime_mod, "build_voice_text_model", _forbid)

    clock = FixedClock(FROZEN_NOW)
    sched_settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("test-slot-key-123456"),
        appointment_token_hmac_key=SecretStr("test-appt-key-123456"),
        hash_hmac_key=SecretStr("test-hash-key-123456"),
        trust_local_gateway_headers=True,
        clinic_clock_override=FROZEN_NOW.isoformat(),
    )
    sched_container = build_scheduling_container(settings=sched_settings, clock=clock)
    sched_app = create_scheduling_app(sched_settings, container=sched_container)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=sched_app),
        base_url="http://scheduling-api.test",
    )
    api_client = SchedulingApiClient(
        base_url="http://scheduling-api.test",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
    )

    gw_settings = GatewaySettings(
        app_env="local",
        llm_mode=LlmMode.STUB,
        voice_enabled=True,
        voice_speech_mode=VoiceSpeechMode.FAKE,
        google_cloud_project=None,
        google_cloud_location=None,
        chat_access_mode="disabled",
        scheduling_api_url="http://scheduling-api.test",
        hash_hmac_key=SecretStr("test-hash-key-123456"),
        session_cookie_key=SecretStr("test-cookie-key-123456"),
        client_ip_mode=ClientIpMode.LOCAL_PEER,
        cors_allowed_origins=[ORIGIN],
        cookie_secure=False,
        clinic_clock_override=FROZEN_NOW.isoformat(),
    )
    app = create_app(gw_settings, api_client=api_client, clock=clock)

    with TestClient(app) as client:
        ready_resp = client.get("/health/ready")
        assert ready_resp.status_code == 200

        cfg_resp = client.get("/v1/voice/config")
        assert cfg_resp.status_code == 200
        assert cfg_resp.json() == {"enabled": True}

        sess_resp = client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert sess_resp.status_code == 201

        with client.websocket_connect(
            "/v1/chat/sessions/current/voice",
            headers={"Origin": ORIGIN},
        ) as ws:
            ready_msgs = _recv_until(ws, lambda m: m.get("type") == "ready")
            assert any(m.get("type") == "ready" for m in ready_msgs)

            # Wait for greeting reply_end (auto-acked with playback_done) and Listening state
            _recv_until(ws, lambda m: m.get("type") == "reply_end")
            _recv_until(ws, lambda m: m.get("type") == "state" and m.get("state") == "listening")

            # Turn 1: "I'd like to book a follow-up" -> skip lookup filler, wait for slots reply
            _send_utterance(ws)
            slots_msgs = _recv_until(
                ws,
                lambda m: (
                    m.get("type") == "agent_caption"
                    and m.get("final") is True
                    and "available times" in str(m.get("text", "")).lower()
                ),
            )
            slots_reply_id = slots_msgs[-1]["reply_id"]
            reply_end_idx = next(
                (
                    idx
                    for idx, m in enumerate(slots_msgs)
                    if m.get("type") == "reply_end" and m.get("reply_id") == slots_reply_id
                ),
                None,
            )
            if reply_end_idx is None:
                _recv_until(
                    ws,
                    lambda m: m.get("type") == "reply_end" and m.get("reply_id") == slots_reply_id,
                )
                _recv_until(
                    ws, lambda m: m.get("type") == "state" and m.get("state") == "listening"
                )
            elif not any(
                m.get("type") == "state" and m.get("state") == "listening"
                for m in slots_msgs[reply_end_idx + 1 :]
            ):
                _recv_until(
                    ws, lambda m: m.get("type") == "state" and m.get("state") == "listening"
                )

            # Turn 2: "The first one, for Alex Chen, 1988-04-12" -> proposal + played readback
            _send_utterance(ws)
            turn2_msgs = _recv_until(ws, lambda m: m.get("type") == "proposal")
            proposals = [m for m in turn2_msgs if m.get("type") == "proposal"]
            assert len(proposals) == 1
            assert proposals[0]["summary"]["action_type"] == "book"
            _recv_until(ws, lambda m: m.get("type") == "reply_end")
            _recv_until(ws, lambda m: m.get("type") == "state" and m.get("state") == "listening")

            # Turn 3: "Yes" -> outcome with confirmation_code
            _send_utterance(ws)
            turn3_msgs = _recv_until(ws, lambda m: m.get("type") == "outcome")
            outcomes = [m for m in turn3_msgs if m.get("type") == "outcome"]
            assert len(outcomes) == 1
            outcome = outcomes[0]["outcome"]
            assert outcome["status"] == "succeeded"
            assert outcome["action_type"] == "book"
            code = outcome["confirmation_code"]
            assert isinstance(code, str)
            assert len(code) == 8

            ws.send_text(json.dumps({"type": "end"}))
            _recv_until(ws, lambda m: m.get("type") == "ending")


@pytest.mark.unit
def test_fake_speech_idle_zero_turn_cascade_close_ends_with_error_and_named_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V6 §0.2 (B1): Idle 0-turn STT 1000 OK close reports error/SttSessionClosed."""
    from collections.abc import AsyncGenerator, AsyncIterator

    import structlog
    from google.adk.live import IngressEvent, LiveIngress, UserSpeechStarted
    from google.genai import types as genai_types
    from google.genai.errors import APIError

    class _Idle1000CloseFakeStt(LiveIngress):
        """Mimics GeminiSTT exhausting reconnects with APIError(1000) during idle silence."""

        async def __call__(
            self,
            audio: AsyncIterator[genai_types.Blob],
        ) -> AsyncGenerator[IngressEvent]:
            frames = 0
            async for _blob in audio:
                frames += 1
                if frames < 0:
                    yield UserSpeechStarted()  # pragma: no cover
                if frames >= 3:
                    raise APIError(
                        1000,
                        {"error": {"code": 1000, "message": "Normal closure"}},
                    )

    monkeypatch.setattr(voice_runtime_mod, "FakeVoiceStt", _Idle1000CloseFakeStt)

    clock = FixedClock(FROZEN_NOW)
    sched_settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("test-slot-key-123456"),
        appointment_token_hmac_key=SecretStr("test-appt-key-123456"),
        hash_hmac_key=SecretStr("test-hash-key-123456"),
        trust_local_gateway_headers=True,
        clinic_clock_override=FROZEN_NOW.isoformat(),
    )
    sched_container = build_scheduling_container(settings=sched_settings, clock=clock)
    sched_app = create_scheduling_app(sched_settings, container=sched_container)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=sched_app),
        base_url="http://scheduling-api.test",
    )
    api_client = SchedulingApiClient(
        base_url="http://scheduling-api.test",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
    )

    gw_settings = GatewaySettings(
        app_env="local",
        llm_mode=LlmMode.STUB,
        voice_enabled=True,
        voice_speech_mode=VoiceSpeechMode.FAKE,
        google_cloud_project=None,
        google_cloud_location=None,
        chat_access_mode="disabled",
        scheduling_api_url="http://scheduling-api.test",
        hash_hmac_key=SecretStr("test-hash-key-123456"),
        session_cookie_key=SecretStr("test-cookie-key-123456"),
        client_ip_mode=ClientIpMode.LOCAL_PEER,
        cors_allowed_origins=[ORIGIN],
        cookie_secure=False,
        clinic_clock_override=FROZEN_NOW.isoformat(),
        voice_silence_prompt_seconds=30.0,
        voice_silence_end_seconds=30.0,
    )
    app = create_app(gw_settings, api_client=api_client, clock=clock)

    with structlog.testing.capture_logs() as logs, TestClient(app) as client:
        sess_resp = client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert sess_resp.status_code == 201

        with client.websocket_connect(
            "/v1/chat/sessions/current/voice",
            headers={"Origin": ORIGIN},
        ) as ws:
            _recv_until(ws, lambda m: m.get("type") == "ready")
            _recv_until(ws, lambda m: m.get("type") == "reply_end")
            _recv_until(ws, lambda m: m.get("type") == "state" and m.get("state") == "listening")

            # Stream silent frames with zero speech until STT raises APIError(1000).
            silence = _pcm16_silence(64)
            for _ in range(4):
                ws.send_bytes(silence)

            received_json: list[dict[str, Any]] = []
            close_code: int | None = None
            for _ in range(100):
                raw = ws.receive()
                if raw.get("type") == "websocket.close":
                    close_code = raw.get("code")
                    break
                if raw.get("text") is not None:
                    received_json.append(json.loads(raw["text"]))

            assert close_code == 1011
            assert any(
                m.get("type") == "error" and m.get("code") == "voice_unavailable"
                for m in received_json
            )
            assert any(
                m.get("type") == "ending" and m.get("reason") == "error" for m in received_json
            )

    result_logs = [entry for entry in logs if entry.get("event") == "voice_call_result"]
    assert len(result_logs) == 1
    assert result_logs[0]["result"] == "error"
    assert result_logs[0]["reason"] == "error"
    ended_logs = [entry for entry in logs if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs) == 1
    assert ended_logs[0]["reason"] == "error"
    assert ended_logs[0]["error_type"] == "SttSessionClosed"
