"""V6 (Part 2 voice): measure deployed Cloud Run voice gateway with synthetic audio.

Drives the deployed ``conversation-gateway`` HTTP + WebSocket routes using synthetic 16 kHz PCM
rendered locally with macOS ``say`` and streamed in real-time 64 ms (2,048-byte) frames. Never
hard-codes project IDs, URLs, or access codes; reads ``--base-url`` and ``CHAT_ACCESS_CODE``
from the environment and never prints the access code.

Modes (selectable via ``--mode``):
  text-smoke   Verify /health/ready, /v1/voice/config, session creation, and one text SSE turn.
  booking      Complete one end-to-end voice booking (slots -> propose -> readback -> yes -> code).
  latency      Run 30 tool turns + 30 direct turns across voice calls, reporting p50/p95 from the
               last voiced sample sent to the first audio frame received (any audio & non-filler).
  cold-start   Open a voice call against a zero-instance deployment and measure time to greeting
               (retrying once if the first call hits voice_unavailable while PhraseBank loads).
  concurrency  Run 4 concurrent voice calls + 1 concurrent text chat session simultaneously.
               Note: Run with ``gateway_max_instances = 1`` (or verify identical Cloud Logging
               ``labels.instanceId`` across all 4 calls) so all 4 calls land on one instance.
  shutdown     Drive a booking to readback, send the confirming spoken "yes" right before a
               revision rollout / SIGTERM, and record write completion, close code (1012), and
               elapsed time against Cloud Run's 10 s SIGTERM window.
  long-call    Hold one voice call alive past the 480 s STT rotation until its own 600 s limit.

Cloud Logging & Cloud Monitoring queries for V6 §4 figures collected server-side
(replace $PROJECT with the single GCP project ID, never hard-coded in repo files):

  1. Real Model Armor latency (p50/p95 from jsonPayload.duration_ms):
     resource.type="cloud_run_revision"
     AND resource.labels.service_name="conversation-gateway"
     AND jsonPayload.event="model_armor_latency"

  2. Voice screening stage latency (p50/p95 from jsonPayload.duration_ms):
     resource.type="cloud_run_revision"
     AND resource.labels.service_name="conversation-gateway"
     AND jsonPayload.event="voice_screening_latency"

  3. Cold start PhraseBank readiness vs full load (jsonPayload.duration_ms):
     resource.type="cloud_run_revision"
     AND resource.labels.service_name="conversation-gateway"
     AND (jsonPayload.event="voice_phrase_bank_ready"
          OR jsonPayload.event="voice_phrase_bank_loaded")

  4. Per-phrase synthesis timing (jsonPayload.phrase_key, duration_ms, attempts):
     resource.type="cloud_run_revision"
     AND resource.labels.service_name="conversation-gateway"
     AND jsonPayload.event="voice_phrase_synthesized"

  5. Single-instance verification & shutdown error-ratio exclusion (labels.instanceId, result):
     resource.type="cloud_run_revision"
     AND resource.labels.service_name="conversation-gateway"
     AND jsonPayload.event="voice_call_result"

  6. Instance CPU and memory utilization during 4 concurrent calls (Cloud Monitoring filters):
     metric.type="run.googleapis.com/container/cpu/utilizations"
       AND resource.type="cloud_run_revision"
       AND resource.labels.service_name="conversation-gateway"
     metric.type="run.googleapis.com/container/memory/utilizations"
       AND resource.type="cloud_run_revision"
       AND resource.labels.service_name="conversation-gateway"
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import shutil
import struct
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import websockets
from websockets.exceptions import ConnectionClosed

SAMPLE_RATE = 16_000
FRAME_MS = 64
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 1024 samples
FRAME_BYTES = FRAME_SAMPLES * 2  # 2048 bytes (protocol default)
SILENCE_FRAME = b"\x00" * FRAME_BYTES

# Trim trailing near-silence from macOS say output so eos marks the last voiced sample.
VOICE_AMPLITUDE_THRESHOLD = 200
TURN_TIMEOUT_S = 25.0

TOOL_UTTERANCES: tuple[tuple[str, str], ...] = (
    ("parking", "Where do I park?"),
    ("hours", "What are your office hours?"),
    ("insurance", "Do you take Aetna insurance?"),
)
DIRECT_UTTERANCES: tuple[tuple[str, str], ...] = (
    ("thanks1", "Okay, thank you."),
    ("thanks2", "Got it, thanks."),
    ("thanks3", "That is helpful, thank you."),
)
BOOKING_UTTERANCES: dict[str, str] = {
    "ask_slots": "I'd like to book a follow-up visit tomorrow morning.",
    "give_info": (
        "The first one, please. My name is Jordan Ellis, "
        "date of birth March fourth, nineteen eighty seven."
    ),
    "confirm_yes": "Yes, book it please.",
}
LONG_CALL_UTTERANCE = "Yes, I am still here."


def _now() -> float:
    return time.perf_counter()


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


def _format_stats(label: str, values: list[float]) -> str:
    if not values:
        return f"  {label:<44} n=0"
    return (
        f"  {label:<44} n={len(values):2d} "
        f"min={min(values):6.0f} p50={_percentile(values, 50):6.0f} "
        f"p95={_percentile(values, 95):6.0f} max={max(values):6.0f} ms"
    )


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise RuntimeError(f"Required macOS audio tool not found on PATH: {name}")
    return path


def _synthesize_pcm(text: str, workdir: Path, name: str) -> bytes:
    """Render ``text`` to 16 kHz PCM16LE mono via macOS say + afconvert, trimmed to voiced tail."""
    say_bin = _require_tool("say")
    afconvert_bin = _require_tool("afconvert")
    aiff_path = workdir / f"{name}.aiff"
    wav_path = workdir / f"{name}.wav"
    subprocess.run([say_bin, "-o", str(aiff_path), text], check=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [
            afconvert_bin,
            "-f",
            "WAVE",
            "-d",
            f"LEI16@{SAMPLE_RATE}",
            "-c",
            "1",
            str(aiff_path),
            str(wav_path),
        ],
        check=True,
    )
    with wave.open(str(wav_path), "rb") as wf:
        raw = wf.readframes(wf.getnframes())

    n_samples = len(raw) // 2
    samples = struct.unpack(f"<{n_samples}h", raw)
    last_voiced = n_samples - 1
    while last_voiced > 0 and abs(samples[last_voiced]) < VOICE_AMPLITUDE_THRESHOLD:
        last_voiced -= 1
    trimmed_end = min(len(raw), (last_voiced + 1) * 2)
    return raw[:trimmed_end]


def _ws_url_for(base_url: str) -> str:
    parsed = urlparse(base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}/v1/chat/sessions/current/voice"


def _origin_for(base_url: str) -> str:
    parsed = urlparse(base_url)
    return f"{parsed.scheme}://{parsed.netloc}"


async def _create_session(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    access_code: str,
) -> tuple[str, str]:
    """Create a gateway chat session and return (session_id, cookie_header)."""
    origin = _origin_for(base_url)
    body: dict[str, Any] = {"access_code": access_code} if access_code else {}
    resp = await client.post(
        f"{base_url}/v1/chat/sessions",
        headers={"Origin": origin, "Content-Type": "application/json"},
        json=body,
    )
    if resp.status_code != 201:
        raise RuntimeError(f"POST /v1/chat/sessions failed: HTTP {resp.status_code}")
    set_cookie = resp.headers.get("set-cookie", "")
    cookie_pair = set_cookie.split(";", 1)[0].strip()
    if not cookie_pair:
        raise RuntimeError("Missing session cookie on /v1/chat/sessions response")
    data = resp.json()
    if data.get("session_active") is not True:
        raise RuntimeError(f"Unexpected /v1/chat/sessions payload: {sorted(data)}")
    return "active", cookie_pair


async def _run_text_turn(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    cookie: str,
    text: str,
) -> tuple[float, str, dict[str, Any]]:
    """Send one text SSE turn and return (elapsed_ms, reply_text, done_payload)."""
    origin = _origin_for(base_url)
    started = _now()
    tokens: list[str] = []
    done_payload: dict[str, Any] = {}
    event_name = ""
    async with client.stream(
        "POST",
        f"{base_url}/v1/chat/sessions/current/messages",
        headers={
            "Origin": origin,
            "Cookie": cookie,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        json={"text": text},
        timeout=60.0,
    ) as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"Text message failed: HTTP {resp.status_code}")
        async for line in resp.aiter_lines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                payload = json.loads(line.split(":", 1)[1].strip())
                if event_name == "token":
                    tokens.append(str(payload.get("text", payload.get("delta", ""))))
                elif event_name == "done":
                    done_payload = payload
    return (_now() - started) * 1000.0, "".join(tokens), done_payload


@dataclass
class _TurnResult:
    eos_to_first_audio_ms: float | None = None
    eos_to_non_filler_ms: float | None = None
    first_was_filler: bool = False
    reply_id: int | None = None
    caption: str = ""
    saw_proposal: bool = False
    outcome: dict[str, Any] | None = None
    ending_reason: str | None = None


@dataclass
class _VoiceWsClient:
    """Async helper driving one deployed voice WebSocket with real-time PCM framing."""

    base_url: str
    cookie: str
    ws: Any = None
    _recv_task: asyncio.Task[None] | None = None
    _silence_task: asyncio.Task[None] | None = None
    _sending_speech: bool = False
    _events: asyncio.Queue[tuple[str, Any]] = field(default_factory=asyncio.Queue)
    _close_code: int | None = None
    _close_reason: str = ""
    _errors: list[dict[str, Any]] = field(default_factory=list)
    _ready_max_seconds: int | None = None
    _opened_at: float = 0.0
    _instance_id: str | None = None

    def _require_ws(self) -> Any:  # noqa: ANN401
        if self.ws is None:
            raise RuntimeError("WebSocket is not connected")
        return self.ws

    async def connect(self) -> None:
        self._opened_at = _now()
        ws_url = _ws_url_for(self.base_url)
        origin = _origin_for(self.base_url)
        self.ws = await websockets.connect(
            ws_url,
            origin=websockets.Origin(origin),
            additional_headers={"Cookie": self.cookie},
            open_timeout=30.0,
            close_timeout=15.0,
            max_size=1_048_576,
        )
        resp_headers = getattr(getattr(self.ws, "response", None), "headers", None)
        if resp_headers is not None:
            self._instance_id = (
                resp_headers.get("x-cloud-run-instance-id")
                or resp_headers.get("x-instance-id")
                or None
            )
        self._recv_task = asyncio.create_task(self._recv_loop())
        self._silence_task = asyncio.create_task(self._silence_pump())

    async def _recv_loop(self) -> None:
        ws = self._require_ws()
        try:
            async for message in ws:
                ts = _now()
                if isinstance(message, bytes):
                    reply_id = struct.unpack("<I", message[:4])[0]
                    await self._events.put(("audio", (ts, reply_id, len(message) - 4)))
                else:
                    payload = json.loads(message)
                    msg_type = str(payload.get("type", ""))
                    if msg_type == "ready":
                        self._ready_max_seconds = int(payload.get("max_seconds", 0))
                    elif msg_type == "error":
                        self._errors.append(payload)
                    await self._events.put(("json", (ts, payload)))
        except ConnectionClosed as exc:
            self._close_code = exc.rcvd.code if exc.rcvd else 1006
            self._close_reason = exc.rcvd.reason if exc.rcvd else ""
        finally:
            if self._close_code is None and ws.close_code is not None:
                self._close_code = ws.close_code
            await self._events.put(("closed", (_now(), self._close_code)))

    async def _silence_pump(self) -> None:
        ws = self._require_ws()
        try:
            while True:
                await asyncio.sleep(FRAME_MS / 1000.0)
                if not self._sending_speech:
                    await ws.send(SILENCE_FRAME)
        except (asyncio.CancelledError, ConnectionClosed, OSError):
            return

    async def send_playback_done(self, reply_id: int) -> None:
        ws = self._require_ws()
        with contextlib.suppress(ConnectionClosed, OSError):
            await ws.send(json.dumps({"type": "playback_done", "reply_id": reply_id}))

    async def send_latency(self, reply_id: int, ms: float) -> None:
        ws = self._require_ws()
        with contextlib.suppress(ConnectionClosed, OSError):
            await ws.send(json.dumps({"type": "latency", "reply_id": reply_id, "ms": round(ms, 1)}))

    async def wait_greeting(self, *, timeout_s: float = 20.0) -> tuple[float | None, int | None]:
        """Wait for greeting audio and reply_end, ack playback_done, return (ms, reply_id)."""
        deadline = _now() + timeout_s
        first_audio_ms: float | None = None
        greeting_reply_id: int | None = None
        while _now() < deadline:
            kind, data = await asyncio.wait_for(
                self._events.get(),
                timeout=max(0.1, deadline - _now()),
            )
            if kind == "closed":
                return first_audio_ms, greeting_reply_id
            if kind == "audio":
                ts, rid, _nbytes = data
                if first_audio_ms is None:
                    first_audio_ms = (ts - self._opened_at) * 1000.0
                    greeting_reply_id = rid
            elif kind == "json":
                _ts, payload = data
                if payload.get("type") == "reply_end":
                    rid = int(payload["reply_id"])
                    await self.send_playback_done(rid)
                    return first_audio_ms, rid
        raise TimeoutError("Timed out waiting for greeting reply_end")

    async def send_speech(self, pcm: bytes) -> float:
        """Stream ``pcm`` in 64 ms (2,048-byte) frames while pausing silence; return eos time."""
        ws = self._require_ws()
        while not self._events.empty():
            kind, _data = self._events.get_nowait()
            if kind == "closed":
                raise RuntimeError(f"WebSocket closed before speaking (code={self._close_code})")

        self._sending_speech = True
        try:
            for offset in range(0, len(pcm), FRAME_BYTES):
                chunk = pcm[offset : offset + FRAME_BYTES]
                if len(chunk) < FRAME_BYTES:
                    chunk = chunk + b"\x00" * (FRAME_BYTES - len(chunk))
                await ws.send(chunk)
                await asyncio.sleep(FRAME_MS / 1000.0)
            return _now()
        finally:
            self._sending_speech = False

    async def say_and_wait_reply(
        self,
        pcm: bytes,
        *,
        expect_tool: bool = False,
        timeout_s: float = TURN_TIMEOUT_S,
    ) -> _TurnResult:
        """Stream ``pcm`` at 64 ms cadence, measure eos -> first audio, ack playback_done."""
        _ = expect_tool  # completion is driven by server state returning to listening
        eos_ts = await self.send_speech(pcm)

        res = _TurnResult()
        deadline = eos_ts + timeout_s
        reply_first_audio_ms: dict[int, float] = {}
        reply_order: list[int] = []
        reply_captions: dict[int, str] = {}
        ended_replies: set[int] = set()

        while _now() < deadline:
            kind, data = await asyncio.wait_for(
                self._events.get(),
                timeout=max(0.1, deadline - _now()),
            )
            if kind == "closed":
                break
            if kind == "audio":
                ts, rid, _nbytes = data
                if rid not in reply_first_audio_ms:
                    elapsed_ms = (ts - eos_ts) * 1000.0
                    reply_first_audio_ms[rid] = elapsed_ms
                    reply_order.append(rid)
                    if res.eos_to_first_audio_ms is None:
                        res.eos_to_first_audio_ms = elapsed_ms
                        res.reply_id = rid
                        await self.send_latency(rid, elapsed_ms)
                continue

            _ts, payload = data
            msg_type = payload.get("type")
            if msg_type == "state":
                if payload.get("state") == "listening" and ended_replies:
                    break
            elif msg_type == "proposal":
                res.saw_proposal = True
            elif msg_type == "outcome":
                res.outcome = payload.get("outcome")
            elif msg_type == "agent_caption" and payload.get("final") is True:
                rid = int(payload.get("reply_id", 0))
                reply_captions[rid] = str(payload.get("text", ""))
            elif msg_type == "reply_end":
                rid = int(payload["reply_id"])
                ended_replies.add(rid)
                await self.send_playback_done(rid)
            elif msg_type == "ending":
                res.ending_reason = str(payload.get("reason", ""))
                break

        if reply_order:
            final_rid = reply_order[-1]
            res.first_was_filler = len(reply_order) > 1
            res.eos_to_non_filler_ms = reply_first_audio_ms[final_rid]
            res.caption = reply_captions.get(final_rid, "")

        return res

    async def end_call(self) -> int | None:
        if self._silence_task is not None and not self._silence_task.done():
            self._silence_task.cancel()
        if self.ws is not None:
            with contextlib.suppress(ConnectionClosed, OSError):
                await self.ws.send(json.dumps({"type": "end"}))
        if self._recv_task is not None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait_for(self._recv_task, timeout=15.0)
        if self._silence_task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._silence_task
        return self._close_code


async def _mode_text_smoke(base_url: str, access_code: str) -> None:
    print("=== Mode: text-smoke ===")
    async with httpx.AsyncClient(timeout=30.0) as client:
        ready = await client.get(f"{base_url}/health/ready")
        cfg = await client.get(f"{base_url}/v1/voice/config")
        print(f"  /health/ready: HTTP {ready.status_code} {ready.text}")
        print(f"  /v1/voice/config: HTTP {cfg.status_code} {cfg.text}")
        _, cookie = await _create_session(client, base_url=base_url, access_code=access_code)
        ms, reply, done = await _run_text_turn(
            client,
            base_url=base_url,
            cookie=cookie,
            text="Where do I park?",
        )
        print(f"  text turn: {ms:.0f} ms | done_keys={sorted(done)} | reply={reply[:90]!r}")


async def _mode_booking(base_url: str, access_code: str, clips: dict[str, bytes]) -> None:
    print("=== Mode: booking ===")
    async with httpx.AsyncClient(timeout=30.0) as client:
        _, cookie = await _create_session(client, base_url=base_url, access_code=access_code)
        ws_client = _VoiceWsClient(base_url=base_url, cookie=cookie)
        await ws_client.connect()
        try:
            g_ms, g_rid = await ws_client.wait_greeting()
            if g_ms is not None:
                print(f"  greeting: first_audio={g_ms:.0f} ms reply_id={g_rid}")
            else:
                print(f"  greeting failed: errors={ws_client._errors}")
            t1 = await ws_client.say_and_wait_reply(clips["ask_slots"], expect_tool=True)
            print(
                f"  turn 1 (slots): first={t1.eos_to_first_audio_ms} "
                f"non_filler={t1.eos_to_non_filler_ms} caption={t1.caption[:70]!r}"
            )
            t2 = await ws_client.say_and_wait_reply(clips["give_info"], expect_tool=False)
            print(
                f"  turn 2 (propose): first={t2.eos_to_first_audio_ms} "
                f"proposal={t2.saw_proposal} caption={t2.caption[:70]!r}"
            )
            t3 = await ws_client.say_and_wait_reply(clips["confirm_yes"], expect_tool=True)
            outcome_summary = None
            if t3.outcome:
                code = str(t3.outcome.get("confirmation_code", ""))
                outcome_summary = {
                    "status": t3.outcome.get("status"),
                    "action_type": t3.outcome.get("action_type"),
                    "code_len": len(code),
                    "code_last4": code[-4:] if len(code) >= 4 else "",
                }
            print(
                f"  turn 3 (commit): first={t3.eos_to_first_audio_ms} "
                f"non_filler={t3.eos_to_non_filler_ms} outcome={outcome_summary}"
            )
        finally:
            close_code = await ws_client.end_call()
            print(f"  close_code={close_code} errors={ws_client._errors}")


async def _mode_latency(
    base_url: str,
    access_code: str,
    clips: dict[str, bytes],
    *,
    pairs: int = 30,
) -> None:
    print(f"=== Mode: latency ({pairs} tool turns + {pairs} direct turns) ===")
    tool_first: list[float] = []
    tool_non_filler: list[float] = []
    direct_first: list[float] = []
    pairs_per_call = 10
    calls_needed = math.ceil(pairs / pairs_per_call)

    async with httpx.AsyncClient(timeout=30.0) as client:
        done_pairs = 0
        for call_idx in range(calls_needed):
            _, cookie = await _create_session(client, base_url=base_url, access_code=access_code)
            ws_client = _VoiceWsClient(base_url=base_url, cookie=cookie)
            await ws_client.connect()
            try:
                g_ms, _ = await ws_client.wait_greeting()
                if g_ms is None:
                    print(f"  call {call_idx}: greeting failed {ws_client._errors}")
                    continue
                print(f"  call {call_idx}: greeting={g_ms:.0f} ms")
                for _ in range(min(pairs_per_call, pairs - done_pairs)):
                    tool_key, _ = TOOL_UTTERANCES[done_pairs % len(TOOL_UTTERANCES)]
                    direct_key, _ = DIRECT_UTTERANCES[done_pairs % len(DIRECT_UTTERANCES)]

                    tr_tool = await ws_client.say_and_wait_reply(clips[tool_key], expect_tool=True)
                    if tr_tool.eos_to_first_audio_ms is not None:
                        tool_first.append(tr_tool.eos_to_first_audio_ms)
                    if tr_tool.eos_to_non_filler_ms is not None:
                        tool_non_filler.append(tr_tool.eos_to_non_filler_ms)
                    t_first = tr_tool.eos_to_first_audio_ms or -1.0
                    t_non = tr_tool.eos_to_non_filler_ms or -1.0
                    print(
                        f"  [{done_pairs:02d}] tool({tool_key:<9}) first={t_first:6.0f} "
                        f"non_filler={t_non:6.0f} filler={tr_tool.first_was_filler} "
                        f"caption={tr_tool.caption[:45]!r}"
                    )

                    tr_direct = await ws_client.say_and_wait_reply(
                        clips[direct_key], expect_tool=False
                    )
                    if tr_direct.eos_to_first_audio_ms is not None:
                        direct_first.append(tr_direct.eos_to_first_audio_ms)
                    d_first = tr_direct.eos_to_first_audio_ms or -1.0
                    print(
                        f"  [{done_pairs:02d}] direct({direct_key:<7}) first={d_first:6.0f} "
                        f"caption={tr_direct.caption[:45]!r}"
                    )
                    done_pairs += 1
            finally:
                await ws_client.end_call()

    print("\n--- Latency Summary (eos -> first audio received) ---")
    print(_format_stats("tool turn -> first audio (incl. filler)", tool_first))
    print(_format_stats("tool turn -> first non-filler audio", tool_non_filler))
    print(_format_stats("direct turn -> first audio", direct_first))


async def _mode_cold_start(base_url: str, access_code: str) -> None:
    print("=== Mode: cold-start ===")
    async with httpx.AsyncClient(timeout=30.0) as client:
        t0 = _now()
        _, cookie = await _create_session(client, base_url=base_url, access_code=access_code)
        session_ms = (_now() - t0) * 1000.0
        print(f"  session created: {session_ms:.0f} ms")

        for attempt in range(1, 7):
            ws_client = _VoiceWsClient(base_url=base_url, cookie=cookie)
            attempt_start = _now()
            await ws_client.connect()
            try:
                g_ms, g_rid = await ws_client.wait_greeting(timeout_s=20.0)
                total_from_start = (_now() - t0) * 1000.0
                if g_ms is not None:
                    print(
                        f"  attempt {attempt}: OK greeting_from_ws={g_ms:.0f} ms "
                        f"total_from_cold_req={total_from_start:.0f} ms reply_id={g_rid}"
                    )
                    return
                elapsed_ms = (_now() - attempt_start) * 1000.0
                print(
                    f"  attempt {attempt}: FAILED ({elapsed_ms:.0f} ms) "
                    f"close={ws_client._close_code} errors={ws_client._errors}"
                )
            finally:
                await ws_client.end_call()
            await asyncio.sleep(2.0)


async def _mode_concurrency(base_url: str, access_code: str, clips: dict[str, bytes]) -> None:
    print("=== Mode: concurrency (4 voice calls + 1 text chat simultaneously) ===")
    print(
        "  note: run with gateway_max_instances = 1 (or verify matching labels.instanceId in "
        "Cloud Logging voice_call_result entries) so all 4 calls land on one instance."
    )
    async with httpx.AsyncClient(timeout=60.0) as client:
        voice_cookies = [
            (await _create_session(client, base_url=base_url, access_code=access_code))[1]
            for _ in range(4)
        ]
        _, text_cookie = await _create_session(client, base_url=base_url, access_code=access_code)

        async def _one_voice(idx: int, cookie: str) -> dict[str, Any]:
            ws_client = _VoiceWsClient(base_url=base_url, cookie=cookie)
            await ws_client.connect()
            try:
                g_ms, _ = await ws_client.wait_greeting()
                t1 = await ws_client.say_and_wait_reply(clips["parking"], expect_tool=True)
                t2 = await ws_client.say_and_wait_reply(clips["thanks1"], expect_tool=False)
                return {
                    "idx": idx,
                    "instance_id": (
                        ws_client._instance_id
                        or "not-in-headers (check Cloud Logging labels.instanceId)"
                    ),
                    "greeting_ms": round(g_ms, 1) if g_ms else None,
                    "tool_first_ms": (
                        round(t1.eos_to_first_audio_ms, 1) if t1.eos_to_first_audio_ms else None
                    ),
                    "tool_non_filler_ms": (
                        round(t1.eos_to_non_filler_ms, 1) if t1.eos_to_non_filler_ms else None
                    ),
                    "direct_ms": (
                        round(t2.eos_to_first_audio_ms, 1) if t2.eos_to_first_audio_ms else None
                    ),
                    "errors": ws_client._errors,
                }
            finally:
                await ws_client.end_call()

        async def _text_worker() -> list[float]:
            times: list[float] = []
            for prompt in ("Where do I park?", "What are your hours?"):
                ms, _reply, _done = await _run_text_turn(
                    client,
                    base_url=base_url,
                    cookie=text_cookie,
                    text=prompt,
                )
                times.append(round(ms, 1))
            return times

        voice_results, text_times = await asyncio.gather(
            asyncio.gather(*(_one_voice(i, c) for i, c in enumerate(voice_cookies))),
            _text_worker(),
        )
        for item in voice_results:
            print(f"  voice[{item['idx']}]: {item}")
        print(f"  concurrent text chat turns (ms): {text_times}")


async def _mode_shutdown(
    base_url: str,
    access_code: str,
    clips: dict[str, bytes],
    *,
    hold_seconds: int = 120,
    yes_delay_seconds: float = 0.0,
) -> None:
    print(
        f"=== Mode: shutdown (write in progress during SIGTERM / rollout, "
        f"hold up to {hold_seconds} s) ==="
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        _, cookie = await _create_session(client, base_url=base_url, access_code=access_code)
        ws_client = _VoiceWsClient(base_url=base_url, cookie=cookie)
        await ws_client.connect()
        try:
            g_ms, _ = await ws_client.wait_greeting()
            g_str = f"{g_ms:.0f} ms" if g_ms is not None else "failed"
            print(f"  step 1 greeting={g_str}", flush=True)

            t1 = await ws_client.say_and_wait_reply(clips["ask_slots"], expect_tool=True)
            print(f"  step 2 slots caption={t1.caption[:70]!r}", flush=True)

            t2 = await ws_client.say_and_wait_reply(clips["give_info"], expect_tool=True)
            print(
                f"  step 3 proposal={t2.saw_proposal} caption={t2.caption[:70]!r}",
                flush=True,
            )
            if not t2.saw_proposal:
                print("  WARNING: proposal was not received; aborting shutdown write test.")
                return

            if yes_delay_seconds > 0.0:
                print(
                    f"  waiting {yes_delay_seconds:.1f} s before sending confirming 'yes' "
                    "(start Cloud Run deploy / SIGTERM so it lands during commit)...",
                    flush=True,
                )
                await asyncio.sleep(yes_delay_seconds)

            print(
                "  step 4 sending confirming 'yes' now — trigger deploy / SIGTERM immediately!",
                flush=True,
            )
            yes_sent_at = await ws_client.send_speech(clips["confirm_yes"])
            outcome_payload: dict[str, Any] | None = None
            outcome_elapsed_s: float | None = None
            close_elapsed_s: float | None = None

            deadline = _now() + hold_seconds
            while _now() < deadline:
                try:
                    kind, data = await asyncio.wait_for(ws_client._events.get(), timeout=2.0)
                except TimeoutError:
                    continue
                if kind == "closed":
                    close_elapsed_s = _now() - yes_sent_at
                    print(
                        f"  socket closed: code={ws_client._close_code} "
                        f"reason={ws_client._close_reason!r} "
                        f"elapsed_from_yes={close_elapsed_s:.2f} s",
                        flush=True,
                    )
                    break
                if kind == "json":
                    ts, payload = data
                    msg_type = payload.get("type")
                    if msg_type == "outcome":
                        outcome_payload = payload.get("outcome")
                        outcome_elapsed_s = ts - yes_sent_at
                        status = (outcome_payload or {}).get("status")
                        code_val = str((outcome_payload or {}).get("confirmation_code") or "")
                        masked_code = f"****-{code_val[-4:]}" if len(code_val) >= 4 else "(none)"
                        print(
                            f"  write outcome received: status={status} code={masked_code} "
                            f"elapsed_from_yes={outcome_elapsed_s:.2f} s "
                            f"within_10s_sigterm_window={outcome_elapsed_s <= 10.0}",
                            flush=True,
                        )
                    elif msg_type in ("ending", "error"):
                        print(f"  event ({ts - yes_sent_at:.2f} s from yes): {payload}", flush=True)

            outcome_s = round(outcome_elapsed_s, 2) if outcome_elapsed_s is not None else None
            close_s = round(close_elapsed_s, 2) if close_elapsed_s is not None else None
            print(
                f"  summary: write_finished={outcome_payload is not None} "
                f"outcome_status={(outcome_payload or {}).get('status')} "
                f"outcome_elapsed_s={outcome_s} "
                f"close_code={ws_client._close_code} "
                f"close_elapsed_s={close_s} "
                f"within_10s_window={(outcome_elapsed_s is not None and outcome_elapsed_s <= 10.0)}"
            )
            print(
                "  verify in Cloud Logging: voice_call_result has result='disconnected' "
                "(excluded from voice_call_error_rate alert)."
            )
        finally:
            await ws_client.end_call()


async def _mode_long_call(base_url: str, access_code: str, clips: dict[str, bytes]) -> None:
    print("=== Mode: long-call (10-minute call crossing 480 s STT rotation to 600 s limit) ===")
    started = _now()
    async with httpx.AsyncClient(timeout=30.0) as client:
        _, cookie = await _create_session(client, base_url=base_url, access_code=access_code)
        ws_client = _VoiceWsClient(base_url=base_url, cookie=cookie)
        await ws_client.connect()
        turns = 0
        saw_warning = False
        ending_reason: str | None = None
        try:
            g_ms, _ = await ws_client.wait_greeting()
            g_str = f"{g_ms:.0f} ms" if g_ms is not None else "failed"
            print(
                f"  t={_now() - started:5.1f}s greeting={g_str} "
                f"max_seconds={ws_client._ready_max_seconds}",
                flush=True,
            )
            while _now() - started < 660.0:
                kind, data = await asyncio.wait_for(ws_client._events.get(), timeout=30.0)
                elapsed = _now() - started
                if kind == "closed":
                    print(
                        f"  t={elapsed:5.1f}s closed code={ws_client._close_code} "
                        f"turns={turns} warning={saw_warning}"
                    )
                    break
                if kind == "json":
                    _, payload = data
                    msg_type = payload.get("type")
                    if msg_type == "agent_caption" and payload.get("final") is True:
                        text = str(payload.get("text", ""))
                        if "one minute left" in text.lower():
                            saw_warning = True
                            print(f"  t={elapsed:5.1f}s TIME WARNING: {text!r}", flush=True)
                    elif msg_type == "reply_end":
                        rid = int(payload["reply_id"])
                        await ws_client.send_playback_done(rid)
                        if not ending_reason and elapsed < 595.0:
                            # Answer after silence prompt (~40 turns/10 min, well under 80 cap).
                            turns += 1
                            res = await ws_client.say_and_wait_reply(
                                clips["still_here"], expect_tool=False
                            )
                            elapsed2 = _now() - started
                            first_ms = res.eos_to_first_audio_ms or -1.0
                            print(
                                f"  t={elapsed2:5.1f}s turn={turns:2d} first={first_ms:5.0f} ms "
                                f"ending={res.ending_reason} caption={res.caption[:40]!r}",
                                flush=True,
                            )
                            if res.ending_reason:
                                ending_reason = res.ending_reason
                    elif msg_type == "ending":
                        ending_reason = str(payload.get("reason", ""))
                        print(f"  t={elapsed:5.1f}s ENDING reason={ending_reason}", flush=True)
        finally:
            code = await ws_client.end_call()
            print(
                f"  summary: elapsed={_now() - started:.1f}s turns={turns} "
                f"saw_warning={saw_warning} ending_reason={ending_reason} close_code={code}"
            )


def _prepare_clips(workdir: Path) -> dict[str, bytes]:
    clips: dict[str, bytes] = {}
    for key, text in (*TOOL_UTTERANCES, *DIRECT_UTTERANCES):
        clips[key] = _synthesize_pcm(text, workdir, key)
    for key, text in BOOKING_UTTERANCES.items():
        clips[key] = _synthesize_pcm(text, workdir, f"book_{key}")
    clips["still_here"] = _synthesize_pcm(LONG_CALL_UTTERANCE, workdir, "still_here")
    return clips


def _run_dry_run(args: argparse.Namespace, *, base_url: str) -> None:
    """Validate URLs, client methods, and local PCM clip synthesis without network calls."""
    required_methods = (
        "connect",
        "wait_greeting",
        "send_speech",
        "say_and_wait_reply",
        "send_playback_done",
        "send_latency",
        "end_call",
    )
    missing = [
        name for name in required_methods if not callable(getattr(_VoiceWsClient, name, None))
    ]
    if missing:
        raise RuntimeError(f"_VoiceWsClient is missing required methods: {missing}")

    ws_url = _ws_url_for(base_url)
    origin = _origin_for(base_url)
    print(f"=== DRY RUN: mode={args.mode} (0 network / paid calls) ===")
    print(f"  base_url={base_url} origin={origin} ws_url={ws_url}")
    print(f"  client_methods_verified={', '.join(required_methods)}")

    if args.mode in ("text-smoke", "cold-start"):
        if args.mode == "text-smoke":
            print("  plan: GET /health/ready, GET /v1/voice/config, 1 session, 1 text SSE turn")
        else:
            print(
                "  plan: 1 session, up to 6 WS attempts (2 s apart) waiting for greeting reply_end"
            )
        return

    with tempfile.TemporaryDirectory(prefix="v6-voice-dry-") as tmp:
        clips = _prepare_clips(Path(tmp))
        mode_clip_keys: dict[str, tuple[str, ...]] = {
            "booking": ("ask_slots", "give_info", "confirm_yes"),
            "latency": tuple(k for k, _ in (*TOOL_UTTERANCES, *DIRECT_UTTERANCES)),
            "concurrency": ("parking", "thanks1"),
            "shutdown": ("ask_slots", "give_info", "confirm_yes"),
            "long-call": ("still_here",),
        }
        keys = mode_clip_keys[args.mode]
        for key in keys:
            pcm = clips[key]
            if not pcm:
                raise RuntimeError(f"Synthesized PCM clip '{key}' is empty")
            frames = math.ceil(len(pcm) / FRAME_BYTES)
            dur_s = len(pcm) / (SAMPLE_RATE * 2)
            print(f"  clip[{key:<11}]: {len(pcm):6d} bytes ({dur_s:4.2f} s, {frames:2d} frames)")

        if args.mode == "booking":
            print("  plan: 1 voice call, 3 turns (ask_slots -> give_info -> confirm_yes)")
        elif args.mode == "latency":
            calls = math.ceil(args.pairs / 10)
            print(
                f"  plan: {calls} voice calls, {args.pairs} tool + {args.pairs} direct turns "
                f"({args.pairs * 2} voice turns total)"
            )
        elif args.mode == "concurrency":
            print("  plan: 4 concurrent voice calls (2 turns each) + 1 text chat (2 turns)")
        elif args.mode == "shutdown":
            print(
                f"  plan: 1 voice call (ask_slots -> give_info -> send_speech(confirm_yes)), "
                f"hold_seconds={args.hold_seconds}, yes_delay_seconds={args.shutdown_yes_delay}"
            )
        elif args.mode == "long-call":
            print("  plan: 1 voice call up to 600 s answering after silence prompts")


async def _amain(args: argparse.Namespace) -> None:
    base_url = args.base_url.rstrip("/")
    if args.dry_run:
        _run_dry_run(args, base_url=base_url)
        return

    access_code = os.environ.get(args.access_code_env, "").strip()

    if args.mode == "text-smoke":
        await _mode_text_smoke(base_url, access_code)
        return
    if args.mode == "cold-start":
        await _mode_cold_start(base_url, access_code)
        return

    with tempfile.TemporaryDirectory(prefix="v6-voice-") as tmp:
        clips = _prepare_clips(Path(tmp))
        if args.mode == "booking":
            await _mode_booking(base_url, access_code, clips)
        elif args.mode == "latency":
            await _mode_latency(base_url, access_code, clips, pairs=args.pairs)
        elif args.mode == "concurrency":
            await _mode_concurrency(base_url, access_code, clips)
        elif args.mode == "shutdown":
            await _mode_shutdown(
                base_url,
                access_code,
                clips,
                hold_seconds=args.hold_seconds,
                yes_delay_seconds=args.shutdown_yes_delay,
            )
        elif args.mode == "long-call":
            await _mode_long_call(base_url, access_code, clips)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Measure deployed Cloud Run voice gateway (V6 §4)."
    )
    parser.add_argument("--base-url", required=True, help="Deployed conversation-gateway URL.")
    parser.add_argument(
        "--mode",
        required=True,
        choices=(
            "text-smoke",
            "booking",
            "latency",
            "cold-start",
            "concurrency",
            "shutdown",
            "long-call",
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate URLs, client methods, and local PCM clip synthesis without network calls.",
    )
    parser.add_argument("--pairs", type=int, default=30, help="Tool+direct pairs for latency mode.")
    parser.add_argument("--hold-seconds", type=int, default=120, help="Max wait for shutdown mode.")
    parser.add_argument(
        "--shutdown-yes-delay",
        type=float,
        default=0.0,
        help="Optional pause (s) after readback before sending confirming 'yes' in shutdown mode.",
    )
    parser.add_argument(
        "--access-code-env",
        default="CHAT_ACCESS_CODE",
        help="Environment variable holding the shared chat access code.",
    )
    args = parser.parse_args()
    asyncio.run(_amain(args))


if __name__ == "__main__":
    main()
