"""Reusable deterministic voice test fakes (shared by V2.2, V2.5, and V3.1)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from typing import Any, Literal

from google.adk.live import (
    AgentSpokenOutput,
    AudioChunk,
    EgressEvent,
    IngressEvent,
    LiveEgress,
    LiveIngress,
    PartialTranscript,
    UserSpeechStarted,
    UserTurnFinished,
)
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import ConfigDict, Field

from riverbend_agent.policy.screening import ClassifierDecision, ModelArmorResult

_CLOSE_SENTINEL = object()

StepReturn = (
    LlmResponse
    | list[LlmResponse]
    | Awaitable[LlmResponse | list[LlmResponse]]
    | AsyncGenerator[LlmResponse]
)
VoiceStepFactory = Callable[[LlmRequest, list[dict[str, Any]]], StepReturn]


def extract_tool_responses(llm_request: LlmRequest) -> list[dict[str, Any]]:
    """Extract all FunctionResponse dicts in chronological order from an ADK LlmRequest."""
    responses: list[dict[str, Any]] = []
    for content in llm_request.contents or []:
        for part in content.parts or []:
            if part.function_response is not None and isinstance(
                part.function_response.response, dict
            ):
                responses.append(
                    {
                        "name": part.function_response.name,
                        "response": dict(part.function_response.response),
                    }
                )
    return responses


def call_response(
    name: str,
    args: dict[str, Any],
    call_id: str,
    *,
    thought_signature: bytes | None = None,
) -> LlmResponse:
    """Build a final LlmResponse requesting a single tool call."""
    part = types.Part(
        function_call=types.FunctionCall(id=call_id, name=name, args=args),
        thought_signature=thought_signature,
    )
    return LlmResponse(
        content=types.Content(role="model", parts=[part]),
        partial=False,
    )


def parallel_call_response(
    calls: list[tuple[str, dict[str, Any], str, bytes | None]],
) -> LlmResponse:
    """Build a final LlmResponse containing multiple parallel function calls."""
    parts = [
        types.Part(
            function_call=types.FunctionCall(id=call_id, name=name, args=args),
            thought_signature=sig,
        )
        for name, args, call_id, sig in calls
    ]
    return LlmResponse(
        content=types.Content(role="model", parts=parts),
        partial=False,
    )


def text_response(text: str, *, partial: bool = False) -> LlmResponse:
    """Build an LlmResponse containing model text."""
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part.from_text(text=text)]),
        partial=partial,
    )


class ScriptedLlm(BaseLlm):
    """Deterministic BaseLlm supporting sync, async, delayed, and streaming scripted steps."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    steps: list[VoiceStepFactory] = Field(default_factory=list)
    recorded_requests: list[LlmRequest] = Field(default_factory=list)
    recorded_tool_responses: list[dict[str, Any]] = Field(default_factory=list)
    cancelled_count: int = 0

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        _ = stream
        self.recorded_requests.append(llm_request)
        tool_resps = extract_tool_responses(llm_request)
        self.recorded_tool_responses = tool_resps
        if not self.steps:
            raise AssertionError("ScriptedLlm ran out of scripted steps.")
        step_fn = self.steps.pop(0)
        try:
            produced = step_fn(llm_request, tool_resps)
            if inspect.isasyncgen(produced):
                async with contextlib.aclosing(produced) as agen:
                    async for item in agen:
                        yield item
                return
            if inspect.isawaitable(produced):
                produced = await produced
            if isinstance(produced, list):
                for item in produced:
                    yield item
            elif isinstance(produced, LlmResponse):
                yield produced
        except asyncio.CancelledError:
            self.cancelled_count += 1
            raise


class ScriptedIngress(LiveIngress):
    """Fake STT ingress controlled directly by tests (say, onset, partial, fail, close)."""

    def __init__(self) -> None:
        self._events: asyncio.Queue[object] = asyncio.Queue()
        self.received_audio_chunks: int = 0
        self.closed_count: int = 0

    def say(self, text: str) -> None:
        """Emit a final caller transcript."""
        self._events.put_nowait(UserTurnFinished(text=text))

    def onset(self) -> None:
        """Emit a speech-onset (barge-in) event."""
        self._events.put_nowait(UserSpeechStarted())

    def partial(self, text: str) -> None:
        """Emit an interim partial caller transcript."""
        self._events.put_nowait(PartialTranscript(text=text))

    def fail(self, exc: Exception) -> None:
        """Cause the ingress generator to raise ``exc``."""
        self._events.put_nowait(exc)

    def close(self) -> None:
        """End the ingress stream cleanly."""
        self._events.put_nowait(_CLOSE_SENTINEL)

    async def __call__(self, audio: AsyncIterator[types.Blob]) -> AsyncGenerator[IngressEvent]:
        async def _drain() -> None:
            async for _ in audio:
                self.received_audio_chunks += 1

        drainer = asyncio.create_task(_drain())
        try:
            while True:
                item = await self._events.get()
                if item is _CLOSE_SENTINEL:
                    return
                if isinstance(item, Exception):
                    raise item
                assert isinstance(item, (UserSpeechStarted, PartialTranscript, UserTurnFinished))
                yield item
        finally:
            self.closed_count += 1
            drainer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await drainer


class TimedEgress(LiveEgress):
    """Fake TTS egress generating 24 kHz PCM audio proportional to text length."""

    def __init__(
        self,
        *,
        ms_per_char: float = 1.0,
        on_start: Callable[[int], object] | None = None,
    ) -> None:
        self._ms_per_char = ms_per_char
        self._on_start = on_start
        self.call_count: int = 0
        self.spoken_replies: list[str] = []
        self.reply_pieces: list[list[str]] = []

    async def __call__(
        self,
        text: AsyncIterator[str],
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent]:
        self.call_count += 1
        call_num = self.call_count
        if self._on_start is not None:
            self._on_start(call_num)
        pieces: list[str] = []
        async for piece in text:
            if cancel.is_set():
                return
            if not piece:
                continue
            pieces.append(piece)
            # 24 kHz 16-bit mono PCM = 48 bytes/ms, keep even byte count.
            n_bytes = max(96, int(len(piece) * self._ms_per_char * 48))
            n_bytes += n_bytes % 2
            yield AudioChunk(
                blob=types.Blob(data=b"\x00" * n_bytes, mime_type="audio/pcm;rate=24000")
            )
            yield AgentSpokenOutput(text=piece)
        if pieces:
            self.reply_pieces.append(pieces)
            self.spoken_replies.append("".join(pieces))


class RecordingVoiceHooks:
    """In-memory VoiceTurnHooks implementation recording every callback for assertions."""

    def __init__(self) -> None:
        self.reply_id: int = 0
        self.speaking: bool = False
        self.tool_requested_count: int = 0
        self.tools_started: list[str] = []
        self.deferred_count: int = 0
        self.slow_reply_count: int = 0
        self.turn_limit_count: int = 0

    def next_reply_id(self) -> int:
        """Advance and return the reply id (called on each TTS start)."""
        self.reply_id += 1
        return self.reply_id

    def current_reply_id(self) -> int:
        """Return the current agent reply number."""
        return self.reply_id

    def caller_is_speaking(self) -> bool:
        """Return whether the test marked the caller as currently speaking."""
        return self.speaking

    def on_tool_requested(self) -> None:
        """Record that the gate released a function call."""
        self.tool_requested_count += 1

    def on_tool_started(self, tool_name: str) -> None:
        """Record that every tool gate passed and the tool started."""
        self.tools_started.append(tool_name)

    def on_reply_deferred(self) -> None:
        """Record that the gate stayed silent because the caller was speaking."""
        self.deferred_count += 1

    def on_slow_reply(self) -> None:
        """Record that the slow-reply threshold was reached."""
        self.slow_reply_count += 1

    def on_turn_limit(self) -> None:
        """Record that the voice turn limit was reached."""
        self.turn_limit_count += 1


class ConfigurableClassifier:
    """Test safety classifier supporting per-text verdicts, delays, gates, and errors."""

    def __init__(
        self,
        *,
        default: ClassifierDecision | None = None,
        by_substring: dict[str, ClassifierDecision | Exception] | None = None,
        delay_seconds: float = 0.0,
        gate: asyncio.Event | None = None,
    ) -> None:
        self._default = default or ClassifierDecision(
            is_active_emergency=False,
            is_medical_advice=False,
        )
        self._by_substring = by_substring or {}
        self._delay_seconds = delay_seconds
        self._gate = gate
        self.calls: list[tuple[str, str]] = []
        self.started: asyncio.Event = asyncio.Event()

    async def classify(
        self,
        text: str,
        *,
        mode: Literal["emergency_and_medical", "medical_only"],
    ) -> ClassifierDecision:
        self.calls.append((text, mode))
        self.started.set()
        if self._gate is not None:
            await self._gate.wait()
        if self._delay_seconds > 0:
            await asyncio.sleep(self._delay_seconds)
        lowered = text.lower()
        for needle, outcome in self._by_substring.items():
            if needle.lower() in lowered:
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
        return self._default


class ConfigurableModelArmor:
    """Test Model Armor screener supporting per-text matches, delays, and errors."""

    def __init__(
        self,
        *,
        matched_substrings: tuple[str, ...] = (),
        delay_seconds: float = 0.0,
        error: Exception | None = None,
    ) -> None:
        self._matched_substrings = matched_substrings
        self._delay_seconds = delay_seconds
        self._error = error
        self.calls: list[str] = []

    async def screen(self, text: str) -> ModelArmorResult:
        self.calls.append(text)
        if self._delay_seconds > 0:
            await asyncio.sleep(self._delay_seconds)
        if self._error is not None:
            raise self._error
        lowered = text.lower()
        if any(needle.lower() in lowered for needle in self._matched_substrings):
            return ModelArmorResult(
                matched=True,
                matched_filters=("pi_and_jailbreak",),
                blocking_filters=("pi_and_jailbreak",),
            )
        return ModelArmorResult(matched=False)
