"""Spike 4 (Part 2 voice): offline checks of CascadeLive behaviour the voice design depends on.

Runs with zero network calls against the pinned ``google-adk`` (fake STT, fake TTS, fake text
model). Each scenario prints what it observed; nothing here is asserted, so a surprising result
is reported rather than hidden. Run with:

    uv run python -I docs/adr/spikes/spike4_voice_cascade_offline.py

Scenarios:
  A. Can ``before_tool_callback`` block a tool under ``run_live``, and what does the model see?
  B. The caller finishes speaking while a tool is still running: where does that user turn land
     in the request history, relative to the function call and its response?
  C. ``before_model_callback`` returns an ``LlmResponse`` under ``run_live`` (the Part 1 LLM-call
     cap does this): is it spoken, ignored, or does it end the call?
  D. Speech onset (barge-in) while the model is thinking about a write, and while a tool runs.
  E. A model-wrapper per-turn hook (``VoiceTurnGate``): screening in parallel with the model,
     holding output until screening passes, a fixed emergency reply with no model call, and a
     commit gate in ``before_tool_callback`` reading the caller's last words from a per-call
     object instead of ADK temp state.
  F. An ingress wrapper that holds a finished user turn while a tool is outstanding (the fix for
     B): does it keep the history well formed? F1 releases when the tool returns; F2 releases
     only after the reply to the tool result has finished (turn_complete or interrupted).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import google.adk
from google.adk.agents import LlmAgent, RunConfig
from google.adk.agents.callback_context import CallbackContext
from google.adk.events import Event
from google.adk.live import (
    AgentSpokenOutput,
    AudioChunk,
    CascadeLive,
    EgressEvent,
    IngressEvent,
    LiveEgress,
    LiveIngress,
    LiveRequestQueue,
    UserSpeechStarted,
    UserTurnFinished,
)
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from pydantic import ConfigDict, PrivateAttr

_T0 = time.perf_counter()
_AUDIO_IN = types.Blob(data=b"\x01\x02" * 16, mime_type="audio/pcm;rate=16000")
# Fake TTS speed: 24 kHz 16-bit mono is 48 bytes per ms; 15 ms of audio per character.
_MS_PER_CHAR = 15


def _now_ms() -> int:
    return int((time.perf_counter() - _T0) * 1000)


# --------------------------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------------------------


def _shape(contents: list[types.Content]) -> list[str]:
    """Compact role:kind view of a request history, e.g. ['user:text', 'model:fc:get_hours']."""
    out: list[str] = []
    for content in contents:
        for part in content.parts or []:
            if part.function_call is not None:
                out.append(f"{content.role}:fc:{part.function_call.name}")
            elif part.function_response is not None:
                out.append(f"{content.role}:fr:{part.function_response.name}")
            elif part.text:
                out.append(f"{content.role}:text:{part.text[:40]!r}")
    return out


def _malformed(shape: list[str]) -> list[str]:
    """Return problems: a function call not immediately followed by its response."""
    problems = []
    for i, item in enumerate(shape):
        if ":fc:" in item:
            name = item.split(":fc:")[1]
            nxt = shape[i + 1] if i + 1 < len(shape) else "<end>"
            if nxt != f"user:fr:{name}" and nxt != "<end>":
                problems.append(f"fc:{name} followed by {nxt}")
    return problems


class ScriptedLlm(BaseLlm):
    """Fake text model. ``script`` maps the latest user text (lowercased substring) to a reply.

    A reply is either text, or ('call', tool_name) to request a tool. After a tool response the
    model answers with ``after_tool[tool_name]``. ``think_ms`` delays the first response.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _script: list[tuple[str, Any]] = PrivateAttr(default_factory=list)
    _after_tool: dict[str, str] = PrivateAttr(default_factory=dict)
    _think_ms: int = PrivateAttr(default=0)
    _log: list[str] = PrivateAttr(default_factory=list)
    _shapes: list[list[str]] = PrivateAttr(default_factory=list)

    def __init__(
        self,
        *,
        script: list[tuple[str, Any]],
        after_tool: dict[str, str],
        log: list[str],
        think_ms: int = 0,
    ) -> None:
        super().__init__(model="fake-text")
        self._script = script
        self._after_tool = after_tool
        self._think_ms = think_ms
        self._log = log

    @property
    def shapes(self) -> list[list[str]]:
        return self._shapes

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        del stream
        shape = _shape(list(llm_request.contents))
        self._shapes.append(shape)
        self._log.append(f"{_now_ms():>5} inner_llm_call last={shape[-1] if shape else None}")
        if self._think_ms:
            await asyncio.sleep(self._think_ms / 1000)

        last = llm_request.contents[-1] if llm_request.contents else None
        last_part = last.parts[0] if last and last.parts else None
        if last_part is not None and last_part.function_response is not None:
            reply: Any = self._after_tool.get(last_part.function_response.name or "", "Done.")
        else:
            user_text = ""
            for content in llm_request.contents:
                if content.role == "user":
                    for part in content.parts or []:
                        if part.text:
                            user_text = part.text
            reply = "Sorry, could you say that again?"
            for needle, candidate in self._script:
                if needle in user_text.lower():
                    reply = candidate
                    break

        if isinstance(reply, tuple):
            _, tool_name = reply
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part(function_call=types.FunctionCall(name=tool_name, args={}))],
                ),
                partial=False,
            )
            return
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text=reply)]),
            partial=False,
            turn_complete=True,
        )


class ControlledSTT(LiveIngress):
    """Fake STT whose events are pushed by the scenario (``say`` / ``onset``)."""

    def __init__(self, log: list[str]) -> None:
        self._log = log
        self._events: asyncio.Queue[IngressEvent] = asyncio.Queue()

    def say(self, text: str) -> None:
        self._log.append(f"{_now_ms():>5} caller_says:{text!r}")
        self._events.put_nowait(UserTurnFinished(text=text))

    def onset(self) -> None:
        self._log.append(f"{_now_ms():>5} caller_speech_onset")
        self._events.put_nowait(UserSpeechStarted())

    async def __call__(self, audio: AsyncIterator[types.Blob]) -> AsyncGenerator[IngressEvent]:
        async def drain() -> None:
            async for _ in audio:
                pass

        drainer = asyncio.create_task(drain())
        try:
            while True:
                yield await self._events.get()
        finally:
            drainer.cancel()


class TimedTTS(LiveEgress):
    """Fake TTS: one sentence per text piece, audio length proportional to text length."""

    def __init__(self, log: list[str], transform: Callable[[str], str] | None = None) -> None:
        self._log = log
        self._transform = transform

    async def __call__(
        self, text: AsyncIterator[str], *, cancel: asyncio.Event
    ) -> AsyncGenerator[EgressEvent]:
        async for piece in text:
            if cancel.is_set():
                return
            spoken = self._transform(piece) if self._transform else piece
            if not spoken:
                continue
            self._log.append(f"{_now_ms():>5} tts:{spoken!r}")
            n_bytes = len(spoken) * _MS_PER_CHAR * 48
            yield AudioChunk(
                blob=types.Blob(data=b"\x00" * n_bytes, mime_type="audio/pcm;rate=24000")
            )
            yield AgentSpokenOutput(text=spoken + " ")


# --------------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------------


@dataclass
class Harness:
    """Runs one live call and records what the caller would see."""

    agent: LlmAgent
    stt: ControlledSTT
    log: list[str]
    events: list[Event] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    on_event: Callable[[Event], None] | None = None
    _task: asyncio.Task[None] | None = None
    _queue: LiveRequestQueue | None = None
    _session_service: InMemorySessionService | None = None

    async def start(self) -> None:
        self._session_service = InMemorySessionService()
        runner = Runner(agent=self.agent, app_name="spike4", session_service=self._session_service)
        await self._session_service.create_session(app_name="spike4", user_id="u1", session_id="s1")
        self._queue = LiveRequestQueue()
        self._queue.send_realtime(_AUDIO_IN)

        async def consume() -> None:
            try:
                async for ev in runner.run_live(
                    user_id="u1",
                    session_id="s1",
                    live_request_queue=self._queue,
                    run_config=RunConfig(response_modalities=[types.Modality.AUDIO]),
                ):
                    self.events.append(ev)
                    self._record(ev)
                    if self.on_event is not None:
                        self.on_event(ev)
            except Exception as exc:  # report, don't hide
                self.errors.append(f"{type(exc).__name__}: {exc}")
                self.log.append(f"{_now_ms():>5} run_live_raised:{type(exc).__name__}")

        self._task = asyncio.create_task(consume())
        await asyncio.sleep(0.05)

    def _record(self, ev: Event) -> None:
        t = _now_ms()
        if ev.interrupted:
            self.log.append(f"{t:>5} event:interrupted")
        if ev.error_code:
            self.log.append(f"{t:>5} event:error {ev.error_code}")
        if ev.output_transcription and ev.output_transcription.finished:
            self.log.append(f"{t:>5} event:heard {ev.output_transcription.text!r}")
        for part in (ev.content.parts if ev.content else None) or []:
            if part.function_call is not None:
                self.log.append(f"{t:>5} event:function_call {part.function_call.name}")
            if part.function_response is not None:
                resp = part.function_response.response
                self.log.append(
                    f"{t:>5} event:function_response {part.function_response.name} {resp}"
                )
            if part.text and not ev.partial and ev.author != "user":
                self.log.append(f"{t:>5} event:model_text {part.text!r}")
        if ev.turn_complete:
            self.log.append(f"{t:>5} event:turn_complete")

    async def stop(self) -> None:
        if self._queue is None or self._task is None:
            raise RuntimeError("start() was not called")
        self._queue.close()
        try:
            await asyncio.wait_for(self._task, timeout=3)
        except TimeoutError:
            self._task.cancel()
            self.log.append(f"{_now_ms():>5} run_live_did_not_end_on_close")

    async def session_shape(self) -> list[str]:
        if self._session_service is None:
            raise RuntimeError("start() was not called")
        session = await self._session_service.get_session(
            app_name="spike4", user_id="u1", session_id="s1"
        )
        if session is None:
            raise RuntimeError("session missing")
        out = []
        for ev in session.events:
            for part in (ev.content.parts if ev.content else None) or []:
                if part.function_call is not None:
                    out.append(f"{ev.author}:fc:{part.function_call.name}")
                elif part.function_response is not None:
                    out.append(f"{ev.author}:fr:{part.function_response.name}")
                elif part.text:
                    out.append(f"{ev.author}:text:{part.text[:30]!r}")
            if ev.input_transcription and ev.input_transcription.finished:
                out.append(f"{ev.author}:input_transcription:{ev.input_transcription.text!r}")
            if ev.output_transcription and ev.output_transcription.finished:
                out.append(
                    f"{ev.author}:output_transcription:{ev.output_transcription.text[:30]!r}"
                )
        return out


def _agent(
    model: BaseLlm,
    stt: LiveIngress,
    tts: LiveEgress,
    tools: list[Any],
    **callbacks: Callable[..., Any],
) -> LlmAgent:
    return LlmAgent(
        name="spike4_agent",
        model=CascadeLive(model=model, stt=stt, tts=tts),
        instruction="Riverbend scheduling assistant (spike).",
        tools=tools,
        **callbacks,
    )


def _print(title: str, lines: list[str]) -> None:
    print(f"\n=== {title} ===")
    for line in lines:
        print(f"  {line}")


# --------------------------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------------------------


async def scenario_a_before_tool_blocks() -> None:
    log: list[str] = []
    executed: list[str] = []

    def commit_pending_action() -> dict[str, str]:
        """Commit the pending booking."""
        executed.append("commit_pending_action")
        return {"status": "committed"}

    async def before_tool(
        tool: BaseTool, args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        del args, tool_context
        log.append(f"{_now_ms():>5} before_tool:{tool.name} -> BLOCK")
        return {"status": "blocked", "reason": "no_clear_yes"}

    stt = ControlledSTT(log)
    llm = ScriptedLlm(
        script=[("book", ("call", "commit_pending_action"))],
        after_tool={"commit_pending_action": "I could not book that yet."},
        log=log,
    )
    h = Harness(
        _agent(llm, stt, TimedTTS(log), [commit_pending_action], before_tool_callback=before_tool),
        stt,
        log,
    )
    await h.start()
    stt.say("book it now")
    await asyncio.sleep(1.5)
    await h.stop()
    log.append(f"tool body executed: {executed or 'no'}")
    log.append(f"model saw after block: {llm.shapes[-1] if llm.shapes else None}")
    log.append(f"run_live errors: {h.errors or 'none'}")
    _print("A. before_tool_callback returning a dict under run_live", log)


async def scenario_b_user_turn_during_tool() -> None:
    log: list[str] = []

    async def find_available_slots() -> dict[str, str]:
        """Look up open slots (slow)."""
        log.append(f"{_now_ms():>5} tool_start:find_available_slots")
        await asyncio.sleep(1.0)
        log.append(f"{_now_ms():>5} tool_end:find_available_slots")
        return {"status": "ok", "slots": "Tue 10:00"}

    stt = ControlledSTT(log)
    llm = ScriptedLlm(
        script=[("slots", ("call", "find_available_slots")), ("morning", "Mornings, noted.")],
        after_tool={"find_available_slots": "Tuesday at ten is open."},
        log=log,
    )
    h = Harness(_agent(llm, stt, TimedTTS(log), [find_available_slots]), stt, log)
    await h.start()
    stt.say("any slots next week")
    await asyncio.sleep(0.4)  # tool is running now
    stt.say("mornings if possible")
    await asyncio.sleep(2.5)
    await h.stop()
    for i, shape in enumerate(llm.shapes):
        log.append(f"request {i}: {shape}")
        problems = _malformed(shape)
        if problems:
            log.append(f"  MALFORMED for Gemini: {problems}")
    log.append(f"session events: {await h.session_shape()}")
    log.append(f"run_live errors: {h.errors or 'none'}")
    _print("B. Caller finishes a turn while a tool is running", log)


async def scenario_c_before_model_returns_response() -> None:
    log: list[str] = []
    fired = {"n": 0}

    async def before_model(
        callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        del callback_context, llm_request
        fired["n"] += 1
        if fired["n"] >= 2:
            log.append(f"{_now_ms():>5} before_model #{fired['n']} -> returns LIMIT response")
            return LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="LIMIT: please call the clinic.")],
                )
            )
        log.append(f"{_now_ms():>5} before_model #{fired['n']} -> None")
        return None

    stt = ControlledSTT(log)
    llm = ScriptedLlm(
        script=[("hours", "We open at eight."), ("park", "Park in Lot B.")], after_tool={}, log=log
    )
    h = Harness(_agent(llm, stt, TimedTTS(log), [], before_model_callback=before_model), stt, log)
    await h.start()
    stt.say("what are your hours")
    await asyncio.sleep(1.2)
    stt.say("where do I park")
    await asyncio.sleep(1.2)
    stt.say("what are your hours again")
    await asyncio.sleep(1.2)
    await h.stop()
    log.append(f"inner model calls: {len(llm.shapes)}")
    log.append(f"run_live errors: {h.errors or 'none'}")
    _print("C. before_model_callback returns an LlmResponse under run_live", log)


async def scenario_d_barge_in() -> None:
    log: list[str] = []
    executed: list[str] = []

    async def commit_pending_action() -> dict[str, str]:
        """Commit the pending booking (slow)."""
        executed.append("commit_pending_action")
        log.append(f"{_now_ms():>5} tool_start:commit_pending_action")
        await asyncio.sleep(0.8)
        log.append(f"{_now_ms():>5} tool_end:commit_pending_action")
        return {"status": "committed", "code": "7KQ4M2XD"}

    # D1: onset while the model is still thinking about a write.
    stt = ControlledSTT(log)
    llm = ScriptedLlm(
        script=[("yes", ("call", "commit_pending_action"))],
        after_tool={"commit_pending_action": "You're booked."},
        log=log,
        think_ms=600,
    )
    h = Harness(_agent(llm, stt, TimedTTS(log), [commit_pending_action]), stt, log)
    await h.start()
    log.append("-- D1: onset 300 ms into a 600 ms think that ends in a write call")
    stt.say("yes")
    await asyncio.sleep(0.3)
    stt.onset()
    await asyncio.sleep(1.5)
    await h.stop()
    log.append(f"D1 tool executed: {executed or 'no'}")

    # D2: onset while the write tool is running.
    executed.clear()
    stt2 = ControlledSTT(log)
    llm2 = ScriptedLlm(
        script=[("yes", ("call", "commit_pending_action"))],
        after_tool={"commit_pending_action": "You're booked, code seven K Q four."},
        log=log,
    )
    h2 = Harness(_agent(llm2, stt2, TimedTTS(log), [commit_pending_action]), stt2, log)
    await h2.start()
    log.append("-- D2: onset while the write tool is running")
    stt2.say("yes")
    await asyncio.sleep(0.3)
    stt2.onset()
    await asyncio.sleep(2.0)
    await h2.stop()
    log.append(f"D2 tool executed: {executed or 'no'}")

    # D3: onset partway through a long readback; what does history keep?
    stt3 = ControlledSTT(log)
    readback = (
        "Booking a new patient visit with Doctor Ortiz on Tuesday December fifteenth "
        "at ten A M Mountain Time. Shall I book it?"
    )
    llm3 = ScriptedLlm(script=[("book", readback)], after_tool={}, log=log)
    h3 = Harness(_agent(llm3, stt3, TimedTTS(log), []), stt3, log)
    await h3.start()
    log.append(
        f"-- D3: onset 700 ms into a readback of ~{len(readback) * _MS_PER_CHAR} ms of audio"
    )
    stt3.say("book the tuesday one")
    await asyncio.sleep(0.7)
    stt3.onset()
    stt3.say("wait")
    await asyncio.sleep(1.0)
    await h3.stop()
    log.append(f"D3 next request history: {llm3.shapes[-1] if llm3.shapes else None}")
    _print("D. Barge-in during thinking, during a write tool, and during a readback", log)


@dataclass
class VoiceTurnState:
    """Per-call state the voice pipeline owns (stands in for ADK temp: state)."""

    last_user_text: str = ""
    user_turns: int = 0
    llm_calls_this_turn: int = 0


class VoiceTurnGate(BaseLlm):
    """Per-turn hook as a model wrapper: screen in parallel, hold output, short-circuit."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _inner: BaseLlm = PrivateAttr()
    _state: VoiceTurnState = PrivateAttr()
    _log: list[str] = PrivateAttr(default_factory=list)

    def __init__(self, inner: BaseLlm, state: VoiceTurnState, log: list[str]) -> None:
        super().__init__(model=inner.model)
        self._inner = inner
        self._state = state
        self._log = log

    async def _screen(self, text: str) -> str:
        await asyncio.sleep(0.3)  # stands in for the classifier + Model Armor
        return "emergency" if "chest pain" in text.lower() else "ok"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        last = llm_request.contents[-1] if llm_request.contents else None
        new_user_turn = bool(
            last and last.role == "user" and last.parts and last.parts[0].text is not None
        )
        if not new_user_turn:
            self._state.llm_calls_this_turn += 1
            self._log.append(
                f"{_now_ms():>5} gate: continuation call #{self._state.llm_calls_this_turn}"
            )
            async for resp in self._inner.generate_content_async(llm_request, stream=stream):
                yield resp
            return

        text = (last.parts[0].text if last and last.parts else "") or ""
        self._state.last_user_text = text
        self._state.user_turns += 1
        self._state.llm_calls_this_turn = 1
        self._log.append(f"{_now_ms():>5} gate: new turn #{self._state.user_turns} {text!r}")

        screening = asyncio.create_task(self._screen(text))
        buffered: list[LlmResponse] = []

        async def run_inner() -> None:
            async for resp in self._inner.generate_content_async(llm_request, stream=stream):
                buffered.append(resp)

        inner = asyncio.create_task(run_inner())
        verdict = await screening
        self._log.append(f"{_now_ms():>5} gate: screening={verdict}")
        if verdict == "emergency":
            inner.cancel()
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="Please hang up and call nine one one now.")],
                ),
                partial=False,
                turn_complete=True,
            )
            return
        await inner
        self._log.append(f"{_now_ms():>5} gate: releasing {len(buffered)} held response(s)")
        for resp in buffered:
            yield resp


async def scenario_e_model_wrapper_hook() -> None:
    log: list[str] = []
    state = VoiceTurnState()
    executed: list[str] = []

    def commit_pending_action() -> dict[str, str]:
        """Commit the pending booking."""
        executed.append(state.last_user_text)
        return {"status": "committed"}

    async def before_tool(
        tool: BaseTool, args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        del args, tool_context
        ok = state.last_user_text.strip().lower().startswith("yes")
        log.append(
            f"{_now_ms():>5} commit gate reads {state.last_user_text!r} -> "
            f"{'allow' if ok else 'BLOCK'}"
        )
        return None if ok else {"status": "blocked", "reason": "no_clear_yes"}

    stt = ControlledSTT(log)
    inner = ScriptedLlm(
        script=[
            ("chest pain", "Let me find you an appointment."),
            ("maybe", ("call", "commit_pending_action")),  # a misbehaving model
            ("yes", ("call", "commit_pending_action")),
            ("book", "Tuesday at ten A M. Shall I book it?"),
        ],
        after_tool={"commit_pending_action": "Okay."},
        log=log,
        think_ms=150,
    )
    gate = VoiceTurnGate(inner, state, log)
    h = Harness(
        _agent(gate, stt, TimedTTS(log), [commit_pending_action], before_tool_callback=before_tool),
        stt,
        log,
    )
    await h.start()
    for utterance in ["book tuesday", "maybe", "yes please", "I have chest pain"]:
        stt.say(utterance)
        await asyncio.sleep(1.4)
    await h.stop()
    log.append(f"commits executed with caller words: {executed}")
    log.append(f"turns counted by gate: {state.user_turns}")
    log.append(f"run_live errors: {h.errors or 'none'}")
    _print("E. VoiceTurnGate model wrapper as the per-turn hook", log)


class HoldDuringToolIngress(LiveIngress):
    """Wraps an STT; holds UserTurnFinished while a tool call is outstanding."""

    def __init__(self, inner: LiveIngress, log: list[str]) -> None:
        self._inner = inner
        self._log = log
        self.tool_idle = asyncio.Event()
        self.tool_idle.set()

    async def __call__(self, audio: AsyncIterator[types.Blob]) -> AsyncGenerator[IngressEvent]:
        async for event in self._inner(audio):
            if isinstance(event, UserTurnFinished) and not self.tool_idle.is_set():
                self._log.append(f"{_now_ms():>5} ingress: holding {event.text!r} until tool done")
                await self.tool_idle.wait()
                await asyncio.sleep(0)  # let the function response reach the connection first
                self._log.append(f"{_now_ms():>5} ingress: releasing {event.text!r}")
            yield event


async def scenario_f_hold_during_tool() -> None:
    for variant in ("F1 release on tool return", "F2 release after the post-tool reply"):
        await _scenario_f(variant)


async def _scenario_f(variant: str) -> None:
    log: list[str] = []
    release_on_turn_end = variant.startswith("F2")
    stt = ControlledSTT(log)
    holder = HoldDuringToolIngress(stt, log)

    async def find_available_slots() -> dict[str, str]:
        """Look up open slots (slow)."""
        await asyncio.sleep(1.0)
        return {"status": "ok", "slots": "Tue 10:00"}

    async def before_tool(
        tool: BaseTool, args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        del tool, args, tool_context
        holder.tool_idle.clear()
        return None

    async def after_tool(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
        tool_response: dict[str, Any],
    ) -> dict[str, Any] | None:
        del tool, args, tool_context, tool_response
        if release_on_turn_end:
            waiting_for_reply["on"] = True
        else:
            # The function response reaches the connection after this returns.
            asyncio.get_running_loop().call_later(0.05, holder.tool_idle.set)
        return None

    waiting_for_reply = {"on": False}

    def on_event(ev: Event) -> None:
        if waiting_for_reply["on"] and (ev.turn_complete or ev.interrupted):
            waiting_for_reply["on"] = False
            holder.tool_idle.set()

    llm = ScriptedLlm(
        script=[("slots", ("call", "find_available_slots")), ("morning", "Mornings, noted.")],
        after_tool={"find_available_slots": "Tuesday at ten is open."},
        log=log,
    )
    h = Harness(
        _agent(
            llm,
            holder,
            TimedTTS(log),
            [find_available_slots],
            before_tool_callback=before_tool,
            after_tool_callback=after_tool,
        ),
        stt,
        log,
        on_event=on_event,
    )
    await h.start()
    stt.say("any slots next week")
    await asyncio.sleep(0.4)
    stt.say("mornings if possible")
    await asyncio.sleep(3.0)
    await h.stop()
    for i, shape in enumerate(llm.shapes):
        log.append(f"request {i}: {shape}")
        problems = _malformed(shape)
        if problems:
            log.append(f"  MALFORMED for Gemini: {problems}")
        if shape and shape[-1].startswith("model:"):
            log.append("  OUT OF ORDER: request ends with a model turn")
    log.append(f"run_live errors: {h.errors or 'none'}")
    _print(f"F. Ingress wrapper holding a user turn while a tool runs ({variant})", log)


async def main() -> None:
    print(f"google-adk {google.adk.__version__}; fake TTS speaks {_MS_PER_CHAR} ms per character")
    for scenario in (
        scenario_a_before_tool_blocks,
        scenario_b_user_turn_during_tool,
        scenario_c_before_model_returns_response,
        scenario_d_barge_in,
        scenario_e_model_wrapper_hook,
        scenario_f_hold_during_tool,
    ):
        try:
            await asyncio.wait_for(scenario(), timeout=20)
        except Exception as exc:  # report, don't hide
            print(f"\n=== {scenario.__name__} FAILED: {type(exc).__name__}: {exc} ===")


if __name__ == "__main__":
    asyncio.run(main())
