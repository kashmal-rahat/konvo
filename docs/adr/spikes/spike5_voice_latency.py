"""Spike 5 (Part 2 voice): measure real cascade latency on Vertex AI, stage by stage and end to end.

Calls Vertex AI for real (speech-to-text, the text model, text-to-speech), so it needs ADC and
``GOOGLE_CLOUD_PROJECT`` (read from the environment, or from the repo's gitignored ``.env``). It
never prints the project ID. Caller speech is synthetic: macOS ``say`` renders fixed sentences to
16 kHz PCM locally, and audio is streamed in 20 ms frames at real-time pace, as a microphone would.

Stages (each per location and model):
  stt    ``gemini-3.5-transcribe-live`` through ADK ``GeminiSTT``: end of speech -> final transcript
         (includes the server's 500 ms end-of-speech silence). Also prints each transcript, which
         shows how dates, names, codes and short replies come out of STT.
  model  the text model with the real voice system instruction and all 12 real tool schemas,
         thinking LOW: time to first output and to the first complete sentence, for a tool-call
         turn, the reply after the tool result, and a direct reply.
  tts    ADK ``GeminiTTS``: one sentence in -> first audio chunk (first call reported as cold).
  e2e    the full ``CascadeLive`` pipeline under ``run_live``: end of caller speech -> first agent
         audio chunk, for a tool turn (fake 300 ms ``get_clinic_info``) and a direct-reply turn.

Times are wall-clock on this machine and include its network path to Google. Results from a
laptop are indicative, not what Cloud Run in ``GCP_REGION`` would see.

Usage:
    uv run python -I docs/adr/spikes/spike5_voice_latency.py --reps 5
    uv run python -I docs/adr/spikes/spike5_voice_latency.py --stages tts --locations us --reps 3
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import wave
from array import array
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from google import genai
from google.adk.agents import LlmAgent, RunConfig
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.live import (
    AudioChunk,
    CascadeLive,
    EgressEvent,
    GeminiSTT,
    GeminiTTS,
    LiveEgress,
    LiveRequestQueue,
    PartialTranscript,
    UserTurnFinished,
)
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.planners import BuiltInPlanner
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import errors, types

from riverbend_agent.clock import SystemClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.instructions.provider import InstructionProvider
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.tools import build_tools
from riverbend_agent.tools._common import ToolDependencies
from riverbend_contracts.enums import Channel

STT_MODEL = "gemini-3.5-transcribe-live"
TEXT_MODELS = ("gemini-3.8-flash", "gemini-3.5-flash-lite")
TTS_MODELS = ("gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts")
E2E_TTS_MODEL = "gemini-3.8-flash-lite-tts"
E2E_LEAD_S = 3.0

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * 2 * FRAME_MS // 1000
SILENCE_FRAME = b"\x00" * FRAME_BYTES
TURN_TIMEOUT_S = 25.0

# Synthetic caller lines. The STT stage prints what comes back for each.
UTTERANCES = {
    "park": "Where do I park?",
    "book": "I'd like to book a new patient visit next Tuesday morning.",
    "dob": "My name is Jordan Ellis, and my date of birth is March fourth, nineteen eighty seven.",
    "code": "My confirmation code is seven K Q four, M two X D.",
    "yes": "Yes, thank you.",
    "uhhuh": "Uh huh.",
    "done": "No, that's all. Thank you.",
}

FAKE_CLINIC_INFO = {
    "status": "ok",
    "topic": "parking",
    "parking": "Free patient parking is in Lot B, next to the main entrance.",
}
PARK_READBACK = "Parking is free in Lot B, right next to the main entrance. Anything else?"
SENTENCE = "Sure. Parking is free in Lot B, right next to the main entrance."


def _now() -> float:
    return time.perf_counter()


def _ms(seconds: float | None) -> str:
    return "   -  " if seconds is None else f"{seconds * 1000:6.0f}"


# --------------------------------------------------------------------------------------------
# Setup
# --------------------------------------------------------------------------------------------


def _project() -> str:
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project:
        env_file = Path(__file__).resolve().parents[3] / ".env"
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                if line.startswith("GOOGLE_CLOUD_PROJECT="):
                    project = line.split("=", 1)[1].strip()
    if not project:
        sys.exit("GOOGLE_CLOUD_PROJECT is not set (environment or .env).")
    os.environ["GOOGLE_CLOUD_PROJECT"] = project
    os.environ["GOOGLE_GENAI_USE_ENTERPRISE"] = "TRUE"
    return project


def _client_kwargs(project: str, location: str) -> dict[str, Any]:
    return {"enterprise": True, "project": project, "location": location}


def _voice_instruction() -> str:
    provider = InstructionProvider(channel=Channel.VOICE, clock=SystemClock())
    ctx: Any = SimpleNamespace(state={})
    return provider(ctx)


def _tool_declarations() -> list[types.FunctionDeclaration]:
    settings = AgentSettings(hash_hmac_key="x" * 32, app_env="local", _env_file=None)  # type: ignore[call-arg]
    deps = ToolDependencies(
        client=object(),  # type: ignore[arg-type]  # declarations never call the client
        clock=SystemClock(),
        sealer=PendingActionSealer("x" * 32),
        settings=settings,
    )
    decls = [tool._get_declaration() for tool in build_tools(deps)]
    return [d for d in decls if d is not None]


def _synth_pcm(text: str, workdir: Path, name: str) -> bytes:
    """Render ``text`` with macOS ``say`` to 16 kHz mono PCM, trimmed of edge silence."""
    path = workdir / f"{name}.wav"
    subprocess.run(  # noqa: S603 - fixed binary, fixed args
        [
            "/usr/bin/say",
            "-o",
            str(path),
            "--file-format=WAVE",
            f"--data-format=LEI16@{SAMPLE_RATE}",
            text,
        ],
        check=True,
    )
    with wave.open(str(path)) as wav:
        if wav.getframerate() != SAMPLE_RATE or wav.getnchannels() != 1:
            sys.exit(f"unexpected audio format from say for {name}")
        samples = array("h", wav.readframes(wav.getnframes()))
    loud = [i for i, s in enumerate(samples) if abs(s) > 300]
    if not loud:
        sys.exit(f"say produced silence for {name}")
    return samples[loud[0] : loud[-1] + 1].tobytes()


def _frames(pcm: bytes) -> list[bytes]:
    out = [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]
    if out and len(out[-1]) < FRAME_BYTES:
        out[-1] = out[-1] + b"\x00" * (FRAME_BYTES - len(out[-1]))
    return out


def _blob(frame: bytes) -> types.Blob:
    return types.Blob(data=frame, mime_type=f"audio/pcm;rate={SAMPLE_RATE}")


def _error_label(exc: BaseException) -> str:
    if isinstance(exc, errors.APIError):
        return f"HTTP {exc.code}"
    return type(exc).__name__


# --------------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------------


@dataclass
class Series:
    """One metric for one configuration."""

    label: str
    values: list[float] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if not self.values:
            return f"{self.label:<58} no samples; failures={self.failures}"
        vals = sorted(self.values)
        fail = f"  failures={self.failures}" if self.failures else ""
        return (
            f"{self.label:<58} n={len(vals):<2} min {_ms(vals[0])}  median "
            f"{_ms(statistics.median(vals))}  max {_ms(vals[-1])} ms{fail}"
        )


SUMMARY: list[Series] = []


def _series(label: str) -> Series:
    for s in SUMMARY:
        if s.label == label:
            return s
    s = Series(label)
    SUMMARY.append(s)
    return s


# --------------------------------------------------------------------------------------------
# Stage: STT
# --------------------------------------------------------------------------------------------


async def _stt_once(stt: GeminiSTT, pcm: bytes) -> tuple[float, float | None, str]:
    """Stream one utterance; return (eos->final, eos->first partial or None, transcript)."""
    marks: dict[str, float] = {}
    done = asyncio.Event()

    async def audio() -> AsyncIterator[types.Blob]:
        frames = _frames(b"\x00" * (FRAME_BYTES * 15) + pcm)
        start = _now()
        for i, frame in enumerate(frames):
            await asyncio.sleep(max(0.0, start + i * FRAME_MS / 1000 - _now()))
            yield _blob(frame)
        marks["eos"] = _now()
        i = 0
        while not done.is_set() and i < 400:
            await asyncio.sleep(max(0.0, marks["eos"] + i * FRAME_MS / 1000 - _now()))
            yield _blob(SILENCE_FRAME)
            i += 1

    text = ""
    async with asyncio.timeout(TURN_TIMEOUT_S):
        async with contextlib.aclosing(stt(audio())) as events:
            async for ev in events:
                if isinstance(ev, PartialTranscript) and "partial" not in marks:
                    marks["partial"] = _now()
                if isinstance(ev, UserTurnFinished):
                    marks["final"] = _now()
                    text = ev.text
                    done.set()
                    break
    eos = marks["eos"]
    partial = marks.get("partial")
    return marks["final"] - eos, (partial - eos if partial and partial > eos else None), text


async def stage_stt(project: str, locations: list[str], reps: int, audio: dict[str, bytes]) -> None:
    print("\n=== STT: gemini-3.5-transcribe-live, end of speech -> final transcript ===")
    variants: dict[str, types.AudioTranscriptionConfig | None] = {
        "auto-lang": None,
        "en-US": types.AudioTranscriptionConfig(language_codes=["en-US"]),
    }
    for loc in locations:
        for variant, transcription in variants.items():
            stt = GeminiSTT(
                model=Gemini(model=STT_MODEL, client_kwargs=_client_kwargs(project, loc)),
                audio_transcription_config=transcription,
            )
            series = _series(f"stt {loc} {variant} eos->final")
            for rep in range(reps):
                for key, pcm in audio.items():
                    try:
                        final, _partial, text = await _stt_once(stt, pcm)
                    except Exception as exc:  # report every failure, keep going
                        series.failures.append(_error_label(exc))
                        print(
                            f"  {loc:<6} {variant:<9} rep{rep} {key:<6} FAILED {_error_label(exc)}"
                        )
                        continue
                    series.values.append(final)
                    if rep == 0:
                        print(f"  {loc:<6} {variant:<9} {key:<6} {_ms(final)} ms  heard: {text!r}")
                        if variant == "auto-lang":
                            print(f"  {'':<34}said:  {UTTERANCES[key]!r}")


# --------------------------------------------------------------------------------------------
# Stage: text model
# --------------------------------------------------------------------------------------------


@dataclass
class StreamTiming:
    first: float | None = None
    first_sentence: float | None = None
    kind: str = "none"
    content: types.Content | None = None


async def _stream(
    client: genai.Client,
    model: str,
    contents: list[types.Content],
    config: types.GenerateContentConfig,
) -> StreamTiming:
    timing = StreamTiming()
    parts: list[types.Part] = []
    text = ""
    start = _now()
    stream = await client.aio.models.generate_content_stream(
        model=model, contents=contents, config=config
    )
    async for chunk in stream:
        cand = chunk.candidates[0] if chunk.candidates else None
        if cand is None or cand.content is None:
            continue
        for part in cand.content.parts or []:
            parts.append(part)
            if part.function_call is not None and timing.first is None:
                timing.first = _now() - start
                timing.kind = f"call:{part.function_call.name}"
            if part.text and not part.thought:
                if timing.first is None:
                    timing.first = _now() - start
                    timing.kind = "text"
                text += part.text
                if timing.first_sentence is None and any(p in text for p in ".?!"):
                    timing.first_sentence = _now() - start
    timing.content = types.Content(role="model", parts=parts)
    return timing


async def stage_model(project: str, locations: list[str], reps: int) -> None:
    print("\n=== Text model: real voice instruction + 12 real tool schemas, thinking LOW ===")
    instruction = _voice_instruction()
    config = types.GenerateContentConfig(
        system_instruction=instruction,
        tools=[types.Tool(function_declarations=_tool_declarations())],
        thinking_config=types.ThinkingConfig(
            thinking_level=types.ThinkingLevel("LOW"), include_thoughts=False
        ),
    )
    park = types.Content(role="user", parts=[types.Part.from_text(text=UTTERANCES["park"])])
    simple = [
        park,
        types.Content(role="model", parts=[types.Part.from_text(text=PARK_READBACK)]),
        types.Content(role="user", parts=[types.Part.from_text(text=UTTERANCES["done"])]),
    ]
    for loc in locations:
        client = genai.Client(**_client_kwargs(project, loc))
        for model in TEXT_MODELS:
            s_call = _series(f"model {loc} {model} tool turn -> first output")
            s_after = _series(f"model {loc} {model} after tool -> first sentence")
            s_simple = _series(f"model {loc} {model} direct reply -> first sentence")
            for rep in range(reps):
                try:
                    first = await _stream(client, model, [park], config)
                    s_call.values.append(first.first or 0.0)
                    line = f"  {loc:<6} {model:<22} rep{rep} turn1 {_ms(first.first)} {first.kind}"
                    if first.kind.startswith("call:") and first.content is not None:
                        call = next(
                            p.function_call for p in first.content.parts or [] if p.function_call
                        )
                        response = types.Content(
                            role="user",
                            parts=[
                                types.Part(
                                    function_response=types.FunctionResponse(
                                        id=call.id, name=call.name, response=FAKE_CLINIC_INFO
                                    )
                                )
                            ],
                        )
                        after = await _stream(
                            client, model, [park, first.content, response], config
                        )
                        if after.first_sentence is not None:
                            s_after.values.append(after.first_sentence)
                        line += f" | after-tool sentence {_ms(after.first_sentence)}"
                    direct = await _stream(client, model, simple, config)
                    if direct.first_sentence is not None:
                        s_simple.values.append(direct.first_sentence)
                    line += f" | direct sentence {_ms(direct.first_sentence)} ({direct.kind})"
                    print(line)
                except Exception as exc:  # report every failure, keep going
                    s_call.failures.append(_error_label(exc))
                    print(f"  {loc:<6} {model:<22} rep{rep} FAILED {_error_label(exc)}")


# --------------------------------------------------------------------------------------------
# Stage: TTS
# --------------------------------------------------------------------------------------------


async def _tts_once(tts: GeminiTTS) -> tuple[float, float, float]:
    """Return (first audio chunk, all audio synthesized, audio duration) in seconds."""

    async def text() -> AsyncIterator[str]:
        yield SENTENCE

    start = _now()
    first: float | None = None
    audio_bytes = 0
    async with contextlib.aclosing(tts(text(), cancel=asyncio.Event())) as events:
        async for ev in events:
            if isinstance(ev, AudioChunk):
                if first is None:
                    first = _now() - start
                audio_bytes += len(ev.blob.data or b"")
    total = _now() - start
    return (first if first is not None else total), total, audio_bytes / 2 / 24000


async def stage_tts(project: str, locations: list[str], reps: int) -> None:
    print(f"\n=== TTS: {SENTENCE!r} -> first audio chunk ===")
    for loc in locations:
        for model in TTS_MODELS:
            tts = GeminiTTS(model=Gemini(model=model, client_kwargs=_client_kwargs(project, loc)))
            warm = _series(f"tts {loc} {model} first chunk (warm)")
            for rep in range(reps + 1):
                try:
                    first, total, dur = await _tts_once(tts)
                except Exception as exc:  # report every failure, keep going
                    warm.failures.append(_error_label(exc))
                    print(f"  {loc:<6} {model:<26} rep{rep} FAILED {_error_label(exc)}")
                    continue
                tag = "cold" if rep == 0 else "warm"
                print(
                    f"  {loc:<6} {model:<26} {tag} first {_ms(first)} ms, "
                    f"done {_ms(total)} ms, audio {dur:.1f} s"
                )
                if rep > 0:
                    warm.values.append(first)


# --------------------------------------------------------------------------------------------
# Stage: end to end
# --------------------------------------------------------------------------------------------


# Timing probes inside the e2e pipeline: (label, time) pairs, cleared at each turn start.
PROBES: list[tuple[str, float]] = []


class _TimedGemini(Gemini):
    """Gemini that records when each request starts and when its first output arrives."""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        PROBES.append(("llm_start", _now()))
        if os.environ.get("SPIKE5_DEBUG"):
            cfg = llm_request.config
            tools = sum(len(t.function_declarations or []) for t in (cfg.tools or []))
            sys_len = len(str(cfg.system_instruction or ""))
            extra = {
                k: v
                for k, v in cfg.model_dump(exclude_none=True).items()
                if k not in {"system_instruction", "tools"}
            }
            print(
                f"    [debug] model={llm_request.model} tools={tools} system_chars={sys_len} "
                f"contents={len(llm_request.contents)} config={extra}"
            )
        first = True
        async for response in super().generate_content_async(llm_request, stream=stream):
            if first:
                PROBES.append(("llm_first", _now()))
                first = False
            yield response


class _TimedTTS(LiveEgress):
    """Wraps a TTS to record when text first reaches it and when its first audio leaves."""

    def __init__(self, inner: LiveEgress) -> None:
        self._inner = inner

    async def __call__(
        self, text: AsyncIterator[str], *, cancel: asyncio.Event
    ) -> AsyncGenerator[EgressEvent]:
        async def tapped() -> AsyncIterator[str]:
            first = True
            async for piece in text:
                if first:
                    PROBES.append(("tts_text_in", _now()))
                    first = False
                yield piece

        first_audio = True
        async with contextlib.aclosing(self._inner(tapped(), cancel=cancel)) as events:
            async for ev in events:
                if first_audio and isinstance(ev, AudioChunk):
                    PROBES.append(("tts_audio_out", _now()))
                    first_audio = False
                yield ev


class Mic:
    """Streams silence continuously and speech on demand, in real-time 20 ms frames."""

    def __init__(self, queue: LiveRequestQueue) -> None:
        self._queue = queue
        self._pending: list[bytes] = []
        self._stop = False
        self.eos: float | None = None

    def say(self, pcm: bytes) -> None:
        self.eos = None
        self._pending = _frames(pcm)

    def stop(self) -> None:
        self._stop = True

    async def run(self) -> None:
        tick = _now()
        while not self._stop:
            if self._pending:
                frame = self._pending.pop(0)
                if not self._pending:
                    self.eos = _now() + FRAME_MS / 1000
            else:
                frame = SILENCE_FRAME
            self._queue.send_realtime(_blob(frame))
            tick += FRAME_MS / 1000
            await asyncio.sleep(max(0.0, tick - _now()))


@dataclass
class TurnMarks:
    stt_final: float | None = None
    function_call: float | None = None
    function_response: float | None = None
    first_audio: float | None = None
    complete: asyncio.Event = field(default_factory=asyncio.Event)
    heard: str = ""


def _e2e_agent(project: str, loc: str, text_model: str, instruction: str) -> LlmAgent:
    """One agent per configuration, reused across calls as a running server would."""

    async def get_clinic_info(topic: str) -> dict[str, Any]:
        """Fetch grounded clinic information and FAQs by topic.

        Args:
            topic: One of hours, address, directions, parking, transit, phone, faq, or all.
        """
        del topic
        await asyncio.sleep(0.3)
        return FAKE_CLINIC_INFO

    def instruction_provider(_ctx: ReadonlyContext) -> str:
        return instruction

    ck = _client_kwargs(project, loc)
    agent = LlmAgent(
        name="spike5_voice",
        model=CascadeLive(
            model=_TimedGemini(model=text_model, client_kwargs=ck),
            stt=GeminiSTT(model=Gemini(model=STT_MODEL, client_kwargs=ck)),
            tts=_TimedTTS(GeminiTTS(model=Gemini(model=E2E_TTS_MODEL, client_kwargs=ck))),
        ),
        instruction=instruction_provider,
        tools=[get_clinic_info],
        planner=BuiltInPlanner(
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel("LOW"), include_thoughts=False
            )
        ),
    )
    return agent


async def _e2e_call(
    agent: LlmAgent, audio: dict[str, bytes], call_id: str
) -> list[tuple[str, float | None, float | None, float | None, str]]:
    sessions = InMemorySessionService()
    runner = Runner(agent=agent, app_name="spike5", session_service=sessions)
    await sessions.create_session(app_name="spike5", user_id="u1", session_id=call_id)
    queue = LiveRequestQueue()
    mic = Mic(queue)
    current = TurnMarks()

    async def consume() -> None:
        nonlocal current
        async for ev in runner.run_live(
            user_id="u1",
            session_id=call_id,
            live_request_queue=queue,
            run_config=RunConfig(response_modalities=[types.Modality.AUDIO]),
        ):
            t = _now()
            if ev.input_transcription and ev.input_transcription.finished:
                current.stt_final = current.stt_final or t
            for part in (ev.content.parts if ev.content else None) or []:
                if part.function_call is not None:
                    current.function_call = current.function_call or t
                if part.function_response is not None:
                    current.function_response = current.function_response or t
                if (
                    part.inline_data is not None
                    and (part.inline_data.mime_type or "").startswith("audio/")
                    and current.stt_final is not None
                    and current.first_audio is None
                ):
                    current.first_audio = t
            if ev.output_transcription and ev.output_transcription.finished:
                current.heard += ev.output_transcription.text or ""
            if ev.turn_complete and current.stt_final is not None:
                current.complete.set()
            if ev.error_code:
                current.heard += f" [error {ev.error_code}]"
                current.complete.set()

    mic_task = asyncio.create_task(mic.run())
    consumer = asyncio.create_task(consume())
    rows = []
    try:
        # Stands in for the greeting the caller hears first; lets the STT session connect.
        await asyncio.sleep(E2E_LEAD_S)
        for key in ("park", "done"):
            current = TurnMarks()
            PROBES.clear()
            mic.say(audio[key])
            await asyncio.wait_for(current.complete.wait(), timeout=TURN_TIMEOUT_S)
            eos = mic.eos
            if eos is None:
                rows.append((key, None, None, None, "no end of speech"))
                continue

            def rel(t: float | None, base: float | None = eos) -> float | None:
                return None if t is None or base is None else t - base

            tool = rel(current.function_response, current.function_call)
            probes = " ".join(f"{name}@{_ms(rel(t))}".replace(" ", "") for name, t in PROBES)
            print(f"    probes ({key}, ms from end of speech): {probes}")
            rows.append(
                (
                    key,
                    rel(current.stt_final),
                    rel(current.first_audio),
                    tool,
                    current.heard.strip()[:90],
                )
            )
            await asyncio.sleep(1.0)
    finally:
        mic.stop()
        queue.close()
        for task in (mic_task, consumer):
            task.cancel()
        await asyncio.gather(mic_task, consumer, return_exceptions=True)
    return rows


async def stage_e2e(project: str, locations: list[str], reps: int, audio: dict[str, bytes]) -> None:
    print("\n=== End to end: CascadeLive under run_live, end of caller speech -> first audio ===")
    print(
        f"  (STT {STT_MODEL}, TTS {E2E_TTS_MODEL}, fake 300 ms get_clinic_info; clients reused "
        f"across calls; call 0 is the first on fresh clients; {E2E_LEAD_S:.0f} s lead silence)"
    )
    instruction = _voice_instruction()
    for loc in locations:
        for model in TEXT_MODELS:
            agent = _e2e_agent(project, loc, model, instruction)
            s_tool = _series(f"e2e {loc} {model} tool turn eos->audio (warm)")
            s_direct = _series(f"e2e {loc} {model} direct turn eos->audio (warm)")
            for rep in range(reps + 1):
                try:
                    rows = await _e2e_call(agent, audio, f"{loc}-{model}-{rep}")
                except Exception as exc:  # report every failure, keep going
                    s_tool.failures.append(_error_label(exc))
                    print(f"  {loc:<6} {model:<22} call{rep} FAILED {_error_label(exc)}")
                    continue
                for key, stt_final, first_audio, tool, heard in rows:
                    target = s_tool if key == "park" else s_direct
                    if first_audio is not None and rep > 0:
                        target.values.append(first_audio)
                    tool_txt = f" tool {_ms(tool)}" if tool is not None else ""
                    print(
                        f"  {loc:<6} {model:<22} call{rep} {key:<5} stt {_ms(stt_final)} "
                        f"audio {_ms(first_audio)}{tool_txt}  {heard!r}"
                    )


# --------------------------------------------------------------------------------------------


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--stages", default="stt,model,tts,e2e")
    parser.add_argument("--locations", default="global,us")
    args = parser.parse_args()
    stages = set(args.stages.split(","))
    locations = args.locations.split(",")

    project = _project()
    print(f"Vertex AI, project from environment (not printed); locations={locations}")
    print(f"reps={args.reps}; stages={sorted(stages)}")
    with tempfile.TemporaryDirectory() as tmp:
        audio = {k: _synth_pcm(v, Path(tmp), k) for k, v in UTTERANCES.items()}
    print(
        "utterance lengths (s): "
        + json.dumps({k: round(len(v) / 32000, 2) for k, v in audio.items()})
    )

    if "stt" in stages:
        await stage_stt(project, locations, args.reps, audio)
    if "model" in stages:
        await stage_model(project, locations, args.reps)
    if "tts" in stages:
        await stage_tts(project, locations, args.reps)
    if "e2e" in stages:
        await stage_e2e(project, locations, args.reps, audio)

    print("\n=== Summary (ms) ===")
    for series in SUMMARY:
        print("  " + series.summary())


if __name__ == "__main__":
    asyncio.run(main())
