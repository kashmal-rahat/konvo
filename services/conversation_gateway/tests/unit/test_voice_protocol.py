"""Unit tests for the V4.2 WebSocket voice protocol and audio flood limiter."""

from __future__ import annotations

import json
import struct
from datetime import UTC, datetime
from pathlib import Path

import pytest

from conversation_gateway.voice.protocol import (
    CLOSE_CODE_FOR_ERROR,
    ERROR_CODE_FOR_CLOSE_CODE,
    MAX_CLIENT_JSON_BYTES,
    MAX_UPSTREAM_AUDIO_FRAME_BYTES,
    AudioRateLimiter,
    EndMessage,
    LatencyMessage,
    PlaybackDoneMessage,
    VoiceProtocolError,
    decode_audio_frame,
    encode_audio_frame,
    encode_error_message,
    encode_ready_message,
    encode_voice_event,
    is_loggable_latency_ms,
    parse_client_message,
    validate_audio_frame,
)
from riverbend_agent.voice.events import (
    AgentCaption,
    AudioOut,
    CallEnded,
    CallEnding,
    CallerCaption,
    ClearAudio,
    EndReason,
    Outcome,
    Proposal,
    ReplyEnd,
    StateChanged,
    VoiceCallState,
)
from riverbend_contracts import PendingActionSummary, PendingActionType

FIXTURE_PATH = Path(__file__).resolve().parents[4] / "tests" / "fixtures" / "voice_protocol.json"


def _load_fixture() -> dict[str, object]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


@pytest.mark.unit
def test_protocol_fixture_matches_every_message_type_both_ways() -> None:
    """AC #4: Every §5.4 message type matches tests/fixtures/voice_protocol.json both ways."""
    fixture = _load_fixture()
    client_examples = fixture["client_to_gateway"]
    server_examples = fixture["gateway_to_client"]
    close_codes = fixture["close_codes"]
    binary_example = fixture["binary_audio_down_example"]
    assert isinstance(client_examples, dict)
    assert isinstance(server_examples, dict)
    assert isinstance(close_codes, dict)
    assert isinstance(binary_example, dict)

    # Client -> gateway (all 3 types)
    assert set(client_examples.keys()) == {"playback_done", "latency", "end"}
    parsed_done = parse_client_message(json.dumps(client_examples["playback_done"]))
    assert parsed_done == PlaybackDoneMessage(reply_id=3)

    parsed_latency = parse_client_message(json.dumps(client_examples["latency"]))
    assert parsed_latency == LatencyMessage(reply_id=3, ms=2450)

    parsed_end = parse_client_message(json.dumps(client_examples["end"]))
    assert parsed_end == EndMessage()

    # Gateway -> client (all 10 JSON types)
    assert set(server_examples.keys()) == {
        "ready",
        "state",
        "caller_caption",
        "agent_caption",
        "reply_end",
        "clear",
        "proposal",
        "outcome",
        "ending",
        "error",
    }
    assert encode_ready_message(600) == server_examples["ready"]
    assert encode_voice_event(StateChanged(VoiceCallState.LISTENING)) == server_examples["state"]
    assert (
        encode_voice_event(
            CallerCaption(text="I need a follow-up next Tuesday morning.", final=True)
        )
        == server_examples["caller_caption"]
    )
    assert (
        encode_voice_event(
            AgentCaption(reply_id=2, text="I have Tuesday at ten A M open.", final=True)
        )
        == server_examples["agent_caption"]
    )
    assert encode_voice_event(ReplyEnd(reply_id=2)) == server_examples["reply_end"]
    assert encode_voice_event(ClearAudio()) == server_examples["clear"]

    summary = PendingActionSummary(
        pending_action_id="pa-example-001",
        action_type=PendingActionType.BOOK,
        readback="Book New Patient Visit on Tuesday, Dec 8 at 10:00 AM MT",
        expires_at=datetime(2026, 12, 1, 9, 10, 0, tzinfo=UTC),
        advisory_note=None,
    )
    assert encode_voice_event(Proposal(summary=summary)) == server_examples["proposal"]

    outcome_payload = {
        "status": "succeeded",
        "action_type": "book",
        "confirmation_code": "7KQ4M2XD",
        "appointment_id": "01930000-0000-7000-8000-000000000099",
        "message": (
            "Booked: New Patient Visit, Tuesday, Dec 8 at 10:00 AM MT. Confirmation code 7KQ4M2XD."
        ),
    }
    assert encode_voice_event(Outcome(payload=outcome_payload)) == server_examples["outcome"]
    assert encode_voice_event(CallEnding(EndReason.CALLER_ENDED)) == server_examples["ending"]
    assert (
        encode_error_message(
            "voice_unavailable",
            "Voice isn't available right now. Please type instead.",
        )
        == server_examples["error"]
    )
    assert encode_voice_event(CallEnded(EndReason.CALLER_ENDED)) is None

    # Close code table
    expected_close = {int(code): err for code, err in close_codes.items()}
    assert expected_close == ERROR_CODE_FOR_CLOSE_CODE
    for code, err_code in expected_close.items():
        if err_code is not None:
            assert CLOSE_CODE_FOR_ERROR[err_code] == code

    # Binary downlink frame (4-byte LE uint32 reply_id + PCM)
    pcm = bytes.fromhex(str(binary_example["pcm_hex"]))
    reply_id = int(binary_example["reply_id"])
    encoded_bin = encode_audio_frame(reply_id, pcm)
    assert encoded_bin == bytes.fromhex(str(binary_example["frame_hex"]))
    assert encode_voice_event(AudioOut(reply_id=reply_id, pcm=pcm)) == encoded_bin
    assert decode_audio_frame(encoded_bin) == (reply_id, pcm)
    assert struct.unpack("<I", encoded_bin[:4])[0] == reply_id


@pytest.mark.unit
def test_binary_and_json_validation_rejects_malformed_inputs() -> None:
    """Bad binary lengths, oversized JSON, unknown types, extra fields, and bool-as-int fail."""
    assert validate_audio_frame(b"") == b""
    assert validate_audio_frame(b"\x00" * MAX_UPSTREAM_AUDIO_FRAME_BYTES) == (
        b"\x00" * MAX_UPSTREAM_AUDIO_FRAME_BYTES
    )

    with pytest.raises(VoiceProtocolError, match="size"):
        validate_audio_frame(b"\x00" * (MAX_UPSTREAM_AUDIO_FRAME_BYTES + 2))
    with pytest.raises(VoiceProtocolError, match="odd"):
        validate_audio_frame(b"\x00\x01\x02")

    with pytest.raises(VoiceProtocolError, match="reply_id"):
        encode_audio_frame(-1, b"\x00\x00")
    with pytest.raises(VoiceProtocolError, match="short"):
        decode_audio_frame(b"\x01\x02")

    oversized = json.dumps({"type": "end", "pad": "x" * MAX_CLIENT_JSON_BYTES})
    assert len(oversized.encode("utf-8")) > MAX_CLIENT_JSON_BYTES
    with pytest.raises(VoiceProtocolError, match="size"):
        parse_client_message(oversized)

    bad_payloads = [
        "not json",
        "[]",
        "{}",
        json.dumps({"type": "unknown_msg"}),
        json.dumps({"type": "end", "extra": 1}),
        json.dumps({"type": "playback_done"}),
        json.dumps({"type": "playback_done", "reply_id": 0}),
        json.dumps({"type": "playback_done", "reply_id": True}),
        json.dumps({"type": "playback_done", "reply_id": "1"}),
        json.dumps({"type": "playback_done", "reply_id": 1, "extra": True}),
        json.dumps({"type": "latency", "reply_id": 1}),
        json.dumps({"type": "latency", "reply_id": True, "ms": 100}),
        json.dumps({"type": "latency", "reply_id": 1, "ms": True}),
        json.dumps({"type": "latency", "reply_id": 1, "ms": "100"}),
        json.dumps({"type": "latency", "reply_id": 1, "ms": 100, "extra": 1}),
    ]
    for raw in bad_payloads:
        with pytest.raises(VoiceProtocolError):
            parse_client_message(raw)

    assert is_loggable_latency_ms(0.0) is True
    assert is_loggable_latency_ms(2450.5) is True
    assert is_loggable_latency_ms(60_000.0) is True
    assert is_loggable_latency_ms(-0.1) is False
    assert is_loggable_latency_ms(60_000.1) is False
    assert is_loggable_latency_ms(float("nan")) is False
    assert is_loggable_latency_ms(float("inf")) is False


@pytest.mark.unit
def test_audio_rate_limiter_allows_1_5x_and_5s_burst_and_rejects_flood() -> None:
    """Allows 5 s burst and <=1.5x sustained audio; rejects floods exceeding them."""
    now = [100.0]
    limiter = AudioRateLimiter(monotonic_fn=lambda: now[0])

    # Instant 5 s burst at 16 kHz PCM16LE (160,000 bytes = 25 * 6,400 bytes) passes.
    for _ in range(25):
        assert limiter.allow(6400) is True

    # One more frame immediately overflows the 5 s burst.
    assert limiter.allow(2048) is False

    # Refill for 10 s -> bucket full again; sustained 1.5x (48,000 B/s) passes indefinitely.
    now[0] += 10.0
    for _ in range(20):
        now[0] += 0.1
        assert limiter.allow(4800) is True

    # Sustained 2.0x (64,000 B/s) drains the 160,000 B bucket in 10 s and fails.
    rejected = False
    for _ in range(120):
        now[0] += 0.1
        if not limiter.allow(6400):
            rejected = True
            break
    assert rejected is True
