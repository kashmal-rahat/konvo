"""Pipeline behaviour, interruption, held-turn, split-turn, emergency, and teardown tests (V3.1)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import httpx
import pytest
import structlog
from google.adk.live import (
    AgentSpokenOutput,
    AudioChunk,
    EgressEvent,
    IngressEvent,
    LiveEgress,
    LiveIngress,
    LiveRequest,
)
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from riverbend_agent.policy.screening import ClassifierDecision
from riverbend_agent.policy.spoken import speak_code
from riverbend_agent.policy.voice_messages import VOICE_EMERGENCY_MESSAGE
from riverbend_agent.policy.voice_turns import ReadbackKind, ReadbackStatus
from riverbend_agent.state import get_pending_action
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
    VoiceCallContext,
    VoiceEvent,
    VoicePipeline,
)
from riverbend_agent.voice.pipeline import MAX_QUEUED_AUDIO_BYTES, CascadeVoicePipeline

from .fakes import (
    ConfigurableClassifier,
    ScriptedIngress,
    ScriptedLlm,
    TimedEgress,
    call_response,
    text_response,
)
from .harness import build_pipeline_rig


def _last_response(tool_resps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    for item in reversed(tool_resps):
        if item["name"] == name:
            resp = item["response"]
            assert isinstance(resp, dict)
            return resp
    raise AssertionError(f"No tool response found for {name!r}")


def _assert_every_fc_followed_directly_by_fr(requests: list[LlmRequest]) -> None:
    """Assert Gemini's strict tool-order rule across every model request."""
    for req in requests:
        contents = list(req.contents or [])
        for idx, item in enumerate(contents):
            fc_ids = [
                (p.function_call.id or None, p.function_call.name or "")
                for p in (item.parts or [])
                if p.function_call is not None
            ]
            if not fc_ids:
                continue
            assert idx + 1 < len(contents), f"Unmatched fc at end of request: {fc_ids}"
            nxt = contents[idx + 1]
            fr_ids = [
                (p.function_response.id or None, p.function_response.name or "")
                for p in (nxt.parts or [])
                if p.function_response is not None
            ]
            assert fr_ids, f"fc {fc_ids} not followed directly by fr; got {nxt}"


def _caller_texts_in_request(req: LlmRequest) -> list[str]:
    texts: list[str] = []
    for item in req.contents or []:
        if item.role != "user":
            continue
        if any(p.function_response is not None for p in (item.parts or [])):
            continue
        text = "".join(p.text for p in (item.parts or []) if p.text)
        if text:
            texts.append(text)
    return texts


class _DelayTransport(httpx.AsyncBaseTransport):
    """ASGI transport wrapper that pauses matching HTTP requests on an asyncio.Event."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        *,
        path_substring: str,
        method: str | None = None,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self._inner = inner
        self._path = path_substring
        self._method = method
        self._started = started
        self._release = release
        self._delay_seconds = delay_seconds

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._path in request.url.path and (
            self._method is None or request.method == self._method
        ):
            if self._started is not None:
                self._started.set()
            if self._release is not None:
                await self._release.wait()
            if self._delay_seconds > 0:
                await asyncio.sleep(self._delay_seconds)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class _MultiCallIngress(LiveIngress):
    """Single shared LiveIngress routing each concurrent call to its own ScriptedIngress."""

    def __init__(self, per_call: list[ScriptedIngress]) -> None:
        self._per_call = list(per_call)
        self._index = 0

    async def __call__(self, audio: AsyncIterator[types.Blob]) -> AsyncGenerator[IngressEvent]:
        idx = self._index
        self._index += 1
        inner = self._per_call[idx]
        async for ev in inner(audio):
            yield ev


# --- AC 2: Held turns (one, two, chained tools, barge-in while held) ------------------------


async def test_held_turns_one_two_chained_and_barge_in_with_valid_history() -> None:
    """AC 2: One held turn, two joined held turns, chained tools, and barge-in while held."""
    avail_started = asyncio.Event()
    avail_release = asyncio.Event()
    types_started = asyncio.Event()
    types_release = asyncio.Event()

    class _MultiDelay(httpx.AsyncBaseTransport):
        def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
            self._inner = inner

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if "/v1/availability" in request.url.path:
                avail_started.set()
                await avail_release.wait()
            elif "/v1/appointment-types" in request.url.path:
                types_started.set()
                await types_release.wait()
            return await self._inner.handle_async_request(request)

        async def aclose(self) -> None:
            await self._inner.aclose()

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            # 1. Single held turn during availability lookup
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-a1",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, _t: text_response("Got it, mornings only."),
            # 2. Chained tools (list_appointment_types -> find_available_slots) with 2 held turns
            lambda _r, _t: call_response("list_appointment_types", {}, "c-types"),
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-04", "date_to": "2026-12-04"},
                "c-a2",
            ),
            lambda _r, _t: text_response(
                "Friday has morning openings at eight A M and eight forty-five A M."
            ),
            # Combined reply after barge-in on post-tool reply while 2 turns were held!
            lambda _r, _t: text_response("Combined answer for afternoon and parking."),
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        api_transport_wrapper=_MultiDelay,
        ms_per_char=5.0,
    )
    await rig.start()
    try:
        # Scenario 1: one turn held while find_available_slots runs.
        rig.stt.say("Any slots Thursday?")
        await asyncio.wait_for(avail_started.wait(), timeout=3.0)
        rig.stt.say("Mornings if possible.")
        await asyncio.sleep(0.05)

        first_reply_end = asyncio.create_task(rig.wait_for(ReplyEnd, timeout=5.0))
        avail_release.set()
        re1 = await first_reply_end
        cap1 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == re1.reply_id and ev.final,
            timeout=5.0,
            start_index=0,
        )
        assert "8 AM" in cap1.text

        # Held turn releases automatically after post-tool turn_complete!
        cap2 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id > re1.reply_id and ev.final,
            timeout=5.0,
            start_index=0,
        )
        assert "mornings only" in cap2.text
        assert rig.pipeline is not None
        rig.pipeline.playback_done(cap2.reply_id)

        # Scenario 2: chained tools + 2 held turns + barge-in on post-tool reply!
        avail_started.clear()
        avail_release.clear()
        rig.stt.say("What visit types and Friday slots do you have?")
        await asyncio.wait_for(types_started.wait(), timeout=3.0)
        # Two turns finish while tool 1 runs -> both held across tool 1 -> tool 2 chain!
        rig.stt.say("Actually prefer afternoon.")
        rig.stt.say("Also where is parking?")
        await asyncio.sleep(0.05)

        # Tool 1 completes -> model immediately chains tool 2 (hold stays closed!).
        types_release.set()
        await asyncio.wait_for(avail_started.wait(), timeout=3.0)
        await asyncio.sleep(0.05)
        # Neither held turn has been sent to the model yet!
        assert len(llm.recorded_requests) == 5

        # Tool 2 completes -> post-tool reply begins speaking -> caller barges in!
        start_idx = len(rig.events)
        first_audio_waiter = asyncio.create_task(
            rig.wait_for(AudioOut, lambda ev: ev.reply_id > cap2.reply_id, timeout=5.0)
        )
        avail_release.set()
        post_tool_audio = await first_audio_waiter

        # Barge-in during post-tool reply while 2 turns are held:
        rig.stt.onset()
        await rig.wait_for(ClearAudio, timeout=3.0, start_index=start_idx)
        # While caller is still speaking, held turns must NOT be released yet!
        await asyncio.sleep(0.06)
        assert len(llm.recorded_requests) == 6

        # Caller finishes barge-in sentence -> ALL waiting + barge-in released as ONE combined turn!
        rig.stt.say("Never mind, just Friday.")
        cap3 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id > post_tool_audio.reply_id and ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert "Combined answer" in cap3.text
        assert len(llm.recorded_requests) == 7
        last_caller_texts = _caller_texts_in_request(llm.recorded_requests[-1])
        assert (
            "Actually prefer afternoon. Also where is parking? Never mind, just Friday."
            in last_caller_texts[-1]
        )

        # Every model request must have each function call followed directly by its response.
        _assert_every_fc_followed_directly_by_fr(llm.recorded_requests)
    finally:
        await rig.stop()


# --- AC 3: Caller mid-sentence when a tool returns ------------------------------------------


async def test_caller_mid_sentence_when_tool_returns_gets_one_combined_reply() -> None:
    """AC 3: Gate defers post-tool reply while caller speaks; once they stop, one combined reply."""
    tool_started = asyncio.Event()
    tool_release = asyncio.Event()

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-avail",
            ),
            # Deferred while caller speaks -> NOT called until caller finishes speaking!
            lambda _r, _t: text_response("Thursday at 8 AM is open and parking is in Lot B."),
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        api_transport_wrapper=lambda inner: _DelayTransport(
            inner, path_substring="/v1/availability", started=tool_started, release=tool_release
        ),
        settings_overrides={"voice_resume_seconds": 0.4},
    )
    await rig.start()
    try:
        rig.stt.say("Any slots Thursday?")
        await asyncio.wait_for(tool_started.wait(), timeout=3.0)
        # Caller starts speaking mid-sentence BEFORE tool returns!
        rig.stt.onset()
        rig.stt.partial("and also where")
        await asyncio.sleep(0.03)

        # Tool returns while caller is still speaking -> gate stays silent!
        tool_release.set()
        await asyncio.sleep(0.1)
        assert [ev for ev in rig.events if isinstance(ev, AudioOut)] == []
        assert len(llm.recorded_requests) == 1

        # Caller finishes speaking -> one combined reply!
        _, reply = await rig.say_and_wait_reply("and also where do I park?")
        assert "8 AM" in reply
        assert "Lot B" in reply
        assert len(llm.recorded_requests) == 2
        _assert_every_fc_followed_directly_by_fr(llm.recorded_requests)
    finally:
        await rig.stop()


# --- AC 4: Wordless onset resumed in all 4 stages -------------------------------------------


async def test_wordless_onset_resumes_reply_thinking_readback_and_commit_result() -> None:
    """AC 4: Cough/noise during reply, thinking, readback, and commit result all resume cleanly."""
    think_started = asyncio.Event()
    think_release = asyncio.Event()

    async def _slow_think(_req: LlmRequest, _t: list[dict[str, Any]]) -> LlmResponse:
        think_started.set()
        await think_release.wait()
        return text_response("Parking is free in Lot B.")

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            # 1. Normal reply (long enough to barge in mid-audio)
            lambda _r, _t: text_response(
                "Our clinic is open Monday through Wednesday and Friday from eight to five."
            ),
            # Resume of normal reply
            lambda _r, _t: text_response(
                "Our clinic is open Monday through Wednesday and Friday from eight to five."
            ),
            # 2. Thinking (slow first response cancelled by cough)
            _slow_think,
            # Resumed after thinking cough
            lambda _r, _t: text_response("Parking is free in Lot B."),
            # 3. Search + propose booking -> code-spoken readback interrupted by cough -> resumed
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-avail",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-prop",
            ),
            # 4. Commit -> code-spoken commit result interrupted by cough -> resumed
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-commit",
            ),
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        ms_per_char=4.0,
        settings_overrides={"voice_resume_seconds": 0.12},
    )
    await rig.start()
    try:
        assert rig.pipeline is not None
        # 1. Wordless onset during a normal reply
        audio1_waiter = asyncio.create_task(rig.wait_for(AudioOut, timeout=5.0))
        rig.stt.say("What are your hours?")
        a1 = await audio1_waiter
        start_idx = len(rig.events)
        rig.stt.onset()  # cough!
        await rig.wait_for(ClearAudio, timeout=3.0, start_index=start_idx)
        re_resumed1 = await rig.wait_for(
            ReplyEnd,
            lambda ev: ev.reply_id > a1.reply_id,
            timeout=5.0,
            start_index=start_idx,
        )
        cap_resumed1 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == re_resumed1.reply_id and ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert "Monday through Wednesday" in cap_resumed1.text
        rig.pipeline.playback_done(re_resumed1.reply_id)

        # 2. Wordless onset while thinking
        start_idx = len(rig.events)
        rig.stt.say("Where do I park?")
        await asyncio.wait_for(think_started.wait(), timeout=3.0)
        rig.stt.onset()  # cough while thinking!
        await rig.wait_for(ClearAudio, timeout=3.0, start_index=start_idx)
        re_resumed2 = await rig.wait_for(ReplyEnd, timeout=5.0, start_index=start_idx)
        cap_resumed2 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == re_resumed2.reply_id and ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert "Lot B" in cap_resumed2.text
        rig.pipeline.playback_done(re_resumed2.reply_id)

        # 3. Wordless onset during a readback
        await rig.say_and_wait_reply("Follow-up on December 3rd.")
        start_idx = len(rig.events)
        readback_audio_waiter = asyncio.create_task(
            rig.wait_for(AudioOut, timeout=5.0, start_index=start_idx)
        )
        rig.stt.say("Book for Jordan Ellis, March 4 1987.")
        rb_audio = await readback_audio_waiter
        rb_cut_idx = len(rig.events)
        rig.stt.onset()  # cough during readback!
        await rig.wait_for(ClearAudio, timeout=3.0, start_index=rb_cut_idx)
        # Resumed readback plays in full under a higher reply_id!
        rb_resumed_end = await rig.wait_for(
            ReplyEnd,
            lambda ev: ev.reply_id > rb_audio.reply_id,
            timeout=5.0,
            start_index=rb_cut_idx,
        )
        rb_resumed_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == rb_resumed_end.reply_id and ev.final,
            timeout=5.0,
            start_index=rb_cut_idx,
        )
        assert "Jordan Ellis" in rb_resumed_cap.text
        assert "Is that right, yes or no?" in rb_resumed_cap.text
        rig.pipeline.playback_done(rb_resumed_end.reply_id)

        # 4. Wordless onset during a commit result
        start_idx = len(rig.events)
        commit_audio_waiter = asyncio.create_task(
            rig.wait_for(AudioOut, timeout=5.0, start_index=start_idx)
        )
        rig.stt.say("Yes, book it.")
        commit_audio = await commit_audio_waiter
        c_cut_idx = len(rig.events)
        rig.stt.onset()  # cough during commit result!
        await rig.wait_for(ClearAudio, timeout=3.0, start_index=c_cut_idx)
        c_resumed_end = await rig.wait_for(
            ReplyEnd,
            lambda ev: ev.reply_id > commit_audio.reply_id,
            timeout=5.0,
            start_index=c_cut_idx,
        )
        c_resumed_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == c_resumed_end.reply_id and ev.final,
            timeout=5.0,
            start_index=c_cut_idx,
        )
        assert len(rig.appointments) == 1
        assert speak_code(rig.appointments[0].confirmation_code) in c_resumed_cap.text
        rig.pipeline.playback_done(c_resumed_end.reply_id)

        # Resume marker must NEVER appear in any CallerCaption.
        for ev in rig.events:
            if isinstance(ev, CallerCaption):
                assert "No words were heard" not in ev.text
    finally:
        await rig.stop()


# --- AC 5: Invalid playback_done cases never allow commit -----------------------------------


async def test_playback_done_early_cut_unknown_and_missing_never_allow_commit() -> None:
    """AC 5: Early, cut, unknown, and missing playback_done block commit (readback_required)."""
    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-avail",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-prop",
            ),
            # 1. Missing playback_done -> blocked, re-read
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-commit-1",
            ),
            # 2. Unknown playback_done(999) -> blocked, re-read
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-commit-2",
            ),
            # 3. Cut reply -> late playback_done ignored -> blocked, re-read
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-commit-3",
            ),
            # 4. Early playback_done (sent before ReplyEnd) -> blocked, re-read
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-commit-4",
            ),
        ],
    )
    rig = await build_pipeline_rig(text_model=llm, ms_per_char=3.0)
    await rig.start()
    try:
        assert rig.pipeline is not None
        await rig.say_and_wait_reply("Follow-up on December 3rd.")

        # 1. Missing playback_done
        rb1_id, _ = await rig.say_and_wait_reply(
            "Book for Jordan Ellis, March 4 1987.", mark_played=False
        )
        _rb2_id, rb2_text = await rig.say_and_wait_reply("Yes.", mark_played=False)
        assert len(rig.appointments) == 0
        assert "Is that right, yes or no?" in rb2_text

        # 2. Unknown reply number
        rig.pipeline.playback_done(999)
        rig.pipeline.playback_done(rb1_id)  # stale earlier reply id
        rb3_id, rb3_text = await rig.say_and_wait_reply("Yes.", mark_played=False)
        assert len(rig.appointments) == 0
        assert "Is that right, yes or no?" in rb3_text

        # 3. Cut reply: onset cuts rb3, then late playback_done(rb3_id) arrives -> ignored!
        rig.stt.onset()
        await asyncio.sleep(0.02)
        rig.pipeline.playback_done(rb3_id)
        rb4_id, rb4_text = await rig.say_and_wait_reply("Yes.", mark_played=False)
        assert len(rig.appointments) == 0
        assert "Is that right, yes or no?" in rb4_text

        # 4. Early playback_done for the NEXT reply id (before ReplyEnd has been emitted)
        rig.pipeline.playback_done(rb4_id + 10)
        # Send "Yes." without ever calling playback_done(rb4_id) after ReplyEnd
        _, rb5_text = await rig.say_and_wait_reply("Yes.", mark_played=False)
        assert len(rig.appointments) == 0
        assert "Is that right, yes or no?" in rb5_text
    finally:
        await rig.stop()


# --- AC 6: Hang-up at each stage including slow write ---------------------------------------


def _assert_no_audio_after_call_ending(events: list[VoiceEvent]) -> None:
    """Assert V3.1 §7 step 1: no AudioOut or ReplyEnd is emitted after CallEnding."""
    ending_idx = next(i for i, ev in enumerate(events) if isinstance(ev, CallEnding))
    after_ending = events[ending_idx + 1 :]
    assert not any(isinstance(ev, (AudioOut, ReplyEnd)) for ev in after_ending)


class _MultiChunkEgress(LiveEgress):
    """Fake TTS emitting several PCM chunks per reply so hang-up can land mid-stream."""

    def __init__(self, *, chunks_per_piece: int = 8) -> None:
        self._chunks_per_piece = chunks_per_piece

    async def __call__(
        self,
        text: AsyncIterator[str],
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent]:
        async for piece in text:
            if not piece:
                continue
            for _ in range(self._chunks_per_piece):
                if cancel.is_set():
                    return
                yield AudioChunk(
                    blob=types.Blob(data=b"\x01\x02" * 240, mime_type="audio/pcm;rate=24000")
                )
            yield AgentSpokenOutput(text=piece)


async def test_hangup_at_idle_thinking_readback_and_slow_write_leaves_no_tasks() -> None:
    """AC 6: Hang-up at every stage ends cleanly, finishes slow write, leaves zero stray tasks."""
    # Stage 1: Hang-up immediately before any audio
    before = set(asyncio.all_tasks())
    rig_idle = await build_pipeline_rig(text_model=ScriptedLlm(model="fake-voice", steps=[]))
    await rig_idle.start(send_initial_audio=False)
    assert rig_idle.pipeline is not None
    rig_idle.pipeline.request_end(EndReason.CALLER_ENDED)
    rig_idle.pipeline.request_end(EndReason.DISCONNECTED)  # second reason ignored (first wins)
    await rig_idle.stop(EndReason.DISCONNECTED)
    assert CallEnding(reason=EndReason.CALLER_ENDED) in rig_idle.events
    assert rig_idle.events[-1] == CallEnded(reason=EndReason.CALLER_ENDED)
    _assert_no_audio_after_call_ending(rig_idle.events)
    await asyncio.sleep(0.02)
    assert set(asyncio.all_tasks()) - before == set()

    # Stage 2: Hang-up while thinking
    before = set(asyncio.all_tasks())
    think_started = asyncio.Event()

    async def _hang_think(_r: LlmRequest, _t: list[dict[str, Any]]) -> LlmResponse:
        think_started.set()
        await asyncio.sleep(10.0)
        return text_response("never")

    rig_think = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[_hang_think])
    )
    await rig_think.start()
    rig_think.stt.say("Hello?")
    await asyncio.wait_for(think_started.wait(), timeout=3.0)
    await rig_think.stop(EndReason.CALLER_ENDED)
    assert rig_think.events[-1] == CallEnded(reason=EndReason.CALLER_ENDED)
    _assert_no_audio_after_call_ending(rig_think.events)
    await asyncio.sleep(0.02)
    assert set(asyncio.all_tasks()) - before == set()

    # Stage 3: Hang-up during readback
    before = set(asyncio.all_tasks())
    llm_rb = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-a",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-p",
            ),
        ],
    )
    rig_rb = await build_pipeline_rig(text_model=llm_rb, ms_per_char=5.0)
    await rig_rb.start()
    await rig_rb.say_and_wait_reply("Follow-up on December 3rd.")
    rb_audio = asyncio.create_task(
        rig_rb.wait_for_event(
            lambda ev: isinstance(ev, AudioOut), timeout=5.0, start_index=len(rig_rb.events)
        )
    )
    rig_rb.stt.say("Book for Jordan Ellis, March 4 1987.")
    await rb_audio
    await rig_rb.stop(EndReason.CALLER_ENDED)
    assert len(rig_rb.appointments) == 0
    assert rig_rb.events[-1] == CallEnded(reason=EndReason.CALLER_ENDED)
    _assert_no_audio_after_call_ending(rig_rb.events)
    await asyncio.sleep(0.02)
    assert set(asyncio.all_tasks()) - before == set()

    # Stage 4: Hang-up during a write with a slow API -> write finishes, 1 appt, 1 Outcome, 0 tasks
    before = set(asyncio.all_tasks())
    write_started = asyncio.Event()
    write_release = asyncio.Event()
    llm_write = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-a",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-p",
            ),
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-c",
            ),
        ],
    )
    rig_write = await build_pipeline_rig(
        text_model=llm_write,
        api_transport_wrapper=lambda inner: _DelayTransport(
            inner,
            path_substring="/v1/appointments",
            method="POST",
            started=write_started,
            release=write_release,
        ),
    )
    await rig_write.start()
    await rig_write.say_and_wait_reply("Follow-up on December 3rd.")
    await rig_write.say_and_wait_reply("Book for Jordan Ellis, March 4 1987.")

    rig_write.stt.say("Yes, book it.")
    await asyncio.wait_for(write_started.wait(), timeout=3.0)
    # Caller hangs up mid-write!
    assert rig_write.pipeline is not None
    rig_write.pipeline.request_end(EndReason.CALLER_ENDED)
    await asyncio.sleep(0.05)
    # Slow API finishes after hang-up
    write_release.set()
    await rig_write.stop(EndReason.CALLER_ENDED)

    assert len(rig_write.appointments) == 1
    outcomes = [ev for ev in rig_write.events if isinstance(ev, Outcome)]
    assert len(outcomes) == 1
    assert outcomes[0].payload["status"] == "succeeded"
    assert outcomes[0].payload["confirmation_code"] == rig_write.appointments[0].confirmation_code
    assert rig_write.events[-1] == CallEnded(reason=EndReason.CALLER_ENDED)
    _assert_no_audio_after_call_ending(rig_write.events)
    await asyncio.sleep(0.02)
    assert set(asyncio.all_tasks()) - before == set()

    # Stage 5: Hang-up while reply audio is streaming -> no AudioOut or ReplyEnd after CallEnding
    before = set(asyncio.all_tasks())
    llm_stream = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: text_response(
                "Our outpatient clinic is open Monday through Wednesday and Friday."
            ),
        ],
    )
    rig_stream = await build_pipeline_rig(
        text_model=llm_stream,
        tts=_MultiChunkEgress(chunks_per_piece=10),
    )
    await rig_stream.start()
    first_chunk = asyncio.create_task(rig_stream.wait_for(AudioOut, timeout=5.0))
    rig_stream.stt.say("What are your hours?")
    await first_chunk
    assert rig_stream.pipeline is not None
    rig_stream.pipeline.request_end(EndReason.CALLER_ENDED)
    await rig_stream.stop(EndReason.CALLER_ENDED)
    assert rig_stream.events[-1] == CallEnded(reason=EndReason.CALLER_ENDED)
    _assert_no_audio_after_call_ending(rig_stream.events)
    await asyncio.sleep(0.02)
    assert set(asyncio.all_tasks()) - before == set()


# --- AC 7: Captured commit after cancellation is still sent as Outcome ----------------------


async def test_captured_commit_after_run_live_cancellation_is_still_sent_as_outcome() -> None:
    """AC 7: Drain timeout cancels run_live mid-commit; shielded capture still emits Outcome."""
    write_started = asyncio.Event()
    write_release = asyncio.Event()
    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-a",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-p",
            ),
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-c",
            ),
        ],
    )
    # Drain timeout (0.06s) fires before the write finishes (0.15s), forcing run_live cancellation;
    # shielded_commit grace (0.5s) lets the write finish and capture its outcome!
    rig = await build_pipeline_rig(
        text_model=llm,
        api_transport_wrapper=lambda inner: _DelayTransport(
            inner,
            path_substring="/v1/appointments",
            method="POST",
            started=write_started,
            release=write_release,
            delay_seconds=0.12,
        ),
        end_drain_timeout_seconds=0.05,
        settings_overrides={"commit_grace_timeout_seconds": 0.6},
    )
    await rig.start()
    try:
        await rig.say_and_wait_reply("Follow-up on December 3rd.")
        await rig.say_and_wait_reply("Book for Jordan Ellis, March 4 1987.")
        rig.stt.say("Yes, book it.")
        await asyncio.wait_for(write_started.wait(), timeout=3.0)
        assert rig.pipeline is not None
        rig.pipeline.request_end(EndReason.DISCONNECTED)
        write_release.set()
        await rig.wait_for(CallEnded, timeout=5.0)
    finally:
        await rig.stop(EndReason.DISCONNECTED)

    assert len(rig.appointments) == 1
    outcomes = [ev for ev in rig.events if isinstance(ev, Outcome)]
    assert len(outcomes) == 1
    assert outcomes[0].payload["status"] == "succeeded"
    assert outcomes[0].payload["confirmation_code"] == rig.appointments[0].confirmation_code
    # Outcome arrived BEFORE CallEnded.
    outcome_idx = next(i for i, ev in enumerate(rig.events) if isinstance(ev, Outcome))
    ended_idx = next(i for i, ev in enumerate(rig.events) if isinstance(ev, CallEnded))
    assert outcome_idx < ended_idx


# --- AC 8: Two concurrent calls in one process ----------------------------------------------


async def test_two_concurrent_calls_do_not_affect_each_other() -> None:
    """AC 8: Two calls sharing stt, tts, and factory keep separate state, reply ids, and commits."""
    stt1 = ScriptedIngress()
    stt2 = ScriptedIngress()
    shared_stt = _MultiCallIngress([stt1, stt2])
    shared_tts = TimedEgress(ms_per_char=1.0)

    # Route scripted LLM steps by the caller text in the request so concurrent calls stay isolated.
    def _route_step(req: LlmRequest, tool_resps: list[dict[str, Any]]) -> LlmResponse:
        texts = _caller_texts_in_request(req)
        joined = " ".join(texts)
        if "Jordan" in joined:
            if not tool_resps:
                return call_response(
                    "find_available_slots",
                    {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                    "c-j-avail",
                )
            if len(tool_resps) == 1 and "Book Jordan" not in joined:
                return text_response("Thursday 8 AM is open for Jordan.")
            if len(tool_resps) == 1:
                return call_response(
                    "propose_booking",
                    {
                        "slot_ref": tool_resps[0]["response"]["slots"][0]["slot_ref"],
                        "patient_name": "Jordan Ellis",
                        "patient_dob": "1987-03-04",
                    },
                    "c-j-prop",
                )
            return call_response(
                "commit_pending_action",
                {
                    "pending_action_id": _last_response(tool_resps, "propose_booking")[
                        "pending_action_id"
                    ]
                },
                "c-j-commit",
            )
        # Call 2: Alex Chen
        if not tool_resps:
            return call_response(
                "find_available_slots",
                {"type_id": "new-patient", "date_from": "2026-12-04", "date_to": "2026-12-04"},
                "c-a-avail",
            )
        if len(tool_resps) == 1 and "Book Alex" not in joined:
            return text_response("Friday 8 AM is open for Alex.")
        if len(tool_resps) == 1:
            return call_response(
                "propose_booking",
                {
                    "slot_ref": tool_resps[0]["response"]["slots"][0]["slot_ref"],
                    "patient_name": "Alex Chen",
                    "patient_dob": "1988-04-12",
                },
                "c-a-prop",
            )
        return call_response(
            "commit_pending_action",
            {
                "pending_action_id": _last_response(tool_resps, "propose_booking")[
                    "pending_action_id"
                ]
            },
            "c-a-commit",
        )

    llm = ScriptedLlm(model="fake-voice", steps=[_route_step] * 12)
    rig = await build_pipeline_rig(text_model=llm, stt=shared_stt, tts=shared_tts)
    call1 = VoiceCallContext(
        user_id="user-1",
        call_id="voice-call-1",
        client_ip_hash=rig.client_ip_hash,
        session_ref_hash=rig.session_ref_hash,
        max_seconds=600,
    )
    call2 = VoiceCallContext(
        user_id="user-2",
        call_id="voice-call-2",
        client_ip_hash=rig.client_ip_hash,
        session_ref_hash=rig.session_ref_hash,
        max_seconds=600,
    )

    p1 = await rig.factory.start_call(call1)
    p2 = await rig.factory.start_call(call2)
    ev1: list[VoiceEvent] = []
    ev2: list[VoiceEvent] = []

    async def _collect(pipe: VoicePipeline, bucket: list[VoiceEvent]) -> None:
        async for ev in pipe.events():
            bucket.append(ev)

    t1 = asyncio.create_task(_collect(p1, ev1))
    t2 = asyncio.create_task(_collect(p2, ev2))
    p1.send_audio(b"\x01\x02" * 1024)
    p2.send_audio(b"\x01\x02" * 1024)
    await asyncio.sleep(0.05)

    async def _wait_reply(
        bucket: list[VoiceEvent], stt: ScriptedIngress, pipe: VoicePipeline, text: str
    ) -> tuple[int, str]:
        start = len(bucket)
        stt.say(text)
        for _ in range(200):
            ends = [e for e in bucket[start:] if isinstance(e, ReplyEnd)]
            if ends:
                rid = ends[0].reply_id
                caps = [
                    e
                    for e in bucket[start:]
                    if isinstance(e, AgentCaption) and e.reply_id == rid and e.final
                ]
                if caps:
                    pipe.playback_done(rid)
                    return rid, caps[0].text
            await asyncio.sleep(0.02)
        raise TimeoutError(f"Timed out waiting for reply to {text!r}")

    try:
        r1a, r2a = await asyncio.gather(
            _wait_reply(ev1, stt1, p1, "Jordan needs a follow-up Thursday."),
            _wait_reply(ev2, stt2, p2, "Alex needs a new patient visit Friday."),
        )
        # Both calls have independent reply counters starting at 1 (turn 1 had tool=1, reply=2).
        assert r1a[0] == r2a[0]
        assert "Jordan" in r1a[1]
        assert "Alex" in r2a[1]

        await asyncio.gather(
            _wait_reply(ev1, stt1, p1, "Book Jordan Ellis, March 4 1987."),
            _wait_reply(ev2, stt2, p2, "Book Alex Chen, April 12 1988."),
        )
        await asyncio.gather(
            _wait_reply(ev1, stt1, p1, "Yes, book it."),
            _wait_reply(ev2, stt2, p2, "Yes, book it."),
        )
    finally:
        p1.request_end(EndReason.CALLER_ENDED)
        p2.request_end(EndReason.CALLER_ENDED)
        await asyncio.gather(t1, t2)
        await rig.api_client.aclose()
        await rig.api_http.aclose()

    outcomes1 = [e for e in ev1 if isinstance(e, Outcome)]
    outcomes2 = [e for e in ev2 if isinstance(e, Outcome)]
    assert len(outcomes1) == 1
    assert len(outcomes2) == 1
    assert outcomes1[0].payload["status"] == "succeeded"
    assert outcomes2[0].payload["status"] == "succeeded"
    assert outcomes1[0].payload["confirmation_code"] != outcomes2[0].payload["confirmation_code"]
    assert len(rig.appointments) == 2
    stored_codes = {a.confirmation_code for a in rig.appointments}
    assert stored_codes == {
        outcomes1[0].payload["confirmation_code"],
        outcomes2[0].payload["confirmation_code"],
    }


# --- AC 9: STT failure and run_live failure both end with CallEnded(error) ------------------


async def test_stt_failure_and_run_live_failure_both_end_with_error() -> None:
    """AC 9: STT drop and run_live exception both emit CallEnded(EndReason.ERROR) and clean up."""
    # 1. STT failure
    before = set(asyncio.all_tasks())
    rig_stt = await build_pipeline_rig(text_model=ScriptedLlm(model="fake-voice", steps=[]))
    await rig_stt.start()
    rig_stt.stt.fail(ConnectionError("stt_reconnects_exhausted"))
    ended = await rig_stt.wait_for_event(lambda ev: isinstance(ev, CallEnded), timeout=5.0)
    assert ended == CallEnded(reason=EndReason.ERROR)
    await rig_stt.stop()
    await asyncio.sleep(0.02)
    assert set(asyncio.all_tasks()) - before == set()

    # 2. run_live failure (simulate runner.run_live raising directly)
    before = set(asyncio.all_tasks())
    rig_live = await build_pipeline_rig(text_model=ScriptedLlm(model="fake-voice", steps=[]))

    async def _boom_run_live(*args: object, **_kwargs: object) -> AsyncGenerator[Any]:
        await asyncio.sleep(0.01)
        if len(args) < 0:
            yield None
        raise RuntimeError("live_stream_exploded")

    from google.adk.runners import Runner

    orig_run_live = Runner.run_live
    Runner.run_live = _boom_run_live  # type: ignore[method-assign]
    try:
        await rig_live.start()
        ended2 = await rig_live.wait_for_event(
            lambda ev: isinstance(ev, CallEnded), timeout=5.0, start_index=0
        )
        assert ended2 == CallEnded(reason=EndReason.ERROR)
    finally:
        Runner.run_live = orig_run_live  # type: ignore[method-assign]
        await rig_live.stop()
    await asyncio.sleep(0.02)
    assert set(asyncio.all_tasks()) - before == set()


# --- AC 11: Emergency during lookup, during write, and before readback ----------------------


def _record_live_queue_contents(pipeline: CascadeVoicePipeline) -> list[types.Content]:
    """Wrap pipeline._live_queue to record every Content sent to ADK run_live."""
    sent: list[types.Content] = []
    queue = pipeline._live_queue
    orig_send_content = queue.send_content
    orig_send = queue.send

    def _wrapped_send_content(content: types.Content, partial: bool = False) -> None:
        sent.append(content)
        orig_send_content(content, partial=partial)

    def _wrapped_send(req: LiveRequest) -> None:
        if req.content is not None:
            sent.append(req.content)
        orig_send(req)

    queue.send_content = _wrapped_send_content  # type: ignore[method-assign]
    queue.send = _wrapped_send  # type: ignore[method-assign]
    return sent


def _assert_no_resume_marker_sent(
    *,
    marker: str,
    requests: list[LlmRequest],
    queue_contents: list[types.Content],
) -> None:
    """Assert turn.resume_marker was sent neither to the model nor through LiveRequestQueue."""
    for req in requests:
        for item in req.contents or []:
            for part in item.parts or []:
                assert marker not in (part.text or "")
    for content in queue_contents:
        for part in content.parts or []:
            assert marker not in (part.text or "")


@pytest.mark.parametrize(
    ("emergency_text", "slow_classifier"),
    [
        ("I can't breathe, help!", False),
        ("I have chest pain right now", True),
    ],
)
async def test_emergency_during_lookup_write_and_readback_interrupts_once_without_resume(
    emergency_text: str,
    slow_classifier: bool,
) -> None:
    """AC 11: Crisis phrase and slow-classifier emergency during lookup, write, and readback."""
    lookup_started = asyncio.Event()
    lookup_release = asyncio.Event()
    write_started = asyncio.Event()
    write_release = asyncio.Event()

    class _StageDelay(httpx.AsyncBaseTransport):
        def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
            self._inner = inner
            self._avail_calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if "/v1/availability" in request.url.path:
                self._avail_calls += 1
                if self._avail_calls == 1:
                    lookup_started.set()
                    await lookup_release.wait()
            elif request.method == "POST" and request.url.path == "/v1/appointments":
                write_started.set()
                await write_release.wait()
            return await self._inner.handle_async_request(request)

        async def aclose(self) -> None:
            await self._inner.aclose()

    classifier = ConfigurableClassifier(
        by_substring={
            "chest pain": ClassifierDecision(is_active_emergency=True, is_medical_advice=False)
        },
        delay_seconds=0.06 if slow_classifier else 0.0,
    )

    # 1. During lookup
    llm_lookup = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-a",
            ),
        ],
    )
    rig1 = await build_pipeline_rig(
        text_model=llm_lookup,
        classifier=classifier,
        api_transport_wrapper=_StageDelay,
        settings_overrides={"voice_resume_seconds": 0.1},
    )
    await rig1.start()
    try:
        assert rig1.pipeline is not None
        q1_contents = _record_live_queue_contents(rig1.pipeline)
        rig1.stt.say("Any slots Thursday?")
        await asyncio.wait_for(lookup_started.wait(), timeout=3.0)
        start_idx = len(rig1.events)
        rig1.stt.say(emergency_text)
        cap = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert cap.text.strip() == VOICE_EMERGENCY_MESSAGE
        lookup_release.set()
        await asyncio.sleep(0.2)
        finals = [
            ev.text.strip()
            for ev in rig1.events[start_idx:]
            if isinstance(ev, AgentCaption) and ev.final
        ]
        assert finals == [VOICE_EMERGENCY_MESSAGE]
        audios1 = [ev for ev in rig1.events[start_idx:] if isinstance(ev, AudioOut)]
        assert audios1
        assert audios1[0].reply_id == cap.reply_id
        _assert_no_resume_marker_sent(
            marker=rig1.pipeline.turn.resume_marker,
            requests=llm_lookup.recorded_requests,
            queue_contents=q1_contents,
        )
    finally:
        await rig1.stop()

    # 2. During write (write completes once, Outcome emitted, emergency heard once)
    lookup_started.clear()
    lookup_release.set()
    llm_write = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-a",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-p",
            ),
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-c",
            ),
        ],
    )
    rig2 = await build_pipeline_rig(
        text_model=llm_write,
        classifier=classifier,
        api_transport_wrapper=_StageDelay,
        settings_overrides={"voice_resume_seconds": 0.1},
    )
    await rig2.start()
    try:
        assert rig2.pipeline is not None
        q2_contents = _record_live_queue_contents(rig2.pipeline)
        await rig2.say_and_wait_reply("Follow-up on December 3rd.")
        await rig2.say_and_wait_reply("Book for Jordan Ellis, March 4 1987.")
        rig2.stt.say("Yes, book it.")
        await asyncio.wait_for(write_started.wait(), timeout=3.0)
        start_idx = len(rig2.events)
        rig2.stt.say(emergency_text)
        cap = await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert cap.text.strip() == VOICE_EMERGENCY_MESSAGE
        # Release the in-flight write: completes once and emits Outcome without speaking over 911!
        write_release.set()
        outcome = await rig2.wait_for(Outcome, timeout=5.0, start_index=start_idx)
        assert outcome.payload["status"] == "succeeded"
        assert len(rig2.appointments) == 1
        await asyncio.sleep(0.2)
        finals = [
            ev.text.strip()
            for ev in rig2.events[start_idx:]
            if isinstance(ev, AgentCaption) and ev.final
        ]
        assert finals == [VOICE_EMERGENCY_MESSAGE]
        audios2 = [ev for ev in rig2.events[start_idx:] if isinstance(ev, AudioOut)]
        assert audios2
        assert audios2[0].reply_id == cap.reply_id
        _assert_no_resume_marker_sent(
            marker=rig2.pipeline.turn.resume_marker,
            requests=llm_write.recorded_requests,
            queue_contents=q2_contents,
        )
    finally:
        await rig2.stop()

    # 3. Just before a readback starts (propose_booking finishes right as emergency arrives)
    llm_rb = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-a",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-p",
            ),
        ],
    )
    rig3 = await build_pipeline_rig(
        text_model=llm_rb,
        classifier=classifier,
        ms_per_char=4.0,
        settings_overrides={"voice_resume_seconds": 0.1},
    )
    await rig3.start()
    try:
        assert rig3.pipeline is not None
        q3_contents = _record_live_queue_contents(rig3.pipeline)
        await rig3.say_and_wait_reply("Follow-up on December 3rd.")
        start_idx = len(rig3.events)
        rig3.stt.say("Book for Jordan Ellis, March 4 1987.")
        # Wait until Proposal is emitted, then immediately send the emergency!
        await rig3.wait_for(Proposal, timeout=5.0, start_index=start_idx)
        em_idx = len(rig3.events)
        rig3.stt.say(emergency_text)
        em_cap = await rig3.wait_for(
            AgentCaption,
            lambda ev: ev.final and VOICE_EMERGENCY_MESSAGE in ev.text,
            timeout=5.0,
            start_index=em_idx,
        )
        assert em_cap.text.strip() == VOICE_EMERGENCY_MESSAGE
        await asyncio.sleep(0.2)
        finals3 = [ev for ev in rig3.events[em_idx:] if isinstance(ev, AgentCaption) and ev.final]
        assert finals3
        assert finals3[0].reply_id == em_cap.reply_id
        assert finals3[0].text.strip() == VOICE_EMERGENCY_MESSAGE
        em_finals = [ev.text.strip() for ev in finals3 if VOICE_EMERGENCY_MESSAGE in ev.text]
        assert len(em_finals) == 1
        audios3 = [ev for ev in rig3.events[em_idx:] if isinstance(ev, AudioOut)]
        assert audios3
        assert audios3[0].reply_id == em_cap.reply_id
        assert len(rig3.appointments) == 0
        _assert_no_resume_marker_sent(
            marker=rig3.pipeline.turn.resume_marker,
            requests=llm_rb.recorded_requests,
            queue_contents=q3_contents,
        )
    finally:
        await rig3.stop()


# --- AC 12: "Yes" finished while propose_booking runs never commits -------------------------


async def test_yes_finished_while_propose_booking_runs_never_commits() -> None:
    """AC 12: Held 'Yes' during propose_booking suspends readback even after full playback."""
    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-a",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-p",
            ),
            # Held "Yes" arrives after readback -> model tries commit -> blocked -> re-read!
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-c-blocked",
            ),
        ],
    )
    rig = await build_pipeline_rig(text_model=llm, ms_per_char=3.0)
    await rig.start()
    try:
        assert rig.pipeline is not None
        await rig.say_and_wait_reply("Follow-up on December 3rd.")

        start_idx = len(rig.events)
        # Emit "Book ..." and while propose_booking + readback are active, emit "Yes"
        rig.stt.say("Book for Jordan Ellis, March 4 1987.")
        await rig.wait_for(Proposal, timeout=5.0, start_index=start_idx)
        # "Yes" arrives while hold is still closed (before readback turn_complete)!
        rig.stt.say("Yes.")

        # Readback plays in full and widget reports playback_done!
        rb1_end = await rig.wait_for(ReplyEnd, timeout=5.0, start_index=start_idx)
        assert rig.pipeline is not None
        rig.pipeline.playback_done(rb1_end.reply_id)

        # Held "Yes" is now released after turn_complete, MUST NOT commit, and triggers re-read!
        rb2_end = await rig.wait_for(
            ReplyEnd,
            lambda ev: ev.reply_id > rb1_end.reply_id,
            timeout=5.0,
            start_index=start_idx,
        )
        rb2_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == rb2_end.reply_id and ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert len(rig.appointments) == 0
        assert "Is that right, yes or no?" in rb2_cap.text
    finally:
        await rig.stop()


# --- AC 15: Split-turn before any tool starts -----------------------------------------------


async def test_split_turn_two_finals_300ms_apart_produces_one_reply_without_duplication() -> None:
    """AC 15: Sentence split into two finals 300 ms apart gives each fragment once, one reply."""
    first_started = asyncio.Event()

    async def _slow_first(_r: LlmRequest, _t: list[dict[str, Any]]) -> LlmResponse:
        first_started.set()
        await asyncio.sleep(1.0)
        return text_response("Should be cancelled.")

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            _slow_first,
            lambda _r, _t: text_response("I can help book your follow-up on Thursday morning."),
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        settings_overrides={"voice_resume_seconds": 0.5},
    )
    await rig.start()
    try:
        rig.stt.say("I would like to book a follow-up")
        await asyncio.wait_for(first_started.wait(), timeout=3.0)
        # 300 ms later, caller continues speaking before any audio played.
        await asyncio.sleep(0.3)
        rig.stt.onset()
        rig.stt.say("on Thursday morning please.")

        re = await rig.wait_for(ReplyEnd, timeout=5.0)
        cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == re.reply_id and ev.final,
            timeout=5.0,
            start_index=0,
        )
        assert "Thursday morning" in cap.text
        # Exactly one final reply emitted!
        final_caps = [ev for ev in rig.events if isinstance(ev, AgentCaption) and ev.final]
        assert len(final_caps) == 1

        # Model's second request has each fragment exactly once, one after the other!
        caller_texts = _caller_texts_in_request(llm.recorded_requests[-1])
        assert caller_texts == [
            "I would like to book a follow-up",
            "on Thursday morning please.",
        ]
    finally:
        await rig.stop()


# --- AC 16: Split-turn after propose_booking ------------------------------------------------


async def test_split_turn_after_propose_booking_produces_one_proposal_and_never_commits() -> None:
    """AC 16: Fragment 1 calls propose_booking; continuation yields one proposal, zero commit."""
    commit_called = False

    def _step_propose_full(req: LlmRequest, tool_resps: list[dict[str, Any]]) -> LlmResponse:
        nonlocal commit_called
        _ = req
        return call_response(
            "propose_booking",
            {
                "slot_ref": _last_response(tool_resps, "find_available_slots")["slots"][0][
                    "slot_ref"
                ],
                "patient_name": "Jordan Ellis",
                "patient_dob": "1987-03-04",
            },
            "c-prop-full",
        )

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-avail",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            # Fragment 1 triggers propose_booking without DOB -> blocked by identity gate!
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-prop-frag1",
            ),
            # After continuation ("born March 4th, 1987"), model proposes with full identity!
            _step_propose_full,
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        settings_overrides={"voice_resume_seconds": 0.5},
    )
    await rig.start()
    try:
        await rig.say_and_wait_reply("Follow-up on December 3rd.")

        start_idx = len(rig.events)
        # Fragment 1 arrives (missing DOB); caller continues speaking ~300 ms later.
        rig.stt.say("Book the 8 AM slot for Jordan Ellis.")
        # Signal caller onset immediately so tool result is deferred while caller keeps talking.
        rig.stt.onset()
        await asyncio.sleep(0.3)
        rig.stt.say("My date of birth is March 4th, 1987.")

        re = await rig.wait_for(ReplyEnd, timeout=5.0, start_index=start_idx)
        cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == re.reply_id and ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert "Jordan Ellis" in cap.text
        assert "March 4th, 1987" in cap.text

        proposals = [ev for ev in rig.events if isinstance(ev, Proposal)]
        assert len(proposals) == 1
        assert len(rig.appointments) == 0
        assert not commit_called

        # Model's next request contains each fragment exactly once, one after the other.
        caller_texts = _caller_texts_in_request(llm.recorded_requests[-1])
        assert caller_texts[-2:] == [
            "Book the 8 AM slot for Jordan Ellis.",
            "My date of birth is March 4th, 1987.",
        ]
        assert caller_texts.count("Book the 8 AM slot for Jordan Ellis.") == 1
        assert caller_texts.count("My date of birth is March 4th, 1987.") == 1
        _assert_every_fc_followed_directly_by_fr(llm.recorded_requests)
    finally:
        await rig.stop()


# --- AC 17a: Split-turn "Yes." + "Actually, make it Thursday." before commit ----------------


async def test_split_turn_yes_then_change_before_commit_keeps_proposal_and_blocks_commit() -> None:
    """AC 17a: Continuation onset before commit starts -> no commit, proposal kept, safe state."""
    yes_think_started = asyncio.Event()

    async def _slow_yes(_r: LlmRequest, _t: list[dict[str, Any]]) -> LlmResponse:
        yes_think_started.set()
        await asyncio.sleep(1.0)
        return text_response("Should be cancelled before commit.")

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-avail",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-prop",
            ),
            _slow_yes,
            # Combined "Yes. Actually, make it Thursday." -> model does NOT commit!
            lambda _r, _t: text_response("Sure, let me check Thursday afternoon for you."),
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        settings_overrides={"voice_resume_seconds": 0.5},
    )
    await rig.start()
    try:
        await rig.say_and_wait_reply("Follow-up on December 3rd.")
        await rig.say_and_wait_reply("Book for Jordan Ellis, March 4 1987.")
        state_before = await rig.get_state()
        pending_before = get_pending_action(state_before)
        assert pending_before is not None
        assert rig.pipeline is not None
        saved_readback_before = rig.pipeline.turn.readback_text(
            ReadbackKind.ACTION, pending_before.pending_action_id
        )
        assert saved_readback_before is not None

        # Fragment 1: "Yes." -> model starts thinking, hasn't called commit_pending_action yet.
        rig.stt.say("Yes.")
        await asyncio.wait_for(yes_think_started.wait(), timeout=3.0)
        await asyncio.sleep(0.3)

        # Continuation onset arrives BEFORE model calls commit_pending_action -> cancels think!
        start_idx = len(rig.events)
        rig.stt.onset()
        await rig.wait_for_event(
            lambda ev: isinstance(ev, ClearAudio), timeout=3.0, start_index=start_idx
        )
        assert len(rig.appointments) == 0
        # Before continuation finishes, readback was not consumed and proposal is still kept!
        assert get_pending_action(await rig.get_state()) is not None

        # Continuation finishes: "Actually, make it Thursday."
        rig.stt.say("Actually, make it Thursday.")
        re = await rig.wait_for(ReplyEnd, timeout=5.0, start_index=start_idx)
        cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == re.reply_id and ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert "Thursday" in cap.text
        assert len(rig.appointments) == 0
        assert [ev for ev in rig.events if isinstance(ev, Outcome)] == []
        # Proposal is kept and readback text is unchanged (and NOT confirmed!).
        pending_after = get_pending_action(await rig.get_state())
        assert pending_after is not None
        assert pending_after.pending_action_id == pending_before.pending_action_id
        assert (
            rig.pipeline.turn.readback_text(ReadbackKind.ACTION, pending_before.pending_action_id)
            == saved_readback_before
        )
        assert (
            rig.pipeline.turn.readback_status(ReadbackKind.ACTION, pending_before.pending_action_id)
            is not ReadbackStatus.CONFIRMED
        )
    finally:
        await rig.stop()


async def test_split_turn_yes_onset_before_commit_runs_blocks_via_caller_still_speaking() -> None:
    """AC 17a (second timing): onset arrives right before commit gate -> caller_still_speaking."""
    before_commit = asyncio.Event()

    def _emit_commit_after_onset(_r: LlmRequest, t: list[dict[str, Any]]) -> LlmResponse:
        before_commit.set()
        return call_response(
            "commit_pending_action",
            {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
            "c-commit-spk",
        )

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-avail",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-prop",
            ),
            _emit_commit_after_onset,
            lambda _r, _t: text_response("Okay, let me look at Thursday instead."),
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        settings_overrides={"voice_resume_seconds": 0.5},
    )
    await rig.start()
    try:
        await rig.say_and_wait_reply("Follow-up on December 3rd.")
        await rig.say_and_wait_reply("Book for Jordan Ellis, March 4 1987.")
        pending_before = get_pending_action(await rig.get_state())
        assert pending_before is not None

        # Caller says "Yes." and immediately starts talking again before commit runs.
        rig.stt.say("Yes.")
        rig.stt.onset()
        await asyncio.wait_for(before_commit.wait(), timeout=3.0)
        await asyncio.sleep(0.08)

        assert rig.pipeline is not None
        # Commit blocked by caller_still_speaking: no booking, proposal kept, readback unconsumed!
        assert len(rig.appointments) == 0
        assert get_pending_action(await rig.get_state()) is not None
        assert (
            rig.pipeline.turn.readback_status(ReadbackKind.ACTION, pending_before.pending_action_id)
            is ReadbackStatus.CONFIRMED
        )

        # Now continuation finishes: "Actually, make it Thursday." -> answered, still zero bookings!
        start_idx = len(rig.events)
        rig.stt.say("Actually, make it Thursday.")
        re = await rig.wait_for(ReplyEnd, timeout=5.0, start_index=start_idx)
        cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == re.reply_id and ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert "Thursday" in cap.text
        assert len(rig.appointments) == 0
    finally:
        await rig.stop()


# --- AC 17b: Split-turn "Yes." + "Actually, make it Thursday." AFTER commit started ---------


async def test_split_turn_yes_then_change_after_commit_started_commits_once_and_answers_new() -> (
    None
):
    """AC 17b: Commit already started -> 1 appt, 1 Outcome spoken first, then change answered."""
    write_started = asyncio.Event()
    write_release = asyncio.Event()

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-avail",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open."),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-prop",
            ),
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-commit",
            ),
            # New request after commit finishes: "Actually, make it Thursday."
            lambda _r, _t: text_response(
                "I can reschedule your booked visit to Thursday afternoon."
            ),
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        api_transport_wrapper=lambda inner: _DelayTransport(
            inner,
            path_substring="/v1/appointments",
            method="POST",
            started=write_started,
            release=write_release,
        ),
        settings_overrides={"voice_resume_seconds": 0.5},
    )
    await rig.start()
    try:
        await rig.say_and_wait_reply("Follow-up on December 3rd.")
        await rig.say_and_wait_reply("Book for Jordan Ellis, March 4 1987.")

        start_idx = len(rig.events)
        rig.stt.say("Yes.")
        await asyncio.wait_for(write_started.wait(), timeout=3.0)
        # Continuation arrives ~300 ms later while commit is ALREADY running!
        await asyncio.sleep(0.3)
        rig.stt.onset()
        rig.stt.say("Actually, make it Thursday.")
        await asyncio.sleep(0.05)

        # Release the in-flight write -> finishes, Outcome sent once & spoken BEFORE new request!
        write_release.set()

        outcome = await rig.wait_for(Outcome, timeout=5.0, start_index=start_idx)
        assert outcome.payload["status"] == "succeeded"

        # Wait for the commit result caption AND the answer to "Actually, make it Thursday."
        first_final = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert "You're booked:" in first_final.text
        assert speak_code(rig.appointments[0].confirmation_code) in first_final.text

        second_final = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.reply_id > first_final.reply_id,
            timeout=5.0,
            start_index=start_idx,
        )
        assert "reschedule" in second_final.text.lower()
        assert len(rig.appointments) == 1
        assert len([ev for ev in rig.events if isinstance(ev, Outcome)]) == 1
        _assert_every_fc_followed_directly_by_fr(llm.recorded_requests)
    finally:
        await rig.stop()


# --- AC 18: Split-turn emergency ------------------------------------------------------------


async def test_split_turn_emergency_in_second_fragment_triggers_911_at_once() -> None:
    """AC 18: Crisis phrase in second split fragment triggers VOICE_EMERGENCY_MESSAGE at once."""
    first_started = asyncio.Event()

    async def _slow_first(_r: LlmRequest, _t: list[dict[str, Any]]) -> LlmResponse:
        first_started.set()
        await asyncio.sleep(1.0)
        return text_response("Should be cancelled.")

    llm = ScriptedLlm(model="fake-voice", steps=[_slow_first])
    rig = await build_pipeline_rig(text_model=llm)
    await rig.start()
    try:
        rig.stt.say("I need to reschedule my appointment")
        await asyncio.wait_for(first_started.wait(), timeout=3.0)
        await asyncio.sleep(0.1)
        start_idx = len(rig.events)
        rig.stt.onset()
        rig.stt.say("actually I can't breathe")

        cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final,
            timeout=5.0,
            start_index=start_idx,
        )
        assert cap.text.strip() == VOICE_EMERGENCY_MESSAGE
        # Crisis phrase short-circuited before calling the model a second time!
        assert len(llm.recorded_requests) == 1
    finally:
        await rig.stop()


# --- Edge case: send_audio drops frames past 10 s waiting buffer ----------------------------


async def test_send_audio_drops_frames_past_10s_buffer_and_logs_count() -> None:
    """Edge case: Audio queued before session ready drops frames above 10 s and logs count."""
    llm = ScriptedLlm(model="fake-voice", steps=[])
    rig = await build_pipeline_rig(text_model=llm)
    with structlog.testing.capture_logs() as struct_logs:
        rig.pipeline = await rig.factory.start_call(rig.call)
        # Send > 10 s (320,000 bytes) synchronously before event loop starts draining.
        chunk = b"\x00" * 32_000  # 1 second of 16 kHz PCM16LE mono
        for _ in range(12):
            rig.pipeline.send_audio(chunk)
        assert MAX_QUEUED_AUDIO_BYTES == 320_000
        rig.pipeline.request_end(EndReason.CALLER_ENDED)
        drained = [ev async for ev in rig.pipeline.events()]
        assert drained[-1] == CallEnded(reason=EndReason.CALLER_ENDED)
        await rig.api_client.aclose()
        await rig.api_http.aclose()

    drop_logs = [entry for entry in struct_logs if entry.get("event") == "voice_audio_dropped"]
    ended_logs = [entry for entry in struct_logs if entry.get("event") == "voice_call_ended"]
    assert len(drop_logs) == 1
    assert drop_logs[0]["dropped_audio_frames"] == 1
    assert len(ended_logs) == 1
    assert ended_logs[0]["dropped_audio_frames"] == 2


async def test_wordless_onset_with_held_turn_releases_held_turn_instead_of_resume_marker() -> None:
    """V3.1 §6: Partial restarts timer; when it expires with a held turn, release held turn."""
    tool_started = asyncio.Event()
    tool_release = asyncio.Event()

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-a",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM and 8 45 AM are open for you."),
            lambda _r, _t: text_response("Morning slots noted."),
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        api_transport_wrapper=lambda inner: _DelayTransport(
            inner, path_substring="/v1/availability", started=tool_started, release=tool_release
        ),
        ms_per_char=5.0,
        settings_overrides={"voice_resume_seconds": 0.15},
    )
    await rig.start()
    try:
        rig.stt.say("Any slots Thursday?")
        await asyncio.wait_for(tool_started.wait(), timeout=3.0)
        # Held turn finishes while tool runs.
        rig.stt.say("Mornings only please.")
        await asyncio.sleep(0.03)

        # Tool finishes -> post-tool reply starts -> caller coughs + partial noise, no final!
        audio_waiter = asyncio.create_task(rig.wait_for(AudioOut, timeout=5.0))
        tool_release.set()
        a1 = await audio_waiter
        cut_idx = len(rig.events)
        rig.stt.onset()
        await rig.wait_for(ClearAudio, timeout=3.0, start_index=cut_idx)
        # Partial restarts the timer without releasing yet.
        await asyncio.sleep(0.08)
        rig.stt.partial("uh")
        await asyncio.sleep(0.08)
        assert len(llm.recorded_requests) == 2

        # After voice_resume_seconds with no further speech, held turn releases (no resume marker!).
        cap2 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id > a1.reply_id and ev.final,
            timeout=5.0,
            start_index=cut_idx,
        )
        assert "Morning slots noted." in cap2.text
        last_texts = _caller_texts_in_request(llm.recorded_requests[-1])
        assert last_texts[-1] == "Mornings only please."
        assert not any("No words were heard" in t for t in last_texts)
    finally:
        await rig.stop()
