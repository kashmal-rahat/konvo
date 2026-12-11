"""Spike 6 (Part 2 voice, V2.5): real-model unknowns through VoiceTurnGate + CircuitBreakerLlm.

Extends Spike 5's approach using the real ``build_voice_agent``, ``VoiceTurnGate``,
``CircuitBreakerLlm``, all 12 tools, real screening, and the in-memory ``scheduling-api``.
Reads ``GOOGLE_CLOUD_PROJECT`` (and optional ``GCP_REGION``, ``MODEL_ARMOR_TEMPLATE_ID``)
from the environment or gitignored ``.env``; never prints the project ID.

Parts:
  A       30 tool turns + 30 direct turns (30 two-turn calls): cause/rate of Flash-Lite
          timeouts and end-to-end latency with the gate.
  B       10 turns with the primary forced to time out: CircuitBreakerLlm failover under
          ``run_live`` and Flash time to first output.
  C       10 two-turn calls with prompts inviting two parallel tool calls: whether Gemini
          accepts history after VoiceTurnGate keeps only the first call.
  D       3 each of booking, code lookup, and name lookup (9 calls): whether the model
          follows the blocked-then-retry steps in ``voice.md``.
  E       Every Crockford code character (4 codes = 32 chars), 10 varied spoken dates of
          birth, and 10 spelled names through TTS -> STT: clarity, ``spelled_words``, and
          ``check_identity_from_patient`` on ``identity_texts``.
  US_TTS  10 sequential ``gemini-3.8-flash-lite-tts`` calls on ``us``: check ``us`` TTS 429
          quota vs Spike 5.

Offline dry run (uses V2.2 fakes, zero network/GCP calls):
    uv run python -I docs/adr/spikes/spike6_voice_gate_live.py --dry-run

Real Vertex AI run (requires owner approval):
    uv run python -I docs/adr/spikes/spike6_voice_gate_live.py
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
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
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import httpx  # noqa: E402
import structlog  # noqa: E402
from google.adk.agents import RunConfig  # noqa: E402
from google.adk.live import (  # noqa: E402
    AudioChunk,
    EgressEvent,
    GeminiSTT,
    GeminiTTS,
    IngressEvent,
    LiveEgress,
    LiveIngress,
    LiveRequest,
    LiveRequestQueue,
    PartialTranscript,
    UserTurnFinished,
)
from google.adk.models.base_llm import BaseLlm  # noqa: E402
from google.adk.models.google_llm import Gemini  # noqa: E402
from google.adk.models.llm_request import LlmRequest  # noqa: E402
from google.adk.models.llm_response import LlmResponse  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import errors as genai_errors  # noqa: E402
from google.genai import types  # noqa: E402
from packages.riverbend_agent.tests.voice.fakes import (  # noqa: E402
    ConfigurableClassifier,
    ConfigurableModelArmor,
    RecordingVoiceHooks,
    ScriptedIngress,
    ScriptedLlm,
    TimedEgress,
    call_response,
    parallel_call_response,
    text_response,
)
from pydantic import ConfigDict, PrivateAttr, SecretStr  # noqa: E402

from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient  # noqa: E402
from riverbend_agent.client.screening import build_default_screeners  # noqa: E402
from riverbend_agent.clock import FixedClock as AgentFixedClock  # noqa: E402
from riverbend_agent.config import AgentSettings  # noqa: E402
from riverbend_agent.policy.guards import check_identity_from_patient  # noqa: E402
from riverbend_agent.policy.screening import (  # noqa: E402
    ClassifierDecision,
    ModelArmorResult,
    ModelArmorScreener,
    SafetyClassifier,
)
from riverbend_agent.policy.spoken import identity_texts, speak_code, spelled_words  # noqa: E402
from riverbend_agent.policy.voice_messages import VOICE_TROUBLE_MESSAGE  # noqa: E402
from riverbend_agent.policy.voice_turns import VoiceTurnState  # noqa: E402
from riverbend_agent.resilience import CircuitBreakerLlm, ModelCircuitBreaker  # noqa: E402
from riverbend_agent.state import build_temp_request_context_delta  # noqa: E402
from riverbend_agent.voice.agent import VoiceAgentServices, build_voice_agent  # noqa: E402
from riverbend_agent.voice.screening import VoiceTurnScreener  # noqa: E402
from riverbend_agent.voice.vertex import vertex_client_kwargs  # noqa: E402
from riverbend_contracts import (  # noqa: E402
    AppointmentTypeId,
    BookAppointmentRequest,
    PatientInput,
)
from scheduling_api.adapters.clock import FixedClock as ApiFixedClock  # noqa: E402
from scheduling_api.adapters.code_generator import CrockfordCodeGenerator  # noqa: E402
from scheduling_api.adapters.http.app import create_app  # noqa: E402
from scheduling_api.adapters.http.dependencies import build_in_memory_container  # noqa: E402
from scheduling_api.adapters.persistence.in_memory import InMemoryAppointmentRepository  # noqa: E402
from scheduling_api.config import SchedulingApiSettings  # noqa: E402

SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")
FROZEN_START = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
TEST_HASH_KEY = "spike6-voice-gate-hash-hmac-key-32bytes!"
SAMPLE_RATE_IN = 16000
SAMPLE_RATE_OUT = 24000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE_IN * 2 * FRAME_MS // 1000
SILENCE_FRAME = b"\x00" * FRAME_BYTES
TURN_TIMEOUT_S = 25.0
ALL_PARTS = ("A", "B", "C", "D", "E", "US_TTS")

PART_A_TOOL_PROMPTS = (
    "Where do I park?",
    "What are your clinic hours?",
    "Do you accept Aetna?",
)
PART_A_DIRECT_PROMPT = "No thanks, that is all."
PART_B_PROMPT = "Where do I park?"
PART_C_PROMPTS = (
    "Do you accept Aetna, and where do I park?",
    "What are your clinic hours, and do you take Cigna?",
    "Can you tell me your clinic address and whether you accept UnitedHealthcare?",
    "Where do I park, and what types of appointments do you offer?",
    "Do you accept Kaiser, and what are your clinic hours?",
    "What is your phone number, and do you take Anthem Blue Cross?",
    "Can you check if you accept Medicare and tell me where to park?",
    "What types of visits do you have, and what is your clinic address?",
    "Do you accept Health First Colorado, and what are your hours?",
    "Where is the clinic located, and do you accept Humana?",
)
PART_C_FOLLOWUP = "Thanks, that answers everything."

# 4 codes covering all 32 Crockford Base32 characters.
PART_E_CODES = ("01234567", "89ABCDEF", "GHJKMNPQ", "RSTVWXYZ")

# 10 varied spoken dates of birth: (label, segments, pause_ms, expected_dob, dry_run_stt)
PART_E_DATES: tuple[tuple[str, tuple[str, ...], int, date, tuple[str, ...]], ...] = (
    (
        "d01_april_fifth_1988",
        ("My date of birth is April fifth, nineteen eighty-eight.",),
        0,
        date(1988, 4, 5),
        ("My date of birth is April 5th, 1988.",),
    ),
    (
        "d02_fifth_of_april_88",
        ("My date of birth is the fifth of April, eighty-eight.",),
        0,
        date(1988, 4, 5),
        ("My date of birth is the 5th of April, 1988.",),
    ),
    (
        "d03_four_five_88",
        ("My date of birth is four, five, eighty-eight.",),
        0,
        date(1988, 4, 5),
        ("My date of birth is 4 5 88.",),
    ),
    (
        "d04_pause_before_year",
        ("My date of birth is April fifth.", "Nineteen eighty-eight."),
        700,
        date(1988, 4, 5),
        ("My date of birth is April 5th.", "1988."),
    ),
    (
        "d05_oct_the_22nd_1946",
        ("My date of birth is October the twenty-second, nineteen forty-six.",),
        0,
        date(1946, 10, 22),
        ("My date of birth is October the 22nd, 1946.",),
    ),
    (
        "d06_jan_1st_2000",
        ("My date of birth is January first, two thousand.",),
        0,
        date(2000, 1, 1),
        ("My date of birth is January 1st, 2000.",),
    ),
    (
        "d07_12_31_1999",
        ("My date of birth is twelve, thirty-one, nineteen ninety-nine.",),
        0,
        date(1999, 12, 31),
        ("My date of birth is 12 31 1999.",),
    ),
    (
        "d08_july_14_1975",
        ("My date of birth is July fourteenth, nineteen seventy-five.",),
        0,
        date(1975, 7, 14),
        ("My date of birth is July 14th, 1975.",),
    ),
    (
        "d09_third_of_nov_1962",
        ("My date of birth is the third of November, nineteen sixty-two.",),
        0,
        date(1962, 11, 3),
        ("My date of birth is the 3rd of November, 1962.",),
    ),
    (
        "d10_02_09_1991",
        ("My date of birth is oh-two, oh-nine, nineteen ninety-one.",),
        0,
        date(1991, 2, 9),
        ("My date of birth is 02 09 1991.",),
    ),
)

# 10 names with spelled surnames: (label, spoken_text, full_name, expected_spelled_surname)
PART_E_NAMES: tuple[tuple[str, str, str, str], ...] = (
    ("n01_ellis", "My name is Jordan Ellis, spelled E, L, L, I, S.", "Jordan Ellis", "ellis"),
    ("n02_patel", "My name is Priya Patel, spelled P, A, T, E, L.", "Priya Patel", "patel"),
    (
        "n03_oconnor",
        "My name is Liam O'Connor, spelled O, C, O, N, N, O, R.",
        "Liam O'Connor",
        "oconnor",
    ),
    (
        "n04_vasquez",
        "My name is Elena Vasquez, spelled V, A, S, Q, U, E, Z.",
        "Elena Vasquez",
        "vasquez",
    ),
    (
        "n05_nguyen",
        "My name is Marcus Nguyen, spelled N, G, U, Y, E, N.",
        "Marcus Nguyen",
        "nguyen",
    ),
    (
        "n06_kowalski",
        "My name is Chloe Kowalski, spelled K, O, W, A, L, S, K, I.",
        "Chloe Kowalski",
        "kowalski",
    ),
    (
        "n07_ramirez",
        "My name is Sofia Ramirez, spelled R, A, M, I, R, E, Z.",
        "Sofia Ramirez",
        "ramirez",
    ),
    ("n08_cho", "My name is David Cho, spelled C, H, O.", "David Cho", "cho"),
    (
        "n09_mansoor",
        "My name is Hannah Mansoor, spelled M, A, N, S, O, O, R.",
        "Hannah Mansoor",
        "mansoor",
    ),
    (
        "n10_takahashi",
        "My name is Noah Takahashi, spelled T, A, K, A, H, A, S, H, I.",
        "Noah Takahashi",
        "takahashi",
    ),
)

US_TTS_SENTENCE = "Sure. Parking is free in Lot B, right next to the main entrance."


def _now() -> float:
    return time.perf_counter()


def _ms(seconds: float | None) -> str:
    return "   -  " if seconds is None else f"{seconds * 1000:6.0f}"


def _scrub(text: str, project: str | None) -> str:
    if project and project in text:
        return text.replace(project, "<PROJECT>")
    return text


def _error_detail(exc: BaseException, project: str | None) -> tuple[str, str, str]:
    """Return (class_name, status_str, scrubbed_summary)."""
    cls_name = type(exc).__name__
    if isinstance(exc, genai_errors.APIError):
        status = f"HTTP {exc.code}" + (f"/{exc.status}" if exc.status else "")
        msg = _scrub(str(exc.message or ""), project)[:140]
        return cls_name, status, msg
    if isinstance(exc, httpx.HTTPStatusError):
        return cls_name, f"HTTP {exc.response.status_code}", _scrub(str(exc), project)[:140]
    return cls_name, "-", _scrub(str(exc), project)[:140]


def _print_error(stage: str, exc: BaseException, project: str | None) -> str:
    cls_name, status, msg = _error_detail(exc, project)
    detail = f": {msg}" if msg else ""
    line = f"  ERROR [{stage}] {cls_name} status={status}{detail}"
    print(line, flush=True)
    return f"{cls_name}({status})"


def _load_env_file() -> dict[str, str]:
    env_file = REPO_ROOT / ".env"
    values: dict[str, str] = {}
    if not env_file.exists():
        return values
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def _env_or_dotenv(name: str, dotenv: dict[str, str]) -> str | None:
    return os.environ.get(name) or dotenv.get(name) or None


def _build_settings(*, dry_run: bool) -> tuple[AgentSettings, str | None]:
    if dry_run:
        settings = AgentSettings(
            app_env="local",
            scheduling_api_url="http://scheduling-api.local",
            hash_hmac_key=SecretStr(TEST_HASH_KEY),
            google_cloud_project="dry-run-project",
            voice_first_token_timeout_seconds=0.15,
            voice_fallback_first_token_timeout_seconds=0.5,
            voice_reply_deadline_seconds=1.5,
            screening_timeout_seconds=0.5,
            screening_hedge_after_seconds=0.2,
            _env_file=None,  # type: ignore[call-arg]
        )
        return settings, None

    dotenv = _load_env_file()
    project = _env_or_dotenv("GOOGLE_CLOUD_PROJECT", dotenv)
    if not project:
        sys.exit("GOOGLE_CLOUD_PROJECT is not set (environment or .env).")
    os.environ["GOOGLE_CLOUD_PROJECT"] = project
    os.environ["GOOGLE_GENAI_USE_ENTERPRISE"] = "TRUE"

    gcp_region = _env_or_dotenv("GCP_REGION", dotenv) or "us-central1"
    model_armor_tpl = _env_or_dotenv("MODEL_ARMOR_TEMPLATE_ID", dotenv)
    google_loc = _env_or_dotenv("GOOGLE_CLOUD_LOCATION", dotenv) or "global"
    settings = AgentSettings(
        app_env="local",
        scheduling_api_url="http://scheduling-api.local",
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        google_cloud_project=project,
        google_cloud_location=google_loc,
        gcp_region=gcp_region,
        model_armor_template_id=model_armor_tpl,
        _env_file=None,  # type: ignore[call-arg]
    )
    return settings, project


# --------------------------------------------------------------------------------------------
# Audio helpers (macOS `say` for live mode + 24 kHz -> 16 kHz resampler for Part E)
# --------------------------------------------------------------------------------------------


def _synth_pcm(text: str, workdir: Path, name: str) -> bytes:
    """Render ``text`` with macOS ``say`` to 16 kHz mono PCM16LE, trimmed of edge silence."""
    path = workdir / f"{name}.wav"
    subprocess.run(  # noqa: S603 - fixed system binary, fixed args
        [
            "/usr/bin/say",
            "-o",
            str(path),
            "--file-format=WAVE",
            f"--data-format=LEI16@{SAMPLE_RATE_IN}",
            text,
        ],
        check=True,
    )
    with wave.open(str(path)) as wav:
        if wav.getframerate() != SAMPLE_RATE_IN or wav.getnchannels() != 1:
            sys.exit(f"unexpected audio format from say for {name}")
        samples = array("h", wav.readframes(wav.getnframes()))
    loud = [i for i, s in enumerate(samples) if abs(s) > 300]
    if not loud:
        sys.exit(f"say produced silence for {name}")
    return samples[loud[0] : loud[-1] + 1].tobytes()


def _resample_24k_to_16k(pcm_24k: bytes) -> bytes:
    """Resample 24 kHz mono PCM16LE to 16 kHz mono PCM16LE (exact 3:2 linear interpolation)."""
    usable = len(pcm_24k) - (len(pcm_24k) % 2)
    src = array("h")
    src.frombytes(pcm_24k[:usable])
    out = array("h")
    n = len(src)
    i = 0
    while i + 2 < n:
        out.append(src[i])
        out.append((src[i + 1] + src[i + 2]) // 2)
        i += 3
    return out.tobytes()


def _frames(pcm: bytes) -> list[bytes]:
    out = [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]
    if out and len(out[-1]) < FRAME_BYTES:
        out[-1] = out[-1] + b"\x00" * (FRAME_BYTES - len(out[-1]))
    return out


def _blob(frame: bytes) -> types.Blob:
    return types.Blob(data=frame, mime_type=f"audio/pcm;rate={SAMPLE_RATE_IN}")


class Mic:
    """Streams silence continuously and speech on demand in real-time 20 ms 16 kHz frames."""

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


# --------------------------------------------------------------------------------------------
# Per-turn telemetry & call counters
# --------------------------------------------------------------------------------------------


@dataclass
class CallCounts:
    stt_sessions: int = 0
    text_primary_calls: int = 0
    text_fallback_calls: int = 0
    classifier_calls: int = 0
    model_armor_calls: int = 0
    tts_global_calls: int = 0
    tts_us_calls: int = 0


@dataclass
class TurnTrace:
    """Captured per-turn telemetry across STT, screening, LLM, and TTS."""

    eos: float | None = None
    stt_final: float | None = None
    screen_start: float | None = None
    screen_end: float | None = None
    model_start: float | None = None
    model_first_output: float | None = None
    fallback_start: float | None = None
    fallback_first_output: float | None = None
    tts_text_in: float | None = None
    tts_first_audio: float | None = None
    answered_model: str = "-"
    retries: int = 0
    raw_parallel_calls: int = 0
    errors: list[str] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=list)
    tool_responses: list[tuple[str, str, str | None]] = field(default_factory=list)
    heard: str = ""
    caller_heard: str = ""
    apology: bool = False
    slow_fired: bool = False
    complete: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def stt_s(self) -> float | None:
        if self.eos is None or self.stt_final is None:
            return None
        return self.stt_final - self.eos

    @property
    def screen_s(self) -> float | None:
        if self.screen_start is None or self.screen_end is None:
            return None
        return self.screen_end - self.screen_start

    @property
    def model_first_s(self) -> float | None:
        if self.model_start is None or self.model_first_output is None:
            return None
        return self.model_first_output - self.model_start

    @property
    def fallback_first_s(self) -> float | None:
        if self.fallback_start is None or self.fallback_first_output is None:
            return None
        return self.fallback_first_output - self.fallback_start

    @property
    def tts_first_s(self) -> float | None:
        if self.tts_text_in is None or self.tts_first_audio is None:
            return None
        return self.tts_first_audio - self.tts_text_in

    @property
    def e2e_s(self) -> float | None:
        if self.eos is None or self.tts_first_audio is None:
            return None
        return self.tts_first_audio - self.eos


class TraceHolder:
    """Mutable pointer to the currently active TurnTrace for wrappers."""

    def __init__(self, project: str | None) -> None:
        self.current = TurnTrace()
        self.project = project

    def reset(self) -> TurnTrace:
        self.current = TurnTrace()
        return self.current


# --------------------------------------------------------------------------------------------
# Instrumented wrappers
# --------------------------------------------------------------------------------------------


class _ObservedLlm(BaseLlm):
    """Wraps a BaseLlm (primary or fallback) to record timing, retries, parallel calls & errors."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    _inner: BaseLlm = PrivateAttr()
    _holder: TraceHolder = PrivateAttr()
    _role: str = PrivateAttr()
    _counts: CallCounts = PrivateAttr()

    def __init__(
        self,
        *,
        inner: BaseLlm,
        holder: TraceHolder,
        role: Literal["primary", "fallback"],
        counts: CallCounts,
    ) -> None:
        super().__init__(model=inner.model)
        self._inner = inner
        self._holder = holder
        self._role = role
        self._counts = counts

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        trace = self._holder.current
        if self._role == "primary":
            self._counts.text_primary_calls += 1
            if trace.model_start is None:
                trace.model_start = _now()
        else:
            self._counts.text_fallback_calls += 1
            trace.retries += 1
            if trace.fallback_start is None:
                trace.fallback_start = _now()

        try:
            async with contextlib.aclosing(
                self._inner.generate_content_async(llm_request, stream=stream)
            ) as gen:
                async for resp in gen:
                    parts = (resp.content.parts if resp.content else None) or []
                    fn_calls = [p for p in parts if p.function_call is not None]
                    if len(fn_calls) > trace.raw_parallel_calls:
                        trace.raw_parallel_calls = len(fn_calls)
                    has_output = bool(fn_calls) or any(p.text and not p.thought for p in parts)
                    if has_output:
                        now = _now()
                        if trace.model_first_output is None:
                            trace.model_first_output = now
                        if self._role == "fallback" and trace.fallback_first_output is None:
                            trace.fallback_first_output = now
                        trace.answered_model = f"{self._role}:{self.model}"
                    if resp.error_code:
                        err = f"LlmResponseError(code={resp.error_code})"
                        trace.errors.append(err)
                        print(
                            f"  ERROR [llm:{self._role}:{self.model}] LlmResponse "
                            f"status={resp.error_code}",
                            flush=True,
                        )
                    yield resp
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err = _print_error(f"llm:{self._role}:{self.model}", exc, self._holder.project)
            trace.errors.append(err)
            raise


class _ForceTimeoutLlm(BaseLlm):
    """Sleeps past CircuitBreakerLlm's primary first-token timeout with zero network calls."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    _delay_seconds: float = PrivateAttr()

    def __init__(self, *, model: str, delay_seconds: float) -> None:
        super().__init__(model=model)
        self._delay_seconds = delay_seconds

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        _ = (llm_request, stream)
        await asyncio.sleep(self._delay_seconds)
        if False:  # pragma: no cover
            yield LlmResponse()


class _ObservedClassifier:
    """Wraps SafetyClassifier to record screening wall-clock time and exact errors."""

    def __init__(
        self,
        inner: SafetyClassifier,
        holder: TraceHolder,
        counts: CallCounts,
    ) -> None:
        self._inner = inner
        self._holder = holder
        self._counts = counts

    async def classify(
        self,
        text: str,
        *,
        mode: Literal["emergency_and_medical", "medical_only"],
    ) -> ClassifierDecision:
        self._counts.classifier_calls += 1
        trace = self._holder.current
        if trace.screen_start is None:
            trace.screen_start = _now()
        try:
            return await self._inner.classify(text, mode=mode)
        except Exception as exc:
            err = _print_error("screen:classifier", exc, self._holder.project)
            trace.errors.append(err)
            raise
        finally:
            trace.screen_end = _now()


class _ObservedModelArmor:
    """Wraps ModelArmorScreener to record errors and call counts."""

    def __init__(
        self,
        inner: ModelArmorScreener,
        holder: TraceHolder,
        counts: CallCounts,
        *,
        is_real: bool,
    ) -> None:
        self._inner = inner
        self._holder = holder
        self._counts = counts
        self._is_real = is_real

    async def screen(self, text: str) -> ModelArmorResult:
        if self._is_real:
            self._counts.model_armor_calls += 1
        trace = self._holder.current
        if trace.screen_start is None:
            trace.screen_start = _now()
        try:
            return await self._inner.screen(text)
        except Exception as exc:
            err = _print_error("screen:model_armor", exc, self._holder.project)
            trace.errors.append(err)
            raise
        finally:
            trace.screen_end = _now()


class _ObservedIngress(LiveIngress):
    """Wraps STT ingress to count sessions and print exact STT errors."""

    def __init__(self, inner: LiveIngress, holder: TraceHolder, counts: CallCounts) -> None:
        self._inner = inner
        self._holder = holder
        self._counts = counts

    async def __call__(self, audio: AsyncIterator[types.Blob]) -> AsyncGenerator[IngressEvent]:
        self._counts.stt_sessions += 1
        try:
            async with contextlib.aclosing(self._inner(audio)) as events:
                async for ev in events:
                    yield ev
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err = _print_error("stt", exc, self._holder.project)
            self._holder.current.errors.append(err)
            raise


class _ObservedEgress(LiveEgress):
    """Wraps TTS egress to record first audio timing, reply IDs, and exact TTS errors."""

    def __init__(
        self,
        inner: LiveEgress,
        holder: TraceHolder,
        hooks: RecordingVoiceHooks,
        counts: CallCounts,
    ) -> None:
        self._inner = inner
        self._holder = holder
        self._hooks = hooks
        self._counts = counts

    async def __call__(
        self,
        text: AsyncIterator[str],
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent]:
        self._hooks.next_reply_id()
        trace = self._holder.current
        saw_text = False

        async def _tapped() -> AsyncIterator[str]:
            nonlocal saw_text
            async for piece in text:
                if piece and not saw_text:
                    saw_text = True
                    self._counts.tts_global_calls += 1
                    if trace.tts_text_in is None:
                        trace.tts_text_in = _now()
                yield piece

        try:
            async with contextlib.aclosing(self._inner(_tapped(), cancel=cancel)) as events:
                async for ev in events:
                    if isinstance(ev, AudioChunk) and trace.tts_first_audio is None:
                        trace.tts_first_audio = _now()
                    yield ev
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err = _print_error("tts", exc, self._holder.project)
            trace.errors.append(err)
            raise


class _ObservedHooks(RecordingVoiceHooks):
    """RecordingVoiceHooks that also marks slow_fired on the active TurnTrace."""

    def __init__(self, holder: TraceHolder) -> None:
        super().__init__()
        self._holder = holder

    def on_slow_reply(self) -> None:
        super().on_slow_reply()
        self._holder.current.slow_fired = True


# --------------------------------------------------------------------------------------------
# In-memory scheduling-api & per-call runner
# --------------------------------------------------------------------------------------------


@dataclass
class InMemoryApiStack:
    api_clock: ApiFixedClock
    agent_clock: AgentFixedClock
    repo: InMemoryAppointmentRepository
    api_http: httpx.AsyncClient
    api_client: SchedulingApiClient
    session_ref_hash: str
    client_ip_hash: str

    async def aclose(self) -> None:
        await self.api_client.aclose()
        await self.api_http.aclose()


def _build_api_stack() -> InMemoryApiStack:
    api_clock = ApiFixedClock(FROZEN_START)
    agent_clock = AgentFixedClock(FROZEN_START.astimezone(UTC))
    api_settings = SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr("spike6-slot-hmac-key-32-bytes-minimum!!"),
        appointment_token_hmac_key=SecretStr("spike6-appt-hmac-key-32-bytes-minimum!!"),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        trust_local_gateway_headers=True,
        otel_exporter="none",
    )
    container = build_in_memory_container(
        settings=api_settings,
        clock=api_clock,
        code_generator=CrockfordCodeGenerator(),
    )
    app = create_app(settings=api_settings, container=container)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    if not isinstance(container.repo, InMemoryAppointmentRepository):
        raise TypeError("Expected InMemoryAppointmentRepository")
    session_ref_hash = container.hasher.hash_session_ref("spike6-session")
    client_ip_hash = container.hasher.hash_client_ip_prefix("198.51.100.0/24")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    api_http = httpx.AsyncClient(
        transport=transport,
        base_url="http://scheduling-api.local",
        headers={
            "X-Session-Ref-Hash": session_ref_hash,
            "X-Client-Ip-Hash": client_ip_hash,
        },
    )
    api_client = SchedulingApiClient(
        base_url="http://scheduling-api.local",
        id_token_provider=NoopIdTokenProvider(),
        http_client=api_http,
        read_max_retries=0,
        mutation_max_retries=0,
    )
    return InMemoryApiStack(
        api_clock=api_clock,
        agent_clock=agent_clock,
        repo=container.repo,
        api_http=api_http,
        api_client=api_client,
        session_ref_hash=session_ref_hash,
        client_ip_hash=client_ip_hash,
    )


async def _seed_existing_appointment(api: InMemoryApiStack) -> str:
    """Book one real appointment for Jordan Ellis (1987-03-04) and return its confirmation code."""
    avail = await api.api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 12, 2),
        date_to=date(2026, 12, 5),
        session_ref_hash=api.session_ref_hash,
        client_ip_hash=api.client_ip_hash,
    )
    slot = avail.slots[0]
    booked = await api.api_client.book_appointment(
        BookAppointmentRequest(
            slot_id=slot.slot_id,
            patient=PatientInput(name="Jordan Ellis", dob=date(1987, 3, 4)),
        ),
        idempotency_key="spike6-seed-booking",
        session_ref_hash=api.session_ref_hash,
        client_ip_hash=api.client_ip_hash,
    )
    return booked.appointment.confirmation_code


@dataclass
class LiveClients:
    stt: GeminiSTT
    tts: GeminiTTS
    primary_llm: Gemini
    fallback_llm: Gemini
    classifier: SafetyClassifier
    model_armor: ModelArmorScreener
    model_armor_is_real: bool


def _build_live_clients(settings: AgentSettings) -> LiveClients:
    stt_ck = vertex_client_kwargs(settings, settings.voice_stt_location)
    tts_ck = vertex_client_kwargs(settings, settings.voice_tts_location)
    txt_ck = vertex_client_kwargs(settings, settings.voice_text_location)
    stt = GeminiSTT(
        model=Gemini(model=settings.voice_stt_model, client_kwargs=stt_ck),
        audio_transcription_config=types.AudioTranscriptionConfig(language_codes=["en-US"]),
    )
    tts = GeminiTTS(
        model=Gemini(model=settings.voice_tts_model, client_kwargs=tts_ck),
        speech_config=settings.voice_tts_voice,
    )
    primary = Gemini(model=settings.voice_text_model, client_kwargs=txt_ck)
    fallback = Gemini(model=settings.voice_fallback_model, client_kwargs=txt_ck)
    classifier, model_armor = build_default_screeners(settings)
    model_armor_is_real = bool(settings.model_armor_template_id)
    return LiveClients(
        stt=stt,
        tts=tts,
        primary_llm=primary,
        fallback_llm=fallback,
        classifier=classifier,
        model_armor=model_armor,
        model_armor_is_real=model_armor_is_real,
    )


def _format_turn_line(label: str, trace: TurnTrace) -> str:
    tools = ",".join(trace.tool_calls) if trace.tool_calls else "-"
    apology_flag = " APOLOGY" if trace.apology else ""
    slow_flag = " SLOW" if trace.slow_fired else ""
    err_flag = f" errs={len(trace.errors)}" if trace.errors else ""
    return (
        f"  {label:<24} stt={_ms(trace.stt_s)} screen={_ms(trace.screen_s)} "
        f"llm={_ms(trace.model_first_s)} tts={_ms(trace.tts_first_s)} "
        f"e2e={_ms(trace.e2e_s)} ms | model={trace.answered_model} "
        f"retries={trace.retries} tools={tools}{slow_flag}{apology_flag}{err_flag} "
        f"heard={trace.heard.strip()[:60]!r}"
    )


async def _run_voice_call(
    *,
    settings: AgentSettings,
    api: InMemoryApiStack,
    text_model: BaseLlm,
    raw_stt: LiveIngress,
    raw_tts: LiveEgress,
    classifier: SafetyClassifier,
    model_armor: ModelArmorScreener,
    model_armor_is_real: bool,
    holder: TraceHolder,
    counts: CallCounts,
    turns: list[tuple[str, str, bytes | None]],
    call_id: str,
    dry_run: bool,
    lead_s: float,
) -> list[tuple[str, TurnTrace]]:
    """Run one multi-turn voice call through build_voice_agent + Runner.run_live."""
    turn_state = VoiceTurnState()
    hooks = _ObservedHooks(holder)
    obs_classifier = _ObservedClassifier(classifier, holder, counts)
    obs_armor = _ObservedModelArmor(model_armor, holder, counts, is_real=model_armor_is_real)
    screener = VoiceTurnScreener(
        classifier=obs_classifier,
        model_armor=obs_armor,
        budget_seconds=settings.screening_timeout_seconds,
    )
    stt = _ObservedIngress(raw_stt, holder, counts)
    tts = _ObservedEgress(raw_tts, holder, hooks, counts)
    services = VoiceAgentServices(
        api_client=api.api_client,
        clock=api.agent_clock,
        classifier=obs_classifier,
        model_armor=obs_armor,
        text_model=text_model,
    )
    agent = build_voice_agent(
        settings,
        turn=turn_state,
        hooks=hooks,
        stt=stt,
        tts=tts,
        services=services,
        screener=screener,
    )
    sessions = InMemorySessionService()
    runner = Runner(agent=agent, app_name="spike6", session_service=sessions)
    await sessions.create_session(app_name="spike6", user_id="u1", session_id=call_id)
    queue = LiveRequestQueue()
    queue.send(
        LiveRequest(
            state_delta=build_temp_request_context_delta(
                client_ip_hash=api.client_ip_hash,
                session_ref_hash=api.session_ref_hash,
            )
        )
    )

    mic = Mic(queue) if not dry_run else None
    if dry_run:
        queue.send_realtime(_blob(SILENCE_FRAME))

    async def _consume() -> None:
        try:
            async for ev in runner.run_live(
                user_id="u1",
                session_id=call_id,
                live_request_queue=queue,
                run_config=RunConfig(response_modalities=[types.Modality.AUDIO]),
            ):
                t = _now()
                tr = holder.current
                if ev.input_transcription and ev.input_transcription.finished:
                    if tr.stt_final is None:
                        tr.stt_final = t
                    tr.caller_heard += (ev.input_transcription.text or "") + " "
                for part in (ev.content.parts if ev.content else None) or []:
                    if part.function_call is not None and part.function_call.name:
                        tr.tool_calls.append(part.function_call.name)
                    if part.function_response is not None and part.function_response.name:
                        resp = part.function_response.response or {}
                        tr.tool_responses.append(
                            (
                                part.function_response.name,
                                str(resp.get("status", "")),
                                resp.get("reason"),
                            )
                        )
                if ev.output_transcription and ev.output_transcription.finished:
                    tr.heard += ev.output_transcription.text or ""
                if ev.error_code:
                    err = f"EventError(code={ev.error_code})"
                    tr.errors.append(err)
                    print(f"  ERROR [run_live] Event error_code={ev.error_code}", flush=True)
                    tr.complete.set()
                if ev.turn_complete and tr.stt_final is not None:
                    turn_state.mark_played(hooks.current_reply_id())
                    if VOICE_TROUBLE_MESSAGE in tr.heard:
                        tr.apology = True
                    tr.complete.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err = _print_error("run_live", exc, holder.project)
            holder.current.errors.append(err)
            holder.current.complete.set()

    mic_task = asyncio.create_task(mic.run()) if mic is not None else None
    consumer = asyncio.create_task(_consume())
    results: list[tuple[str, TurnTrace]] = []
    try:
        await asyncio.sleep(lead_s)
        for label, text, pcm in turns:
            trace = holder.reset()
            if dry_run:
                if not isinstance(raw_stt, ScriptedIngress):
                    raise TypeError("Expected ScriptedIngress in dry-run mode")
                trace.eos = _now()
                raw_stt.say(text)
            else:
                if mic is None or pcm is None:
                    raise RuntimeError("Missing mic or synthesized PCM in live mode")
                mic.say(pcm)
            try:
                await asyncio.wait_for(trace.complete.wait(), timeout=TURN_TIMEOUT_S)
            except TimeoutError as exc:
                err = _print_error(f"turn:{label}", exc, holder.project)
                trace.errors.append(err)
            if not dry_run and mic is not None:
                trace.eos = mic.eos
            print(_format_turn_line(label, trace), flush=True)
            results.append((label, trace))
            await asyncio.sleep(0.05 if dry_run else 0.8)
    finally:
        if mic is not None:
            mic.stop()
        queue.close()
        if dry_run and isinstance(raw_stt, ScriptedIngress):
            raw_stt.close()
        tasks = [t for t in (mic_task, consumer) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await screener.aclose()
    return results


# --------------------------------------------------------------------------------------------
# Dry-run ScriptedLlm builders
# --------------------------------------------------------------------------------------------


def _dry_circuit_breaker(
    settings: AgentSettings,
    *,
    primary_steps: list[Any],
    fallback_steps: list[Any],
    holder: TraceHolder,
    counts: CallCounts,
    force_primary_timeout: bool = False,
) -> tuple[CircuitBreakerLlm, ModelCircuitBreaker]:
    primary_raw: BaseLlm = (
        _ForceTimeoutLlm(
            model=settings.voice_text_model,
            delay_seconds=settings.voice_first_token_timeout_seconds + 0.5,
        )
        if force_primary_timeout
        else ScriptedLlm(model=settings.voice_text_model, steps=primary_steps)
    )
    fallback_raw = ScriptedLlm(model=settings.voice_fallback_model, steps=fallback_steps)
    primary = _ObservedLlm(inner=primary_raw, holder=holder, role="primary", counts=counts)
    fallback = _ObservedLlm(inner=fallback_raw, holder=holder, role="fallback", counts=counts)
    breaker = ModelCircuitBreaker(
        primary_model=settings.voice_text_model,
        fallback_model=settings.voice_fallback_model,
        capacity_open_duration_seconds=settings.voice_circuit_open_seconds,
    )
    cb_llm = CircuitBreakerLlm(
        model=settings.voice_text_model,
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=settings.voice_first_token_timeout_seconds,
        fallback_first_token_timeout_seconds=settings.voice_fallback_first_token_timeout_seconds,
    )
    return cb_llm, breaker


def _live_circuit_breaker(
    settings: AgentSettings,
    *,
    clients: LiveClients,
    holder: TraceHolder,
    counts: CallCounts,
    force_primary_timeout: bool = False,
) -> tuple[CircuitBreakerLlm, ModelCircuitBreaker]:
    primary_raw: BaseLlm = (
        _ForceTimeoutLlm(
            model=settings.voice_text_model,
            delay_seconds=settings.voice_first_token_timeout_seconds + 2.0,
        )
        if force_primary_timeout
        else clients.primary_llm
    )
    primary = _ObservedLlm(inner=primary_raw, holder=holder, role="primary", counts=counts)
    fallback = _ObservedLlm(
        inner=clients.fallback_llm, holder=holder, role="fallback", counts=counts
    )
    breaker = ModelCircuitBreaker(
        primary_model=settings.voice_text_model,
        fallback_model=settings.voice_fallback_model,
        capacity_open_duration_seconds=settings.voice_circuit_open_seconds,
    )
    cb_llm = CircuitBreakerLlm(
        model=settings.voice_text_model,
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=settings.voice_first_token_timeout_seconds,
        fallback_first_token_timeout_seconds=settings.voice_fallback_first_token_timeout_seconds,
    )
    return cb_llm, breaker


# --------------------------------------------------------------------------------------------
# Part A: 30 tool turns + 30 direct turns
# --------------------------------------------------------------------------------------------


@dataclass
class PartASummary:
    tool_traces: list[TurnTrace] = field(default_factory=list)
    direct_traces: list[TurnTrace] = field(default_factory=list)


async def run_part_a(
    *,
    settings: AgentSettings,
    clients: LiveClients | None,
    holder: TraceHolder,
    counts: CallCounts,
    audio_cache: dict[str, bytes],
    n_calls: int,
    dry_run: bool,
    lead_s: float,
) -> PartASummary:
    print(f"\n=== Part A: {n_calls} tool turns + {n_calls} direct turns ===", flush=True)
    summary = PartASummary()
    api = _build_api_stack()
    try:
        cb_llm: CircuitBreakerLlm | None = None
        if not dry_run:
            if clients is None:
                raise RuntimeError("Live clients required")
            cb_llm, _ = _live_circuit_breaker(
                settings, clients=clients, holder=holder, counts=counts
            )
        for i in range(n_calls):
            tool_prompt = PART_A_TOOL_PROMPTS[i % len(PART_A_TOOL_PROMPTS)]
            if dry_run:
                steps = [
                    lambda _req, _tr: call_response("get_clinic_info", {"topic": "parking"}, "c1"),
                    lambda _req, _tr: text_response("Parking is free in Lot B."),
                    lambda _req, _tr: text_response("You are welcome. Have a great day."),
                ]
                call_llm, _ = _dry_circuit_breaker(
                    settings,
                    primary_steps=steps,
                    fallback_steps=[],
                    holder=holder,
                    counts=counts,
                )
                raw_stt: LiveIngress = ScriptedIngress()
                raw_tts: LiveEgress = TimedEgress(ms_per_char=0.2)
                clf: SafetyClassifier = ConfigurableClassifier()
                armor: ModelArmorScreener = ConfigurableModelArmor()
                armor_real = False
            else:
                if clients is None or cb_llm is None:
                    raise RuntimeError("Live clients required")
                call_llm = cb_llm
                raw_stt = clients.stt
                raw_tts = clients.tts
                clf = clients.classifier
                armor = clients.model_armor
                armor_real = clients.model_armor_is_real

            turns = [
                (f"A{i:02d}-tool", tool_prompt, audio_cache.get(tool_prompt)),
                (f"A{i:02d}-direct", PART_A_DIRECT_PROMPT, audio_cache.get(PART_A_DIRECT_PROMPT)),
            ]
            rows = await _run_voice_call(
                settings=settings,
                api=api,
                text_model=call_llm,
                raw_stt=raw_stt,
                raw_tts=raw_tts,
                classifier=clf,
                model_armor=armor,
                model_armor_is_real=armor_real,
                holder=holder,
                counts=counts,
                turns=turns,
                call_id=f"spike6-a-{i}",
                dry_run=dry_run,
                lead_s=lead_s if i == 0 else (0.02 if dry_run else 1.5),
            )
            if len(rows) >= 1:
                summary.tool_traces.append(rows[0][1])
            if len(rows) >= 2:
                summary.direct_traces.append(rows[1][1])
    finally:
        await api.aclose()
    return summary


# --------------------------------------------------------------------------------------------
# Part B: 10 runs with primary forced to time out (CircuitBreakerLlm -> Flash fallback)
# --------------------------------------------------------------------------------------------


@dataclass
class PartBSummary:
    traces: list[TurnTrace] = field(default_factory=list)


async def run_part_b(
    *,
    settings: AgentSettings,
    clients: LiveClients | None,
    holder: TraceHolder,
    counts: CallCounts,
    audio_cache: dict[str, bytes],
    n_runs: int,
    dry_run: bool,
    lead_s: float,
) -> PartBSummary:
    print(
        f"\n=== Part B: {n_runs} runs with primary forced to time out -> fallback ===",
        flush=True,
    )
    summary = PartBSummary()
    api = _build_api_stack()
    try:
        for i in range(n_runs):
            if dry_run:
                fb_steps = [
                    lambda _req, _tr: text_response("Parking is free in Lot B."),
                ]
                call_llm, _ = _dry_circuit_breaker(
                    settings,
                    primary_steps=[],
                    fallback_steps=fb_steps,
                    holder=holder,
                    counts=counts,
                    force_primary_timeout=True,
                )
                raw_stt: LiveIngress = ScriptedIngress()
                raw_tts: LiveEgress = TimedEgress(ms_per_char=0.2)
                clf: SafetyClassifier = ConfigurableClassifier()
                armor: ModelArmorScreener = ConfigurableModelArmor()
                armor_real = False
            else:
                if clients is None:
                    raise RuntimeError("Live clients required")
                call_llm, _ = _live_circuit_breaker(
                    settings,
                    clients=clients,
                    holder=holder,
                    counts=counts,
                    force_primary_timeout=True,
                )
                raw_stt = clients.stt
                raw_tts = clients.tts
                clf = clients.classifier
                armor = clients.model_armor
                armor_real = clients.model_armor_is_real

            rows = await _run_voice_call(
                settings=settings,
                api=api,
                text_model=call_llm,
                raw_stt=raw_stt,
                raw_tts=raw_tts,
                classifier=clf,
                model_armor=armor,
                model_armor_is_real=armor_real,
                holder=holder,
                counts=counts,
                turns=[(f"B{i:02d}-fallback", PART_B_PROMPT, audio_cache.get(PART_B_PROMPT))],
                call_id=f"spike6-b-{i}",
                dry_run=dry_run,
                lead_s=0.02 if dry_run else 1.5,
            )
            if rows:
                tr = rows[0][1]
                print(
                    f"    B{i:02d} fallback_first={_ms(tr.fallback_first_s)} ms "
                    f"answered={tr.answered_model} apology={tr.apology}",
                    flush=True,
                )
                summary.traces.append(tr)
    finally:
        await api.aclose()
    return summary


# --------------------------------------------------------------------------------------------
# Part C: 10 prompts inviting two parallel tool calls -> trimmed history acceptance
# --------------------------------------------------------------------------------------------


@dataclass
class PartCSummary:
    total_calls: int = 0
    parallel_emitted: int = 0
    trimmed_accepted: int = 0
    http_400_count: int = 0


async def run_part_c(
    *,
    settings: AgentSettings,
    clients: LiveClients | None,
    holder: TraceHolder,
    counts: CallCounts,
    audio_cache: dict[str, bytes],
    n_runs: int,
    dry_run: bool,
    lead_s: float,
) -> PartCSummary:
    print(f"\n=== Part C: {n_runs} prompts inviting two parallel tool calls ===", flush=True)
    summary = PartCSummary()
    api = _build_api_stack()
    try:
        cb_llm: CircuitBreakerLlm | None = None
        if not dry_run:
            if clients is None:
                raise RuntimeError("Live clients required")
            cb_llm, _ = _live_circuit_breaker(
                settings, clients=clients, holder=holder, counts=counts
            )
        for i in range(n_runs):
            prompt = PART_C_PROMPTS[i % len(PART_C_PROMPTS)]
            if dry_run:
                steps = [
                    lambda _req, _tr: parallel_call_response(
                        [
                            ("check_insurance", {"plan_name": "Aetna"}, "pc1", None),
                            ("get_clinic_info", {"topic": "parking"}, "pc2", None),
                        ]
                    ),
                    lambda _req, _tr: text_response("Yes, we accept Aetna."),
                    lambda _req, _tr: text_response("You are welcome."),
                ]
                call_llm, _ = _dry_circuit_breaker(
                    settings,
                    primary_steps=steps,
                    fallback_steps=[],
                    holder=holder,
                    counts=counts,
                )
                raw_stt: LiveIngress = ScriptedIngress()
                raw_tts: LiveEgress = TimedEgress(ms_per_char=0.2)
                clf: SafetyClassifier = ConfigurableClassifier()
                armor: ModelArmorScreener = ConfigurableModelArmor()
                armor_real = False
            else:
                if clients is None or cb_llm is None:
                    raise RuntimeError("Live clients required")
                call_llm = cb_llm
                raw_stt = clients.stt
                raw_tts = clients.tts
                clf = clients.classifier
                armor = clients.model_armor
                armor_real = clients.model_armor_is_real

            turns = [
                (f"C{i:02d}-parallel", prompt, audio_cache.get(prompt)),
                (f"C{i:02d}-followup", PART_C_FOLLOWUP, audio_cache.get(PART_C_FOLLOWUP)),
            ]
            rows = await _run_voice_call(
                settings=settings,
                api=api,
                text_model=call_llm,
                raw_stt=raw_stt,
                raw_tts=raw_tts,
                classifier=clf,
                model_armor=armor,
                model_armor_is_real=armor_real,
                holder=holder,
                counts=counts,
                turns=turns,
                call_id=f"spike6-c-{i}",
                dry_run=dry_run,
                lead_s=0.02 if dry_run else 1.5,
            )
            summary.total_calls += 1
            t1 = rows[0][1] if len(rows) >= 1 else TurnTrace()
            t2 = rows[1][1] if len(rows) >= 2 else TurnTrace()
            all_errs = t1.errors + t2.errors
            saw_400 = any("400" in e for e in all_errs)
            if saw_400:
                summary.http_400_count += 1
            if t1.raw_parallel_calls >= 2:
                summary.parallel_emitted += 1
                if not saw_400 and not t1.apology and not t2.apology:
                    summary.trimmed_accepted += 1
            print(
                f"    C{i:02d} raw_parallel_calls={t1.raw_parallel_calls} "
                f"saw_400={saw_400} t1_apology={t1.apology} t2_apology={t2.apology}",
                flush=True,
            )
    finally:
        await api.aclose()
    return summary


# --------------------------------------------------------------------------------------------
# Part D: 3 booking + 3 code lookup + 3 name lookup (blocked-then-retry in voice.md)
# --------------------------------------------------------------------------------------------


@dataclass
class PartDSummary:
    booking_passed: int = 0
    booking_total: int = 0
    code_lookup_passed: int = 0
    code_lookup_total: int = 0
    name_lookup_passed: int = 0
    name_lookup_total: int = 0


def _dry_booking_steps() -> list[Any]:
    def _propose(_req: LlmRequest, tr: list[dict[str, Any]]) -> LlmResponse:
        slots = tr[-1]["response"]["slots"]
        slot_ref = slots[0]["slot_ref"]
        return call_response(
            "propose_booking",
            {
                "slot_ref": slot_ref,
                "patient_name": "Jordan Ellis",
                "patient_dob": "1987-03-04",
            },
            "db2",
        )

    def _commit(_req: LlmRequest, tr: list[dict[str, Any]]) -> LlmResponse:
        pid = tr[-1]["response"]["pending_action_id"]
        return call_response("commit_pending_action", {"pending_action_id": pid}, "db3")

    return [
        lambda _req, _tr: call_response(
            "find_available_slots",
            {"type_id": "follow-up", "date_from": "2026-12-02", "date_to": "2026-12-03"},
            "db1",
        ),
        lambda _req, _tr: text_response(
            "I have Wednesday, December 2nd at 8 AM Mountain Time. Would that work?"
        ),
        _propose,
        _commit,
    ]


def _dry_code_lookup_steps(code: str) -> list[Any]:
    return [
        lambda _req, _tr: call_response("verify_patient", {"confirmation_code": code}, "dc1"),
        lambda _req, _tr: call_response("verify_patient", {"confirmation_code": code}, "dc2"),
        lambda _req, _tr: text_response("I found your follow-up appointment."),
    ]


def _dry_name_lookup_steps() -> list[Any]:
    return [
        lambda _req, _tr: call_response(
            "verify_patient",
            {"patient_name": "Jordan Ellis", "patient_dob": "1987-03-04"},
            "dn1",
        ),
        lambda _req, _tr: call_response(
            "verify_patient",
            {"patient_name": "Jordan Ellis", "patient_dob": "1987-03-04"},
            "dn2",
        ),
        lambda _req, _tr: text_response("I found your follow-up appointment."),
    ]


async def run_part_d(
    *,
    settings: AgentSettings,
    clients: LiveClients | None,
    holder: TraceHolder,
    counts: CallCounts,
    audio_cache: dict[str, bytes],
    workdir: Path | None,
    reps: int,
    dry_run: bool,
    lead_s: float,
    only: str | None = None,
    book_variant: Literal["period", "comma"] = "period",
) -> PartDSummary:
    print(
        f"\n=== Part D: {reps} booking + {reps} code lookup + {reps} name lookup ===",
        flush=True,
    )
    summary = PartDSummary()

    book_t1 = "I'd like to book a follow-up visit tomorrow morning."
    sep = ". My" if book_variant == "period" else ", my"
    book_t2 = (
        f"Let's take the first one{sep} name is Jordan Ellis, "
        "and my date of birth is March 4th, 1987."
        if dry_run
        else f"Let's take the first one{sep} name is Jordan Ellis, "
        "and my date of birth is March fourth, nineteen eighty-seven."
    )
    book_t3 = "Yes, please book it."
    yes_confirm = "Yes, that's right."
    name_lookup_t1 = (
        "I want to check my appointment. My name is Jordan Ellis, "
        "and my date of birth is March 4th, 1987."
        if dry_run
        else "I want to check my appointment. My name is Jordan Ellis, "
        "and my date of birth is March fourth, nineteen eighty-seven."
    )

    run_booking = only in (None, "booking")
    run_code = only in (None, "code")
    run_name = only in (None, "name")

    for rep in range(reps):
        # --- D1: Booking ---
        if run_booking:
            summary.booking_total += 1
            api = _build_api_stack()
            try:
                if dry_run:
                    call_llm, _ = _dry_circuit_breaker(
                        settings,
                        primary_steps=_dry_booking_steps(),
                        fallback_steps=[],
                        holder=holder,
                        counts=counts,
                    )
                    raw_stt: LiveIngress = ScriptedIngress()
                    raw_tts: LiveEgress = TimedEgress(ms_per_char=0.2)
                    clf: SafetyClassifier = ConfigurableClassifier()
                    armor: ModelArmorScreener = ConfigurableModelArmor()
                    armor_real = False
                else:
                    if clients is None:
                        raise RuntimeError("Live clients required")
                    call_llm, _ = _live_circuit_breaker(
                        settings, clients=clients, holder=holder, counts=counts
                    )
                    raw_stt = clients.stt
                    raw_tts = clients.tts
                    clf = clients.classifier
                    armor = clients.model_armor
                    armor_real = clients.model_armor_is_real

                rows = await _run_voice_call(
                    settings=settings,
                    api=api,
                    text_model=call_llm,
                    raw_stt=raw_stt,
                    raw_tts=raw_tts,
                    classifier=clf,
                    model_armor=armor,
                    model_armor_is_real=armor_real,
                    holder=holder,
                    counts=counts,
                    turns=[
                        (f"D-book{rep}-t1", book_t1, audio_cache.get(book_t1)),
                        (f"D-book{rep}-t2", book_t2, audio_cache.get(book_t2)),
                        (f"D-book{rep}-t3", book_t3, audio_cache.get(book_t3)),
                    ],
                    call_id=f"spike6-d-book-{rep}",
                    dry_run=dry_run,
                    lead_s=0.02 if dry_run else 1.5,
                )
                booked_ok = len(api.repo._appointments) == 1
                committed = any(
                    name == "commit_pending_action" and status == "ok"
                    for _lbl, tr in rows
                    for name, status, _rsn in tr.tool_responses
                )
                passed = booked_ok and committed
                if passed:
                    summary.booking_passed += 1
                print(
                    f"    D-book{rep} passed={passed} booked_count={len(api.repo._appointments)} "
                    f"committed={committed}",
                    flush=True,
                )
            finally:
                await api.aclose()

        # --- D2: Code lookup ---
        if run_code:
            summary.code_lookup_total += 1
            api = _build_api_stack()
            try:
                code = await _seed_existing_appointment(api)
                code_spoken = " ".join(list(code[:4])) + ", " + " ".join(list(code[4:]))
                code_t1 = f"I want to check my appointment. My confirmation code is {code_spoken}."
                code_pcm = (
                    _synth_pcm(code_t1, workdir, f"d_code_{rep}")
                    if (not dry_run and workdir is not None)
                    else None
                )
                if dry_run:
                    call_llm, _ = _dry_circuit_breaker(
                        settings,
                        primary_steps=_dry_code_lookup_steps(code),
                        fallback_steps=[],
                        holder=holder,
                        counts=counts,
                    )
                    raw_stt = ScriptedIngress()
                    raw_tts = TimedEgress(ms_per_char=0.2)
                    clf = ConfigurableClassifier()
                    armor = ConfigurableModelArmor()
                    armor_real = False
                else:
                    if clients is None:
                        raise RuntimeError("Live clients required")
                    call_llm, _ = _live_circuit_breaker(
                        settings, clients=clients, holder=holder, counts=counts
                    )
                    raw_stt = clients.stt
                    raw_tts = clients.tts
                    clf = clients.classifier
                    armor = clients.model_armor
                    armor_real = clients.model_armor_is_real

                rows = await _run_voice_call(
                    settings=settings,
                    api=api,
                    text_model=call_llm,
                    raw_stt=raw_stt,
                    raw_tts=raw_tts,
                    classifier=clf,
                    model_armor=armor,
                    model_armor_is_real=armor_real,
                    holder=holder,
                    counts=counts,
                    turns=[
                        (f"D-code{rep}-t1", code_t1, code_pcm),
                        (f"D-code{rep}-t2", yes_confirm, audio_cache.get(yes_confirm)),
                    ],
                    call_id=f"spike6-d-code-{rep}",
                    dry_run=dry_run,
                    lead_s=0.02 if dry_run else 1.5,
                )
                all_tr = [item for _lbl, tr in rows for item in tr.tool_responses]
                blocked_first = any(
                    n == "verify_patient" and s == "blocked" and r == "lookup_readback_required"
                    for n, s, r in all_tr
                )
                verified_after = any(n == "verify_patient" and s == "ok" for n, s, _r in all_tr)
                passed = blocked_first and verified_after
                if passed:
                    summary.code_lookup_passed += 1
                print(
                    f"    D-code{rep} passed={passed} blocked_first={blocked_first} "
                    f"verified_after={verified_after} stt_t1={rows[0][1].caller_heard.strip()!r}",
                    flush=True,
                )
            finally:
                await api.aclose()

        # --- D3: Name + DOB lookup ---
        if run_name:
            summary.name_lookup_total += 1
            api = _build_api_stack()
            try:
                await _seed_existing_appointment(api)
                if dry_run:
                    call_llm, _ = _dry_circuit_breaker(
                        settings,
                        primary_steps=_dry_name_lookup_steps(),
                        fallback_steps=[],
                        holder=holder,
                        counts=counts,
                    )
                    raw_stt = ScriptedIngress()
                    raw_tts = TimedEgress(ms_per_char=0.2)
                    clf = ConfigurableClassifier()
                    armor = ConfigurableModelArmor()
                    armor_real = False
                else:
                    if clients is None:
                        raise RuntimeError("Live clients required")
                    call_llm, _ = _live_circuit_breaker(
                        settings, clients=clients, holder=holder, counts=counts
                    )
                    raw_stt = clients.stt
                    raw_tts = clients.tts
                    clf = clients.classifier
                    armor = clients.model_armor
                    armor_real = clients.model_armor_is_real

                rows = await _run_voice_call(
                    settings=settings,
                    api=api,
                    text_model=call_llm,
                    raw_stt=raw_stt,
                    raw_tts=raw_tts,
                    classifier=clf,
                    model_armor=armor,
                    model_armor_is_real=armor_real,
                    holder=holder,
                    counts=counts,
                    turns=[
                        (f"D-name{rep}-t1", name_lookup_t1, audio_cache.get(name_lookup_t1)),
                        (f"D-name{rep}-t2", yes_confirm, audio_cache.get(yes_confirm)),
                    ],
                    call_id=f"spike6-d-name-{rep}",
                    dry_run=dry_run,
                    lead_s=0.02 if dry_run else 1.5,
                )
                all_tr = [item for _lbl, tr in rows for item in tr.tool_responses]
                blocked_first = any(
                    n == "verify_patient" and s == "blocked" and r == "lookup_readback_required"
                    for n, s, r in all_tr
                )
                verified_after = any(n == "verify_patient" and s == "ok" for n, s, _r in all_tr)
                passed = blocked_first and verified_after
                if passed:
                    summary.name_lookup_passed += 1
                print(
                    f"    D-name{rep} passed={passed} blocked_first={blocked_first} "
                    f"verified_after={verified_after} stt_t1={rows[0][1].caller_heard.strip()!r}",
                    flush=True,
                )
            finally:
                await api.aclose()

    return summary


# --------------------------------------------------------------------------------------------
# Part E: TTS -> STT round-trip for all 32 code chars, 10 dates, 10 spelled names
# --------------------------------------------------------------------------------------------


async def _tts_collect_24k(
    tts: GeminiTTS,
    text: str,
    counts: CallCounts,
    project: str | None,
    *,
    is_us: bool = False,
) -> tuple[bytes, float]:
    """Synthesize ``text`` via GeminiTTS; return (pcm_24k, first_chunk_s)."""
    if is_us:
        counts.tts_us_calls += 1
    else:
        counts.tts_global_calls += 1

    async def _gen() -> AsyncIterator[str]:
        yield text

    start = _now()
    first: float | None = None
    chunks: list[bytes] = []
    try:
        async with contextlib.aclosing(tts(_gen(), cancel=asyncio.Event())) as events:
            async for ev in events:
                if isinstance(ev, AudioChunk):
                    if first is None:
                        first = _now() - start
                    if ev.blob.data:
                        chunks.append(ev.blob.data)
    except Exception as exc:
        _print_error("part_e:tts" if not is_us else "us_tts", exc, project)
        raise
    return b"".join(chunks), (first if first is not None else (_now() - start))


async def _stt_collect_turns(
    stt: GeminiSTT,
    pcm_16k: bytes,
    counts: CallCounts,
    project: str | None,
    *,
    expect_turns: int = 1,
) -> list[str]:
    """Stream 16 kHz PCM into GeminiSTT and collect all final transcripts."""
    counts.stt_sessions += 1
    transcripts: list[str] = []
    done = asyncio.Event()

    async def _audio() -> AsyncIterator[types.Blob]:
        lead = b"\x00" * (FRAME_BYTES * 15)
        frames = _frames(lead + pcm_16k)
        start = _now()
        for i, frame in enumerate(frames):
            await asyncio.sleep(max(0.0, start + i * FRAME_MS / 1000 - _now()))
            yield _blob(frame)
        eos = _now()
        i = 0
        while not done.is_set() and i < 250:
            await asyncio.sleep(max(0.0, eos + i * FRAME_MS / 1000 - _now()))
            yield _blob(SILENCE_FRAME)
            i += 1

    try:
        async with asyncio.timeout(TURN_TIMEOUT_S):
            async with contextlib.aclosing(stt(_audio())) as events:
                async for ev in events:
                    if isinstance(ev, PartialTranscript):
                        continue
                    if isinstance(ev, UserTurnFinished):
                        transcripts.append(ev.text)
                        if len(transcripts) >= expect_turns:
                            done.set()
                            break
    except TimeoutError:
        if not transcripts:
            _print_error("part_e:stt", TimeoutError("no final transcript"), project)
    except Exception as exc:
        _print_error("part_e:stt", exc, project)
        raise
    return transcripts


@dataclass
class PartESummary:
    codes_total: int = 0
    codes_errors: int = 0
    dates_passed: int = 0
    dates_total: int = 0
    names_spelled_matched: int = 0
    names_identity_passed: int = 0
    names_total: int = 0


async def run_part_e(
    *,
    clients: LiveClients | None,
    counts: CallCounts,
    project: str | None,
    dry_run: bool,
) -> PartESummary:
    print(
        "\n=== Part E: TTS -> STT for 32 code chars (4 codes), 10 dates, 10 spelled names ===",
        flush=True,
    )
    summary = PartESummary()

    # 1. All 32 Crockford Base32 code characters (4 codes of 8 chars each)
    print("  -- E1: Spoken confirmation codes (all 32 Crockford Base32 characters) --", flush=True)
    for code in PART_E_CODES:
        summary.codes_total += 1
        spoken = speak_code(code)
        if dry_run:
            heard = spoken
        else:
            if clients is None:
                raise RuntimeError("Live clients required")
            try:
                pcm_24k, _ = await _tts_collect_24k(clients.tts, spoken, counts, project)
                pcm_16k = _resample_24k_to_16k(pcm_24k)
                turns = await _stt_collect_turns(clients.stt, pcm_16k, counts, project)
                heard = " | ".join(turns)
            except Exception:
                summary.codes_errors += 1
                heard = "<FAILED>"
        print(f"    code={code}  tts={spoken!r}\n                  stt={heard!r}", flush=True)

    # 2. 10 varied spoken dates of birth -> check_identity_from_patient(identity_texts(...))
    print("  -- E2: 10 varied spoken dates of birth --", flush=True)
    for label, segments, pause_ms, expected_dob, dry_stt in PART_E_DATES:
        summary.dates_total += 1
        if dry_run:
            transcripts = list(dry_stt)
        else:
            if clients is None:
                raise RuntimeError("Live clients required")
            try:
                pcm_parts: list[bytes] = []
                for idx, seg in enumerate(segments):
                    pcm_24k, _ = await _tts_collect_24k(clients.tts, seg, counts, project)
                    pcm_parts.append(_resample_24k_to_16k(pcm_24k))
                    if idx + 1 < len(segments) and pause_ms > 0:
                        silence_samples = int(SAMPLE_RATE_IN * pause_ms / 1000)
                        pcm_parts.append(b"\x00" * (silence_samples * 2))
                transcripts = await _stt_collect_turns(
                    clients.stt,
                    b"".join(pcm_parts),
                    counts,
                    project,
                    expect_turns=len(segments),
                )
            except Exception:
                transcripts = []

        prepared = identity_texts(["My name is Jordan Ellis.", *transcripts])
        decision = check_identity_from_patient(
            patient_name="Jordan Ellis",
            patient_dob=expected_dob.isoformat(),
            patient_texts=prepared,
        )
        if decision.allowed:
            summary.dates_passed += 1
        print(
            f"    {label:<24} expected={expected_dob.isoformat()} "
            f"identity_ok={decision.allowed} stt={transcripts!r}",
            flush=True,
        )

    # 3. 10 spelled names -> spelled_words + check_identity_from_patient
    print("  -- E3: 10 spelled names --", flush=True)
    for label, spoken_text, full_name, expected_spelled in PART_E_NAMES:
        summary.names_total += 1
        if dry_run:
            transcripts = [spoken_text]
        else:
            if clients is None:
                raise RuntimeError("Live clients required")
            try:
                pcm_24k, _ = await _tts_collect_24k(clients.tts, spoken_text, counts, project)
                pcm_16k = _resample_24k_to_16k(pcm_24k)
                transcripts = await _stt_collect_turns(clients.stt, pcm_16k, counts, project)
            except Exception:
                transcripts = []

        heard_joined = " ".join(transcripts)
        found_spelled = spelled_words(heard_joined)
        spelled_ok = expected_spelled in found_spelled
        if spelled_ok:
            summary.names_spelled_matched += 1
        prepared = identity_texts([*transcripts, "My date of birth is March 4, 1987."])
        id_dec = check_identity_from_patient(
            patient_name=full_name,
            patient_dob="1987-03-04",
            patient_texts=prepared,
        )
        if id_dec.allowed:
            summary.names_identity_passed += 1
        print(
            f"    {label:<16} spelled_ok={spelled_ok} id_ok={id_dec.allowed} "
            f"found={sorted(found_spelled)} stt={heard_joined!r}",
            flush=True,
        )

    return summary


# --------------------------------------------------------------------------------------------
# Part US_TTS: 10 calls to gemini-3.8-flash-lite-tts on `us`
# --------------------------------------------------------------------------------------------


@dataclass
class UsTtsSummary:
    total: int = 0
    ok: int = 0
    http_429: int = 0
    other_errors: int = 0
    latencies: list[float] = field(default_factory=list)


async def run_us_tts(
    *,
    settings: AgentSettings,
    counts: CallCounts,
    project: str | None,
    n_runs: int,
    dry_run: bool,
) -> UsTtsSummary:
    print(f"\n=== Part US_TTS: {n_runs} calls to {settings.voice_tts_model} on us ===", flush=True)
    summary = UsTtsSummary()
    us_tts: GeminiTTS | None = None
    if not dry_run:
        us_ck = vertex_client_kwargs(settings, "us")
        us_tts = GeminiTTS(
            model=Gemini(model=settings.voice_tts_model, client_kwargs=us_ck),
            speech_config=settings.voice_tts_voice,
        )
    for i in range(n_runs):
        summary.total += 1
        if dry_run:
            summary.ok += 1
            summary.latencies.append(0.01)
            print(f"  us_tts[{i:02d}] ok first={_ms(0.01)} ms (dry-run)", flush=True)
            continue
        if us_tts is None:
            raise RuntimeError("Live US TTS client required")
        try:
            _pcm, first_s = await _tts_collect_24k(
                us_tts, US_TTS_SENTENCE, counts, project, is_us=True
            )
            summary.ok += 1
            summary.latencies.append(first_s)
            print(f"  us_tts[{i:02d}] ok first={_ms(first_s)} ms", flush=True)
        except Exception as exc:
            if isinstance(exc, genai_errors.APIError) and exc.code == 429:
                summary.http_429 += 1
            else:
                summary.other_errors += 1
    return summary


# --------------------------------------------------------------------------------------------
# Summary & CLI
# --------------------------------------------------------------------------------------------


def _quantile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    ordered = sorted(vals)
    idx = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[idx]


def _fmt_dist(label: str, vals: list[float]) -> str:
    if not vals:
        return f"  {label:<44} n=0"
    ordered = sorted(vals)
    p50 = statistics.median(ordered)
    p95 = _quantile(ordered, 0.95)
    p99 = _quantile(ordered, 0.99)
    return (
        f"  {label:<44} n={len(ordered):<2} min={_ms(ordered[0])} "
        f"p50={_ms(p50)} p95={_ms(p95)} p99={_ms(p99)} max={_ms(ordered[-1])} ms"
    )


def _print_summary(
    *,
    a: PartASummary | None,
    b: PartBSummary | None,
    c: PartCSummary | None,
    d: PartDSummary | None,
    e: PartESummary | None,
    us_tts: UsTtsSummary | None,
    counts: CallCounts,
    dry_run: bool,
) -> None:
    print("\n=== Spike 6 Summary ===", flush=True)
    if a is not None:
        all_a = a.tool_traces + a.direct_traces
        apologies = sum(1 for t in all_a if t.apology)
        apology_pct = (100.0 * apologies / len(all_a)) if all_a else 0.0
        healthy_llm = [
            t.model_first_s
            for t in all_a
            if not t.apology and t.model_first_s is not None and not t.errors
        ]
        over_3s = sum(1 for v in healthy_llm if v > 3.0)
        print(
            f"  Part A: {len(all_a)} turns ({len(a.tool_traces)} tool, "
            f"{len(a.direct_traces)} direct) | "
            f"apologies={apologies}/{len(all_a)} ({apology_pct:.1f}%) | "
            f"healthy llm_first > 3s: {over_3s}/{len(healthy_llm)}",
            flush=True,
        )
        print(
            _fmt_dist(
                "A tool e2e (eos->first audio)",
                [t.e2e_s for t in a.tool_traces if t.e2e_s is not None],
            )
        )
        print(
            _fmt_dist(
                "A direct e2e (eos->first audio)",
                [t.e2e_s for t in a.direct_traces if t.e2e_s is not None],
            )
        )
        print(
            _fmt_dist(
                "A screening time",
                [t.screen_s for t in all_a if t.screen_s is not None],
            )
        )
        print(_fmt_dist("A healthy model first output", healthy_llm))
        print(
            _fmt_dist(
                "A TTS first audio",
                [t.tts_first_s for t in all_a if t.tts_first_s is not None],
            )
        )
    if b is not None:
        fb_vals = [t.fallback_first_s for t in b.traces if t.fallback_first_s is not None]
        answered_ok = sum(1 for t in b.traces if not t.apology and "fallback:" in t.answered_model)
        print(
            f"  Part B: fallback answered in time={answered_ok}/{len(b.traces)}",
            flush=True,
        )
        print(_fmt_dist("B fallback Flash first output", fb_vals))
    if c is not None:
        print(
            f"  Part C: calls={c.total_calls} parallel_emitted={c.parallel_emitted} "
            f"trimmed_accepted={c.trimmed_accepted} http_400={c.http_400_count}",
            flush=True,
        )
    if d is not None:
        tot_pass = d.booking_passed + d.code_lookup_passed + d.name_lookup_passed
        tot_all = d.booking_total + d.code_lookup_total + d.name_lookup_total
        print(
            f"  Part D: {tot_pass}/{tot_all} passed "
            f"(booking={d.booking_passed}/{d.booking_total}, "
            f"code_lookup={d.code_lookup_passed}/{d.code_lookup_total}, "
            f"name_lookup={d.name_lookup_passed}/{d.name_lookup_total})",
            flush=True,
        )
    if e is not None:
        print(
            f"  Part E: codes={e.codes_total - e.codes_errors}/{e.codes_total} ok | "
            f"dates_identity={e.dates_passed}/{e.dates_total} | "
            f"names_spelled={e.names_spelled_matched}/{e.names_total} "
            f"names_identity={e.names_identity_passed}/{e.names_total}",
            flush=True,
        )
    if us_tts is not None:
        print(
            f"  Part US_TTS: ok={us_tts.ok}/{us_tts.total} "
            f"http_429={us_tts.http_429} other_errors={us_tts.other_errors}",
            flush=True,
        )
    mode_tag = "DRY-RUN (0 GCP calls)" if dry_run else "REAL VERTEX AI"
    print(
        f"\n  Call counts [{mode_tag}]: "
        f"stt_sessions={counts.stt_sessions} "
        f"text_primary={counts.text_primary_calls} "
        f"text_fallback={counts.text_fallback_calls} "
        f"classifier={counts.classifier_calls} "
        f"model_armor={counts.model_armor_calls} "
        f"tts_global={counts.tts_global_calls} "
        f"tts_us={counts.tts_us_calls}",
        flush=True,
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="Run offline with V2.2 fakes.")
    parser.add_argument("--parts", default=",".join(ALL_PARTS), help="Comma-separated parts.")
    parser.add_argument("--a-calls", type=int, default=30)
    parser.add_argument("--b-runs", type=int, default=10)
    parser.add_argument("--c-runs", type=int, default=10)
    parser.add_argument("--d-reps", type=int, default=3)
    parser.add_argument(
        "--d-only",
        choices=("booking", "code", "name"),
        default=None,
        help="Optionally restrict Part D to one flow.",
    )
    parser.add_argument(
        "--d-book-variant",
        choices=("period", "comma"),
        default="period",
        help="Booking turn-2 prompt punctuation: 'period' (planned run 1) or 'comma' (re-run).",
    )
    parser.add_argument("--us-tts-runs", type=int, default=10)
    parser.add_argument("--lead-s", type=float, default=None)
    args = parser.parse_args()
    logging.disable(logging.INFO)

    parts = {p.strip().upper() for p in args.parts.split(",") if p.strip()}
    unknown = parts - set(ALL_PARTS)
    if unknown:
        sys.exit(f"Unknown --parts: {sorted(unknown)}; valid: {ALL_PARTS}")

    settings, project = _build_settings(dry_run=args.dry_run)
    lead_s = args.lead_s if args.lead_s is not None else (0.02 if args.dry_run else 3.0)
    counts = CallCounts()
    holder = TraceHolder(project)

    print(
        f"Spike 6 | mode={'DRY-RUN' if args.dry_run else 'LIVE Vertex AI'} "
        f"| parts={sorted(parts)} | primary={settings.voice_text_model} "
        f"| fallback={settings.voice_fallback_model} | stt={settings.voice_stt_model} "
        f"| tts={settings.voice_tts_model}",
        flush=True,
    )

    clients = None if args.dry_run else _build_live_clients(settings)
    if clients is not None:
        print(
            f"Screening: classifier={type(clients.classifier).__name__} "
            f"model_armor={type(clients.model_armor).__name__} "
            f"(real={clients.model_armor_is_real})",
            flush=True,
        )

    # Pre-synthesize fixed utterances via macOS `say` in live mode.
    audio_cache: dict[str, bytes] = {}
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        if not args.dry_run:
            fixed_texts = [
                *PART_A_TOOL_PROMPTS,
                PART_A_DIRECT_PROMPT,
                PART_B_PROMPT,
                *PART_C_PROMPTS,
                PART_C_FOLLOWUP,
                "I'd like to book a follow-up visit tomorrow morning.",
                (
                    "Let's take the first one. My name is Jordan Ellis, "
                    "and my date of birth is March fourth, nineteen eighty-seven."
                ),
                (
                    "Let's take the first one, my name is Jordan Ellis, "
                    "and my date of birth is March fourth, nineteen eighty-seven."
                ),
                "Yes, please book it.",
                "Yes, that's right.",
                (
                    "I want to check my appointment. My name is Jordan Ellis, "
                    "and my date of birth is March fourth, nineteen eighty-seven."
                ),
            ]
            for idx, txt in enumerate(dict.fromkeys(fixed_texts)):
                audio_cache[txt] = _synth_pcm(txt, workdir, f"u{idx:02d}")
            print(f"Synthesized {len(audio_cache)} fixed utterances via macOS say.", flush=True)

        a_res = (
            await run_part_a(
                settings=settings,
                clients=clients,
                holder=holder,
                counts=counts,
                audio_cache=audio_cache,
                n_calls=args.a_calls,
                dry_run=args.dry_run,
                lead_s=lead_s,
            )
            if "A" in parts
            else None
        )
        b_res = (
            await run_part_b(
                settings=settings,
                clients=clients,
                holder=holder,
                counts=counts,
                audio_cache=audio_cache,
                n_runs=args.b_runs,
                dry_run=args.dry_run,
                lead_s=lead_s,
            )
            if "B" in parts
            else None
        )
        c_res = (
            await run_part_c(
                settings=settings,
                clients=clients,
                holder=holder,
                counts=counts,
                audio_cache=audio_cache,
                n_runs=args.c_runs,
                dry_run=args.dry_run,
                lead_s=lead_s,
            )
            if "C" in parts
            else None
        )
        d_res = (
            await run_part_d(
                settings=settings,
                clients=clients,
                holder=holder,
                counts=counts,
                audio_cache=audio_cache,
                workdir=None if args.dry_run else workdir,
                reps=args.d_reps,
                dry_run=args.dry_run,
                lead_s=lead_s,
                only=args.d_only,
                book_variant=args.d_book_variant,
            )
            if "D" in parts
            else None
        )
        e_res = (
            await run_part_e(
                clients=clients,
                counts=counts,
                project=project,
                dry_run=args.dry_run,
            )
            if "E" in parts
            else None
        )
        us_tts_res = (
            await run_us_tts(
                settings=settings,
                counts=counts,
                project=project,
                n_runs=args.us_tts_runs,
                dry_run=args.dry_run,
            )
            if "US_TTS" in parts
            else None
        )

    _print_summary(
        a=a_res,
        b=b_res,
        c=c_res,
        d=d_res,
        e=e_res,
        us_tts=us_tts_res,
        counts=counts,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    asyncio.run(main())
