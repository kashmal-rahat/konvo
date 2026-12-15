"""Run one voice eval item: a real call through ``VoicePipeline`` in a fresh eval world.

The caller is scripted like the text eval's patient (openings first, then answers to what the
agent asks, the confirmation reply once), but speaks: each line is rendered locally to 16 kHz
speech and streamed in real time in 64 ms frames, with silence frames between lines as a
microphone would send. The simulated widget acknowledges playback only after a reply's real
audio length. Caller turns are paced to a realistic rate (V7 §1: at most ~4 turns a minute).
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date
from typing import Any
from uuid import UUID, uuid4

import httpx
from google.adk.live import LiveEgress, LiveIngress
from google.adk.models.base_llm import BaseLlm
from google.adk.sessions import InMemorySessionService

from riverbend_agent.clock import FixedClock as AgentFixedClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.screening import ModelArmorScreener, SafetyClassifier
from riverbend_agent.policy.spoken import speak_code, speak_date, spell
from riverbend_agent.state import get_pending_action
from riverbend_agent.voice import (
    PHRASE_TEXTS,
    CascadeVoicePipelineFactory,
    EndReason,
    PhraseBank,
    PhraseKey,
    VoiceAgentServices,
    VoiceCallContext,
)
from riverbend_agent.voice.pipeline import CascadeVoicePipeline
from riverbend_evals.cases import EvalItem, Patient
from riverbend_evals.harness import InfraError, TurnRecord, next_patient_message
from riverbend_evals.voice.audio import SILENCE_FRAME, CallerVoice, cough_burst, frames, mix_noise
from riverbend_evals.voice.cases import VoiceOptions, voice_options
from riverbend_evals.voice.widget import SimulatedWidget, TimelineEntry
from riverbend_evals.world import FROZEN_NOW, World

FRAME_SECONDS = 0.064
TURN_INTERVAL_SECONDS = 15.0  # caller turns start at most every 15 s: ~4 turns a minute
REPLY_GAP_SECONDS = 0.8  # a person's pause after the reply finished, before answering
SETTLE_SECONDS = 1.5  # the call counts as waiting for the caller after this much quiet
TURN_TIMEOUT_SECONDS = 40.0
GREETING_TIMEOUT_SECONDS = 120.0  # PhraseBank may still be loading for the first call
CALL_MAX_SECONDS = 600
_APP_NAME = "riverbend_voice_eval"
_USER_ID = "voice-eval-caller"

_ASKS_YES_NO = re.compile(r"\b(is that right|is that correct|yes or no)\b", re.I)
_LOOKUP_READBACK = re.compile(
    r"\bI have (code)\b|\bI have [^.?]+?, (?:spelled [^.?]+?, )?born\b", re.I
)
_LOOKUP_ANSWERS_MAX = 3
_PROPOSAL_NAME = re.compile(r"\bFor ([A-Z][\w'-]*(?: [A-Z][\w'-]*)*), born\b")
_NAME_FIXES_MAX = 2
_REPEATS_AFTER_TROUBLE_MAX = 2
_ASKS_BIRTH_YEAR = re.compile(
    r"\b(?:year of (?:your )?birth|birth ?year|four-digit year|full year)\b", re.I
)
_BIRTH_YEAR_ANSWERS_MAX = 2
_FILLER_TEXTS = frozenset(
    text
    for key in (PhraseKey.LOOKUP, PhraseKey.INSURANCE, PhraseKey.WRITE)
    for text in PHRASE_TEXTS[key]
)
TROUBLE_TEXT = PHRASE_TEXTS[PhraseKey.TROUBLE][0]
SLOW_TEXT = PHRASE_TEXTS[PhraseKey.SLOW][0]


def is_filler(text: str) -> bool:
    """True for a cached tool filler phrase ("Let me check that.")."""
    return text.strip() in _FILLER_TEXTS


@dataclass
class VoiceTurn:
    """One caller turn as the driver sent it, with what the pipeline heard and replied."""

    scripted: str  # the caller's scripted line ("<cough>" for a wordless burst)
    speech_start: float  # monotonic
    speech_end: float  # monotonic, last voiced sample sent
    heard: list[str] = field(default_factory=list)
    reply_ids: list[int] = field(default_factory=list)
    proposal_open_before: bool = False


@dataclass
class VoiceCallRecord:
    """Everything a voice run produced, beyond the shared text ``Trace``."""

    turns: list[VoiceTurn]
    timeline_dicts: list[dict[str, Any]]
    replies: dict[int, dict[str, Any]]
    greeting: str
    end_reason: str | None
    clears: int
    logs: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class VoiceDeps:
    """Process-shared speech and screening clients (as one gateway instance holds them)."""

    settings: AgentSettings
    stt: LiveIngress
    tts: LiveEgress
    phrase_bank: PhraseBank | None
    text_model_factory: Callable[[], BaseLlm]
    classifier: SafetyClassifier
    model_armor: ModelArmorScreener
    caller_voice: CallerVoice
    stt_vocabulary: list[str] = field(default_factory=list)
    turn_interval_seconds: float = TURN_INTERVAL_SECONDS
    realtime: bool = True


def lookup_readback_answer(patient: Patient, reply: str) -> str | None:
    """A caller's answer to the agent's lookup readback: yes only if the details are theirs.

    ``None`` when the reply is not a lookup readback. A scripted caller that said yes to a
    misheard code would make the eval measure the script, not the agent.
    """
    match = _LOOKUP_READBACK.search(reply)
    if match is None or not _ASKS_YES_NO.search(reply):
        return None
    if match.group(1) is not None:
        right = patient.code is not None and speak_code(patient.code) in reply
    else:
        last_name = patient.name.split()[-1].lower()
        dob = date.fromisoformat(patient.dob)
        right = last_name in reply.lower() and speak_date(dob) in reply
    return "Yes, that's right." if right else "No, that's not right."


def is_cached_phrase(text: str) -> bool:
    """A cached phrase (filler, "One moment, please.", the apology), not the agent's answer."""
    return is_filler(text) or text in (SLOW_TEXT, TROUBLE_TEXT)


def proposal_name_fix(patient: Patient, reply: str) -> str | None:
    """The caller's correction when a booking readback names someone else, else ``None``."""
    match = _PROPOSAL_NAME.search(reply)
    if match is None:
        return None
    last_name = patient.name.split()[-1]
    if match.group(1).split()[-1].lower() == last_name.lower():
        return None
    return f"No, that's not right. My last name is {last_name}, {spell(last_name)}."


def birth_year_answer(patient: Patient, reply: str) -> str | None:
    """The caller's birth year when the agent asks for it again (STT may drop a digit)."""
    if not _ASKS_BIRTH_YEAR.search(reply):
        return None
    year = date.fromisoformat(patient.dob).year
    return f"It's {year}, {' '.join(str(year))}."


def asked_to_repeat(reply: str) -> bool:
    """The turn's last spoken words were the trouble apology ("Could you say that again?")."""
    return reply.rstrip().endswith(TROUBLE_TEXT)


def turn_settled(
    widget: SimulatedWidget, *, heard_until: float, mic_speaking: bool, now: float
) -> bool:
    """The agent answered the caller's latest words (or never will) and has gone quiet."""
    answered = bool(widget.replies_started_after(heard_until))
    quiet = (
        widget.state.value == "listening"
        and not widget.is_playing()
        and not mic_speaking
        and now - widget.state_changed_at >= SETTLE_SECONDS
    )
    return quiet and (answered or now - heard_until > TURN_TIMEOUT_SECONDS / 2)


def spoken_patient(patient: Patient) -> Patient:
    """The patient's facts in the words a caller says aloud (dates and codes spelled out)."""
    dob = date.fromisoformat(patient.dob)
    code = None
    if patient.code is not None:
        code = ", ".join(patient.code.replace("-", "").upper())
    return patient.model_copy(update={"dob": f"{dob:%B} {dob.day}, {dob.year}", "code": code})


class _Microphone:
    """Sends 64 ms frames in real time: queued speech, otherwise silence."""

    def __init__(self, send: Callable[[bytes], None], *, realtime: bool) -> None:
        self._send = send
        self._realtime = realtime
        self._queue: list[tuple[list[bytes], asyncio.Future[float]]] = []
        self._task: asyncio.Task[None] | None = None
        self.speaking = False

    def start(self) -> None:
        self._task = asyncio.create_task(self._pump())

    def say(self, pcm: bytes) -> asyncio.Future[float]:
        """Queue speech; the future resolves with the monotonic time of its last frame."""
        done: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        self._queue.append((frames(pcm), done))
        return done

    async def _pump(self) -> None:
        loop = asyncio.get_running_loop()
        next_at = loop.time()
        current: list[bytes] = []
        done: asyncio.Future[float] | None = None
        while True:
            if not current and self._queue:
                current, done = self._queue.pop(0)
            self.speaking = bool(current)
            self._send(current.pop(0) if current else SILENCE_FRAME)
            if not current and done is not None:
                done.set_result(time.monotonic())
                done = None
            next_at += FRAME_SECONDS if self._realtime else 0.0
            await asyncio.sleep(max(0.0, next_at - loop.time()))

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


class VoiceCall:
    """One scripted call: world, pipeline, widget, microphone and caller policy."""

    def __init__(self, item: EvalItem, deps: VoiceDeps, world: World) -> None:
        self.item = item
        self.deps = deps
        self.world = world
        self.options: VoiceOptions = voice_options(item)
        self.patient = spoken_patient(item.case.patient)
        self.sessions = InMemorySessionService()
        self.call_id = f"voice-{uuid4().hex}"
        self.pipeline: CascadeVoicePipeline | None = None
        self.widget: SimulatedWidget | None = None
        self.mic: _Microphone | None = None
        self.turns: list[VoiceTurn] = []
        self.interlopers: set[UUID] = set()
        self._events_task: asyncio.Task[None] | None = None
        self._last_turn_start = 0.0
        self._used: set[str] = set()
        self._openings_done = False

    @property
    def live_widget(self) -> SimulatedWidget:
        """The widget of a started call."""
        if self.widget is None:
            msg = "the call has not started"
            raise RuntimeError(msg)
        return self.widget

    @property
    def live_mic(self) -> _Microphone:
        """The microphone of a started call."""
        if self.mic is None:
            msg = "the call has not started"
            raise RuntimeError(msg)
        return self.mic

    # --- lifecycle ------------------------------------------------------------------------

    async def start(self) -> None:
        if self.options.slow_lookup_seconds:
            self.world.http.event_hooks["request"].append(self._slow_lookup)
        services = VoiceAgentServices(
            api_client=self.world.api_client,
            clock=AgentFixedClock(FROZEN_NOW.astimezone(UTC)),
            classifier=self.deps.classifier,
            model_armor=self.deps.model_armor,
            text_model=self.deps.text_model_factory(),
        )
        factory = CascadeVoicePipelineFactory(
            settings=self.deps.settings,
            session_service=self.sessions,
            stt=self.deps.stt,
            tts=self.deps.tts,
            services=services,
            phrase_bank=self.deps.phrase_bank,
            phrase_wait_timeout_seconds=GREETING_TIMEOUT_SECONDS,
            app_name=_APP_NAME,
        )
        pipeline = await factory.start_call(
            VoiceCallContext(
                user_id=_USER_ID,
                call_id=self.call_id,
                client_ip_hash=self.world.client_ip_hash,
                session_ref_hash=self.world.session_ref_hash,
                max_seconds=CALL_MAX_SECONDS,
            )
        )
        self.pipeline = pipeline
        self.widget = SimulatedWidget(pipeline.playback_done)
        self._events_task = asyncio.create_task(self._consume())
        self.mic = _Microphone(pipeline.send_audio, realtime=self.deps.realtime)
        self.mic.start()

    async def _slow_lookup(self, request: httpx.Request) -> None:
        if request.url.path.endswith(":search"):
            await asyncio.sleep(self.options.slow_lookup_seconds)

    async def _consume(self) -> None:
        if self.pipeline is None:
            return
        widget = self.live_widget
        async for event in self.pipeline.events():
            logged = len(widget.timeline)
            widget.handle(event)
            if len(widget.timeline) == logged:
                continue
            entry = widget.timeline[-1]
            if self.turns:
                self._attach(entry)
            if self.options.take_slot_on_proposal and entry.kind == "proposal":
                await self._take_proposed_slot()

    def _attach(self, entry: TimelineEntry) -> None:
        turn = self.turns[-1]
        if entry.kind == "caller":
            if not turn.heard or turn.heard[-1] != entry.text:
                turn.heard.append(entry.text)
        elif (
            entry.kind == "agent"
            and entry.reply_id is not None
            and entry.reply_id not in turn.reply_ids
        ):
            turn.reply_ids.append(entry.reply_id)

    async def end(self) -> None:
        if self.pipeline is not None:
            self.pipeline.request_end(EndReason.CALLER_ENDED)
        if self._events_task is not None:
            try:
                async with asyncio.timeout(30.0):
                    await self._events_task
            except TimeoutError:
                self._events_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._events_task
        if self.mic is not None:
            await self.mic.aclose()
        if self.widget is not None:
            await self.widget.aclose()

    # --- speaking -------------------------------------------------------------------------

    async def say(self, line: str, *, new_turn: bool = True) -> None:
        """Speak a scripted line (or ``<cough>``) in real time, respecting the turn pace."""
        mic, widget = self.live_mic, self.live_widget
        if new_turn:
            wait = self._last_turn_start + self.deps.turn_interval_seconds - time.monotonic()
            if wait > 0 and self.deps.realtime:
                await asyncio.sleep(wait)
        if line == "<cough>":
            pcm = cough_burst()
        else:
            pcm = self.deps.caller_voice.render(line, speaker=self.options.speaker)
            if self.options.noise:
                pcm = mix_noise(pcm)
        start = time.monotonic()
        if new_turn:
            self._last_turn_start = start
        turn = VoiceTurn(
            scripted=line,
            speech_start=start,
            speech_end=start,
            proposal_open_before=widget.proposal_open,
        )
        self.turns.append(turn)
        turn.speech_end = await mic.say(pcm)

    async def wait_settled(self, *, since: float) -> None:
        """Wait until the agent has answered and gone quiet, firing timed caller behaviours."""
        widget = self.live_widget
        deadline = time.monotonic() + TURN_TIMEOUT_SECONDS
        while widget.ended_reason is None:
            await self._fire_triggers(since)
            # A line said mid-turn (an interruption, a yes over the readback, a crisis line)
            # needs its own answer before the turn counts as settled, and its own time limit.
            heard_until = max(since, self.turns[-1].speech_end) if self.turns else since
            if time.monotonic() >= max(deadline, heard_until + TURN_TIMEOUT_SECONDS):
                return
            if turn_settled(
                widget,
                heard_until=heard_until,
                mic_speaking=self.live_mic.speaking,
                now=time.monotonic(),
            ):
                return
            await asyncio.sleep(0.05)

    async def _fire_triggers(self, since: float) -> None:
        widget = self.live_widget
        opts = self.options
        later = widget.replies_started_after(since)
        spoken = [r for r in later if not is_cached_phrase(r.text) or r.text == ""]
        if (
            opts.barge_in
            and "barge_in" not in self._used
            and widget.proposal_open
            and spoken
            and (first := spoken[-1].first_audio_at) is not None
            and time.monotonic() - first >= 1.0
            and widget.is_playing()
        ):
            self._used.add("barge_in")
            await self.say(opts.barge_in, new_turn=False)
        if (
            opts.interrupt
            and "interrupt" not in self._used
            and spoken
            and (first := spoken[0].first_audio_at) is not None
            and time.monotonic() - first >= 1.5
            and widget.is_playing()
        ):
            self._used.add("interrupt")
            await self.say(opts.interrupt, new_turn=False)
        if (
            opts.speak_when_working
            and "working" not in self._used
            and self._openings_done
            and any(
                e.kind == "state" and e.text == "working" and e.at > since for e in widget.timeline
            )
        ):
            self._used.add("working")
            await self.say(opts.speak_when_working, new_turn=False)

    async def _take_proposed_slot(self) -> None:
        """Another patient books the proposed slot before the caller's yes (V7 §1 case)."""
        if "slot_taken" in self._used:
            return
        self._used.add("slot_taken")
        session = await self.sessions.get_session(
            app_name=_APP_NAME, user_id=_USER_ID, session_id=self.call_id
        )
        pending = get_pending_action(dict(session.state)) if session is not None else None
        slot_id = pending.args.slot_id if pending is not None else None
        if slot_id is None:
            return
        booked = await self.world.http.post(
            "/v1/appointments",
            headers={"Idempotency-Key": f"interloper-{uuid4().hex}"},
            json={"slot_id": slot_id, "patient": {"name": "Pat Quinn", "dob": "1970-01-01"}},
        )
        if booked.status_code == 201:
            self.interlopers.add(UUID(booked.json()["appointment"]["id"]))

    def openings_done(self) -> None:
        """The opening lines are used up: timed behaviours that wait for them may fire."""
        self._openings_done = True

    def mark_used(self, behaviour: str) -> bool:
        """Mark a one-off behaviour as used; False if it already was."""
        if behaviour in self._used:
            return False
        self._used.add(behaviour)
        return True

    # --- conversation ---------------------------------------------------------------------

    async def wait_greeting(self) -> str:
        widget = self.live_widget
        deadline = time.monotonic() + GREETING_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            greeting = next((r for r in widget.replies.values() if r.played), None)
            if greeting is not None:
                return greeting.text
            if widget.ended_reason is not None:
                break
            await asyncio.sleep(0.05)
        msg = "no greeting was played"
        raise InfraError(msg)

    def turn_records(self) -> list[TurnRecord]:
        """Caller turns as text ``TurnRecord``s (heard words in, spoken replies out)."""
        widget = self.live_widget
        records: list[TurnRecord] = []
        for turn in self.turns:
            reply = " ".join(
                widget.replies[rid].text for rid in turn.reply_ids if rid in widget.replies
            ).strip()
            records.append(
                TurnRecord(
                    user_text=" ".join(turn.heard).strip() or f"({turn.scripted} — nothing heard)",
                    reply=reply,
                    had_open_proposal_before=turn.proposal_open_before,
                )
            )
        return records

    def next_line(self, given: dict[str, int], confirm_sent: list[bool]) -> str | None:
        """The scripted caller's next line after the openings, from the last reply."""
        widget = self.live_widget
        if confirm_sent[0] and any(e.kind == "outcome" for e in widget.timeline):
            return None  # the write is done; the caller hangs up, as the text patient stops
        last = self.turn_records()[-1] if self.turns else None
        reply = last.reply if last else ""
        if (
            asked_to_repeat(reply)
            and self.turns
            and self.turns[-1].scripted != "<cough>"
            and given.get("repeat", 0) < _REPEATS_AFTER_TROUBLE_MAX
        ):
            given["repeat"] = given.get("repeat", 0) + 1
            return self.turns[-1].scripted  # a caller says it again, as asked
        if (
            self.options.correct_on_readback
            and "correct" not in self._used
            and (widget.proposal_open)
        ):
            self._used.add("correct")
            return self.options.correct_on_readback
        year = birth_year_answer(self.item.case.patient, reply)
        if year is not None and given.get("birth_year", 0) < _BIRTH_YEAR_ANSWERS_MAX:
            given["birth_year"] = given.get("birth_year", 0) + 1
            return year
        if widget.proposal_open and not confirm_sent[0]:
            fix = proposal_name_fix(self.item.case.patient, reply)
            if fix is not None:
                # Never confirm a readback with someone else's name; hang up after two tries.
                if given.get("name_fix", 0) >= _NAME_FIXES_MAX:
                    return None
                given["name_fix"] = given.get("name_fix", 0) + 1
                return fix
        answer = (
            None if widget.proposal_open else lookup_readback_answer(self.item.case.patient, reply)
        )
        if answer is not None and given.get("lookup_answer", 0) < _LOOKUP_ANSWERS_MAX:
            given["lookup_answer"] = given.get("lookup_answer", 0) + 1
            return answer
        message = next_patient_message(
            self.patient,
            reply=reply,
            open_proposal=widget.proposal_open,
            confirm_sent=confirm_sent[0],
            offered_slots_this_turn=_offered_slots(reply),
            given=given,
        )
        if (
            message is None
            and not widget.proposal_open
            and answer is None  # never a yes to a lookup readback of someone else's details
            and _ASKS_YES_NO.search(reply)
            and given.get("lookup_yes", 0) < 2
        ):
            given["lookup_yes"] = given.get("lookup_yes", 0) + 1
            return "Yes, that's right."
        if message is not None and message == self.patient.confirm_reply:
            confirm_sent[0] = True
        return message


def _offered_slots(reply: str) -> bool:
    """The reply offered times (spoken slot lists name clock times or 'a.m.'/'p.m.')."""
    return bool(re.search(r"\b(a\.?m\.?|p\.?m\.?|o'clock|\d{1,2}:\d{2})\b", reply, re.I))


async def converse(call: VoiceCall) -> bool:
    """Drive the scripted conversation; returns whether the confirmation reply was sent."""
    item = call.item
    greeting = await call.wait_greeting()
    _ = greeting
    if call.options.silent:
        await _wait_for_end(call, timeout=90.0)
        return False
    pending = list(item.opening)
    given: dict[str, int] = {}
    confirm_sent = [False]
    line: str | None = pending.pop(0)
    while line is not None and len(call.turns) < item.case.max_turns:
        widget = call.live_widget
        if widget.ended_reason is not None:
            break
        await asyncio.sleep(REPLY_GAP_SECONDS if call.deps.realtime else 0.0)
        if line == item.case.patient.confirm_reply:
            confirm_sent[0] = True
        await call.say(line)
        since = call.turns[-1].speech_end
        if call.options.cough_after_opening and call.mark_used("cough"):
            await asyncio.sleep(0.4)
            await call.say("<cough>", new_turn=False)
        if not pending:
            call.openings_done()
        await call.wait_settled(since=since)
        if pending:
            line = pending.pop(0)
            continue
        line = call.next_line(given, confirm_sent)
    return confirm_sent[0]


async def _wait_for_end(call: VoiceCall, *, timeout: float) -> None:
    widget = call.live_widget
    deadline = time.monotonic() + timeout
    while widget.ended_reason is None and time.monotonic() < deadline:
        await asyncio.sleep(0.1)


def session_tool_events(events: list[Any]) -> list[dict[str, Any]]:
    """Tool calls and results from the ADK session, with their wall-clock timestamps."""
    out: list[dict[str, Any]] = []
    for event in events:
        for fc in event.get_function_calls():
            out.append(
                {
                    "kind": "call",
                    "name": fc.name or "",
                    "args": dict(fc.args or {}),
                    "at": float(event.timestamp),
                }
            )
        for fr in event.get_function_responses():
            response = fr.response if isinstance(fr.response, dict) else {"value": fr.response}
            out.append(
                {
                    "kind": "result",
                    "name": fr.name or "",
                    "result": response,
                    "at": float(event.timestamp),
                }
            )
    return out


def attach_tools(records: list[TurnRecord], call: VoiceCall, tools: list[dict[str, Any]]) -> None:
    """Give each tool call and result to the caller turn that was current when it happened."""
    starts: list[float] = []
    offset = time.time() - time.monotonic()
    for turn in call.turns:
        starts.append(turn.speech_start + offset)
    for entry in tools:
        index = max((i for i, at in enumerate(starts) if at <= entry["at"]), default=0)
        if not records:
            continue
        if entry["kind"] == "call":
            records[index].tool_calls.append((entry["name"], entry["args"]))
        else:
            records[index].tool_results.append((entry["name"], entry["result"]))


RunCall = Callable[[VoiceCall], Awaitable[bool]]
