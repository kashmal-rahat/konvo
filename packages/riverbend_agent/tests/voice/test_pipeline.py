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
    StateChanged,
    VoiceCallContext,
    VoiceCallState,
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
from .harness import PipelineTestRig, build_pipeline_rig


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


def _first_clear_after(events: list[VoiceEvent], start_idx: int) -> int:
    """Return index of the first ClearAudio at or after start_idx, else start_idx."""
    for idx in range(start_idx, len(events)):
        if isinstance(events[idx], ClearAudio):
            return idx
    return start_idx


def _assert_emergency_interrupted_readback(
    *,
    events: list[VoiceEvent],
    proposal_turn_start: int,
    em_idx: int,
    em_cap: AgentCaption,
    readback_text: str | None,
) -> None:
    """Assert emergency cuts any readback cleanly and is spoken first after the cut."""
    cut_idx = _first_clear_after(events, em_idx)
    em_cap_idx = next(idx for idx in range(em_idx, len(events)) if events[idx] is em_cap)

    prior_reply_ids = {
        ev.reply_id
        for ev in events[proposal_turn_start:em_cap_idx]
        if isinstance(ev, (AudioOut, AgentCaption)) and ev.reply_id != em_cap.reply_id
    }
    assert len(prior_reply_ids) <= 1
    readback_reply_id = next(iter(prior_reply_ids), None)

    audios_after_cut = [
        (idx, ev)
        for idx, ev in enumerate(events[cut_idx:], start=cut_idx)
        if isinstance(ev, AudioOut)
    ]
    assert audios_after_cut
    first_em_audio_idx, first_audio = audios_after_cut[0]
    assert first_audio.reply_id == em_cap.reply_id
    if readback_reply_id is not None:
        assert all(ev.reply_id != readback_reply_id for _, ev in audios_after_cut)

    finals_before_em = [
        (idx, ev)
        for idx, ev in enumerate(events[em_idx:em_cap_idx], start=em_idx)
        if isinstance(ev, AgentCaption) and ev.final
    ]
    assert len(finals_before_em) <= 1
    if finals_before_em:
        pre_idx, pre_cap = finals_before_em[0]
        assert readback_reply_id is not None
        assert readback_text is not None
        assert pre_cap.reply_id == readback_reply_id
        assert pre_cap.text.strip() == "" or readback_text.startswith(pre_cap.text.strip())
        assert pre_idx < first_em_audio_idx

    finals_from_audio = [
        ev for ev in events[first_em_audio_idx:] if isinstance(ev, AgentCaption) and ev.final
    ]
    assert len(finals_from_audio) == 1
    assert finals_from_audio[0].reply_id == em_cap.reply_id
    assert finals_from_audio[0].text.strip() == VOICE_EMERGENCY_MESSAGE

    em_finals = [
        ev.text.strip()
        for ev in events[em_idx:]
        if isinstance(ev, AgentCaption) and ev.final and VOICE_EMERGENCY_MESSAGE in ev.text
    ]
    assert em_finals == [VOICE_EMERGENCY_MESSAGE]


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
        proposal = await rig3.wait_for(Proposal, timeout=5.0, start_index=start_idx)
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
        readback_text = rig3.pipeline.turn.readback_text(
            ReadbackKind.ACTION, proposal.summary.pending_action_id
        )
        _assert_emergency_interrupted_readback(
            events=rig3.events,
            proposal_turn_start=start_idx,
            em_idx=em_idx,
            em_cap=em_cap,
            readback_text=readback_text,
        )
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


# ============================================================================================
# V3.2 Call behaviour: greeting, fillers, silence, time/turn limits, recovery, latency
# ============================================================================================


def _ack_all_replies(rig: PipelineTestRig, start_index: int = 0) -> None:
    """Acknowledge playback_done for every ReplyEnd emitted from start_index onward."""
    assert rig.pipeline is not None
    for ev in rig.events[start_index:]:
        if isinstance(ev, ReplyEnd):
            rig.pipeline.playback_done(ev.reply_id)


async def _wait_greeting_and_ack(rig: PipelineTestRig) -> tuple[int, str]:
    """Wait for the V3.2 greeting ReplyEnd + AgentCaption and mark it played."""
    from riverbend_agent.voice.phrases import GREETING_TEXT

    re = await rig.wait_for(ReplyEnd, timeout=5.0, start_index=0)
    cap = await rig.wait_for(
        AgentCaption,
        lambda ev: ev.reply_id == re.reply_id and ev.final,
        timeout=5.0,
        start_index=0,
    )
    assert cap.text == GREETING_TEXT
    assert rig.pipeline is not None
    rig.pipeline.playback_done(re.reply_id)
    return re.reply_id, cap.text


async def test_v32_greeting_plays_first_can_be_interrupted_without_repeat_or_model_call() -> None:
    """V3.2 AC 1: Greeting plays first, adds zero model calls, and wordless cut starts silence."""
    from riverbend_agent.voice.phrases import GREETING_TEXT, PHRASE_TEXTS, PhraseKey

    from .test_call_timers import FakeMonotonicClock

    clock = FakeMonotonicClock(start=0.0)
    llm = ScriptedLlm(
        model="fake-voice",
        steps=[lambda _r, _t: text_response("We open at eight A M.")],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        enable_phrases=True,
        monotonic_fn=clock.now,
        sleep_fn=clock.sleep,
        settings_overrides={
            "voice_resume_seconds": 0.1,
            "voice_silence_prompt_seconds": 8.0,
            "voice_silence_end_seconds": 8.0,
        },
    )
    await rig.start()
    try:
        # Greeting plays immediately as reply 1 with zero model calls.
        re_greet = await rig.wait_for(ReplyEnd, timeout=5.0, start_index=0)
        cap_greet = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == re_greet.reply_id and ev.final,
            timeout=5.0,
            start_index=0,
        )
        assert re_greet.reply_id == 1
        assert cap_greet.text == GREETING_TEXT
        assert len(llm.recorded_requests) == 0

        # Interrupt the greeting with a wordless onset: ClearAudio, NOT repeated, no model call.
        cut_idx = len(rig.events)
        rig.stt.onset()
        await rig.wait_for(ClearAudio, timeout=3.0, start_index=cut_idx)
        await clock.advance(0.15)
        assert len(llm.recorded_requests) == 0
        assert [
            ev
            for ev in rig.events[cut_idx:]
            if isinstance(ev, AgentCaption) and ev.text == GREETING_TEXT
        ] == []

        # Silence timer starts after the wordless greeting cut -> still_there after 8 s.
        await clock.advance(7.5)
        assert [
            ev
            for ev in rig.events[cut_idx:]
            if isinstance(ev, AgentCaption) and ev.text == PHRASE_TEXTS[PhraseKey.STILL_THERE][0]
        ] == []
        await clock.advance(0.6)
        still = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.STILL_THERE][0],
            timeout=3.0,
            start_index=cut_idx,
        )
        assert still.final is True
        assert len(llm.recorded_requests) == 0

        # Now caller actually speaks -> model handles the turn normally.
        assert rig.pipeline is not None
        rig.pipeline.playback_done(still.reply_id)
        reply_idx = len(rig.events)
        rig.stt.say("What are your hours?")
        cap_ans = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "eight" in ev.text,
            timeout=5.0,
            start_index=reply_idx,
        )
        assert cap_ans.reply_id > still.reply_id
        assert len(llm.recorded_requests) == 1
    finally:
        await rig.stop()


async def test_v32_fillers_kind_per_tool_once_per_turn_no_repeat_and_none_for_propose() -> None:
    """V3.2 AC 2: Right filler kind per tool, once per turn, no repeat, none for propose_*."""
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            # Turn 1: chained lookup tools -> exactly 1 lookup filler.
            lambda _r, _t: call_response("list_appointment_types", {}, "c-t1"),
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-t2",
            ),
            lambda _r, _t: text_response("Thursday at eight A M is open."),
            # Turn 2: another lookup (get_clinic_info) -> lookup filler, different from Turn 1!
            lambda _r, _t: call_response("get_clinic_info", {"topic": "parking"}, "c-t3"),
            lambda _r, _t: text_response("Free parking is in Lot B."),
            # Turn 3: check_insurance -> insurance filler.
            lambda _r, _t: call_response("check_insurance", {"plan_name": "Aetna"}, "c-t4"),
            lambda _r, _t: text_response("Yes, we accept Aetna."),
            # Turn 4: propose_booking -> NO filler!
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-t5",
            ),
            # Turn 5: commit_pending_action -> write filler.
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-t6",
            ),
            # Turn 6: agent speaks BEFORE calling get_clinic_info -> NO filler!
            lambda _r, _t: [
                text_response("Sure, checking now. ", partial=True),
                call_response("get_clinic_info", {"topic": "hours"}, "c-t7"),
            ],
            lambda _r, _t: text_response("We open at eight A M."),
        ],
    )
    rig = await build_pipeline_rig(text_model=llm, enable_phrases=True)
    await rig.start()
    try:
        assert rig.pipeline is not None
        await _wait_greeting_and_ack(rig)

        # Turn 1: chained lookup tools -> exactly 1 lookup filler.
        idx = len(rig.events)
        rig.stt.say("What visit types and Thursday slots do you have?")
        ans1 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "eight A M" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        t1_fillers = [
            ev.text
            for ev in rig.events[idx:]
            if isinstance(ev, AgentCaption)
            and ev.final
            and ev.text in PHRASE_TEXTS[PhraseKey.LOOKUP]
        ]
        assert len(t1_fillers) == 1
        rig.pipeline.playback_done(ans1.reply_id)

        # Turn 2: get_clinic_info -> 1 lookup filler, never the same as Turn 1!
        idx = len(rig.events)
        rig.stt.say("Where do I park?")
        ans2 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Lot B" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        t2_fillers = [
            ev.text
            for ev in rig.events[idx:]
            if isinstance(ev, AgentCaption)
            and ev.final
            and ev.text in PHRASE_TEXTS[PhraseKey.LOOKUP]
        ]
        assert len(t2_fillers) == 1
        assert t2_fillers[0] != t1_fillers[0]
        rig.pipeline.playback_done(ans2.reply_id)

        # Turn 3: check_insurance -> 1 insurance filler.
        idx = len(rig.events)
        rig.stt.say("Do you take Aetna?")
        ans3 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Aetna" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        t3_fillers = [
            ev.text
            for ev in rig.events[idx:]
            if isinstance(ev, AgentCaption)
            and ev.final
            and ev.text in PHRASE_TEXTS[PhraseKey.INSURANCE]
        ]
        assert len(t3_fillers) == 1
        rig.pipeline.playback_done(ans3.reply_id)

        # Turn 4: propose_booking -> ZERO fillers!
        all_fillers = (
            set(PHRASE_TEXTS[PhraseKey.LOOKUP])
            | set(PHRASE_TEXTS[PhraseKey.INSURANCE])
            | set(PHRASE_TEXTS[PhraseKey.WRITE])
        )
        idx = len(rig.events)
        rig.stt.say("Book Thursday for Jordan Ellis, March 4 1987.")
        ans4 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Is that right, yes or no?" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        t4_fillers = [
            ev.text
            for ev in rig.events[idx:]
            if isinstance(ev, AgentCaption) and ev.final and ev.text in all_fillers
        ]
        assert t4_fillers == []
        rig.pipeline.playback_done(ans4.reply_id)

        # Turn 5: commit_pending_action -> 1 write filler.
        idx = len(rig.events)
        rig.stt.say("Yes, book it.")
        ans5 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "booked" in ev.text.lower(),
            timeout=5.0,
            start_index=idx,
        )
        t5_fillers = [
            ev.text
            for ev in rig.events[idx:]
            if isinstance(ev, AgentCaption)
            and ev.final
            and ev.text in PHRASE_TEXTS[PhraseKey.WRITE]
        ]
        assert len(t5_fillers) == 1
        rig.pipeline.playback_done(ans5.reply_id)

        # Turn 6: agent speaks before calling tool -> ZERO fillers!
        idx = len(rig.events)
        rig.stt.say("What are your hours?")
        ans6 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "open at eight" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        t6_fillers = [
            ev.text
            for ev in rig.events[idx:]
            if isinstance(ev, AgentCaption) and ev.final and ev.text in all_fillers
        ]
        assert t6_fillers == []
        rig.pipeline.playback_done(ans6.reply_id)
    finally:
        await rig.stop()


async def test_v32_silence_prompt_goodbye_and_yes_after_still_there_does_not_commit() -> None:
    """V3.2 ACs 3 & 4: Silence prompt + goodbye; 'Yes' to 'Are you still there?' rereads details."""
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    from .test_call_timers import FakeMonotonicClock

    # Part A (AC 4): Readback -> 8 s silence -> still_there -> "Yes" -> no commit, rereads.
    clock1 = FakeMonotonicClock(start=0.0)
    llm1 = ScriptedLlm(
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
            # Caller says "Yes." to still_there -> model tries commit -> blocked -> reread.
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-c1",
            ),
            # Caller says "Yes, book it." after reread -> commits!
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-c2",
            ),
        ],
    )
    rig1 = await build_pipeline_rig(
        text_model=llm1,
        enable_phrases=True,
        monotonic_fn=clock1.now,
        sleep_fn=clock1.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 8.0,
            "voice_silence_end_seconds": 8.0,
        },
    )
    await rig1.start()
    try:
        assert rig1.pipeline is not None
        await _wait_greeting_and_ack(rig1)

        idx = len(rig1.events)
        rig1.stt.say("Thursday follow-up please.")
        await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.final and "8 AM" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        _ack_all_replies(rig1, idx)

        idx = len(rig1.events)
        rig1.stt.say("Book for Jordan Ellis, March 4 1987.")
        await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Is that right, yes or no?" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        _ack_all_replies(rig1, idx)

        # 8 s of silence -> "Are you still there?" plays and suspends the readback!
        still_idx = len(rig1.events)
        await clock1.advance(8.0)
        still_cap = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.STILL_THERE][0],
            timeout=3.0,
            start_index=still_idx,
        )
        rig1.pipeline.playback_done(still_cap.reply_id)

        # Caller says "Yes." to "Are you still there?" -> NO commit; details read again!
        reread_idx = len(rig1.events)
        rig1.stt.say("Yes.")
        rb2 = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Is that right, yes or no?" in ev.text,
            timeout=5.0,
            start_index=reread_idx,
        )
        assert len(rig1.appointments) == 0
        assert "Jordan Ellis" in rb2.text
        rig1.pipeline.playback_done(rb2.reply_id)

        # Next clean "Yes, book it." commits!
        commit_idx = len(rig1.events)
        rig1.stt.say("Yes, book it.")
        await rig1.wait_for(Outcome, timeout=5.0, start_index=commit_idx)
        assert len(rig1.appointments) == 1
    finally:
        await rig1.stop()

    # Part B (AC 3): Full silence flow -> still_there -> goodbye_silence -> CallEnded(SILENCE).
    clock2 = FakeMonotonicClock(start=0.0)
    rig2 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        monotonic_fn=clock2.now,
        sleep_fn=clock2.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 8.0,
            "voice_silence_end_seconds": 8.0,
        },
    )
    await rig2.start()
    try:
        assert rig2.pipeline is not None
        await _wait_greeting_and_ack(rig2)
        await clock2.advance(8.0)
        still = await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.STILL_THERE][0],
            timeout=3.0,
            start_index=0,
        )
        rig2.pipeline.playback_done(still.reply_id)
        await clock2.advance(8.0)
        gb = await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_SILENCE][0],
            timeout=3.0,
            start_index=0,
        )
        rig2.pipeline.playback_done(gb.reply_id)
        ended = await rig2.wait_for(CallEnded, timeout=5.0, start_index=0)
        assert ended == CallEnded(reason=EndReason.SILENCE)
    finally:
        await rig2.stop()


async def test_v32_time_warning_and_limit_during_write_and_during_readback() -> None:
    """V3.2 AC 5: Warning at max-60, end at max_seconds including during a write and readback."""
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    from .test_call_timers import FakeMonotonicClock

    # 1. Warning at 60 s (max=120), then commit_pending_action in flight at 120 s ->
    #    write finishes, caller hears result, THEN goodbye_time and CallEnded(TIME_LIMIT).
    write_started = asyncio.Event()
    write_release = asyncio.Event()
    clock = FakeMonotonicClock(start=0.0)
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
    rig = await build_pipeline_rig(
        text_model=llm,
        enable_phrases=True,
        max_seconds=120,
        monotonic_fn=clock.now,
        sleep_fn=clock.sleep,
        api_transport_wrapper=lambda inner: _DelayTransport(
            inner,
            path_substring="/v1/appointments",
            method="POST",
            started=write_started,
            release=write_release,
        ),
        settings_overrides={
            "voice_silence_prompt_seconds": 60.0,
            "voice_silence_end_seconds": 60.0,
        },
    )
    await rig.start()
    try:
        assert rig.pipeline is not None
        await _wait_greeting_and_ack(rig)

        # Advance to t=60 -> time_warning fires!
        await clock.advance(60.0)
        warn = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.TIME_WARNING][0],
            timeout=3.0,
            start_index=0,
        )
        rig.pipeline.playback_done(warn.reply_id)

        # Book up to commit_pending_action.
        idx = len(rig.events)
        rig.stt.say("Thursday follow-up.")
        await rig.wait_for(
            AgentCaption, lambda ev: ev.final and "8 AM" in ev.text, timeout=5.0, start_index=idx
        )
        _ack_all_replies(rig, idx)

        idx = len(rig.events)
        rig.stt.say("Book for Jordan Ellis, March 4 1987.")
        await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Is that right, yes or no?" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        _ack_all_replies(rig, idx)

        # Start commit right before max_seconds!
        await clock.advance(58.0)  # t = 118
        commit_idx = len(rig.events)
        rig.stt.say("Yes, book it.")
        await asyncio.wait_for(write_started.wait(), timeout=3.0)

        # Cross max_seconds=120 while write is running -> NO goodbye_time yet!
        await clock.advance(2.5)  # t = 120.5
        assert [
            ev
            for ev in rig.events[commit_idx:]
            if isinstance(ev, AgentCaption) and ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0]
        ] == []

        # Release write -> Outcome emitted, spoken result arrives!
        write_release.set()
        outcome = await rig.wait_for(Outcome, timeout=5.0, start_index=commit_idx)
        assert outcome.payload["status"] == "succeeded"
        code = outcome.payload["confirmation_code"]
        await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and speak_code(code) in ev.text,
            timeout=5.0,
            start_index=commit_idx,
        )
        # Acknowledge spoken result & write filler -> goodbye_time plays and ends TIME_LIMIT.
        _ack_all_replies(rig, commit_idx)
        await clock.advance(0.0)
        gb_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0],
            timeout=3.0,
            start_index=commit_idx,
        )
        rig.pipeline.playback_done(gb_cap.reply_id)
        ended = await rig.wait_for(CallEnded, timeout=5.0, start_index=commit_idx)
        assert ended == CallEnded(reason=EndReason.TIME_LIMIT)
        assert len(rig.appointments) == 1
    finally:
        await rig.stop()

    # 2. Limit reached during a readback -> no commit, closing line plays.
    clock2 = FakeMonotonicClock(start=0.0)
    llm2 = ScriptedLlm(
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
    rig2 = await build_pipeline_rig(
        text_model=llm2,
        enable_phrases=True,
        max_seconds=30,
        monotonic_fn=clock2.now,
        sleep_fn=clock2.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 60.0,
            "voice_silence_end_seconds": 60.0,
        },
    )
    await rig2.start()
    try:
        assert rig2.pipeline is not None
        await _wait_greeting_and_ack(rig2)
        idx = len(rig2.events)
        rig2.stt.say("Thursday follow-up.")
        await rig2.wait_for(
            AgentCaption, lambda ev: ev.final and "8 AM" in ev.text, timeout=5.0, start_index=idx
        )
        _ack_all_replies(rig2, idx)
        await clock2.advance(29.0)  # t = 29.0, 1 s before max_seconds=30
        idx = len(rig2.events)
        rig2.stt.say("Book for Jordan Ellis, March 4 1987.")
        rb2 = await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Is that right, yes or no?" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        # Hit max_seconds=30 while readback is still playing -> readback is NOT cut,
        # but is suspended so a "yes" after it never commits.
        await clock2.advance(1.0)  # t = 30.0
        assert [ev for ev in rig2.events[idx:] if isinstance(ev, ClearAudio)] == []
        assert [
            ev
            for ev in rig2.events[idx:]
            if isinstance(ev, AgentCaption) and ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0]
        ] == []
        rig2.pipeline.playback_done(rb2.reply_id)
        rig2.stt.say("Yes, book it.")
        await clock2.advance(0.0)
        gb2 = await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0],
            timeout=3.0,
            start_index=idx,
        )
        rig2.pipeline.playback_done(gb2.reply_id)
        ended2 = await rig2.wait_for(CallEnded, timeout=5.0, start_index=idx)
        assert ended2 == CallEnded(reason=EndReason.TIME_LIMIT)
        assert len(rig2.appointments) == 0
    finally:
        await rig2.stop()


async def test_v32_failed_model_turn_always_followed_by_sound() -> None:
    """V3.2 AC 6: Pre-output error, mid-stream error, and TTS failure all emit trouble audio."""
    from riverbend_agent.policy.voice_messages import VOICE_TROUBLE_MESSAGE

    # 1. Pre-output error -> gate emits VOICE_TROUBLE_MESSAGE;
    # 2. Mid-stream error -> CASCADE_TURN_FAILED -> pipeline plays cached trouble phrase!
    async def _mid_stream_fail(
        _req: LlmRequest, _t: list[dict[str, Any]]
    ) -> AsyncGenerator[LlmResponse]:
        yield text_response("Starting to answer ", partial=True)
        await asyncio.sleep(0.01)
        raise RuntimeError("mid_stream_boom")

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: (_ for _ in ()).throw(RuntimeError("pre_output_boom")),
            _mid_stream_fail,
        ],
    )
    rig = await build_pipeline_rig(text_model=llm, enable_phrases=True)
    await rig.start()
    try:
        assert rig.pipeline is not None
        await _wait_greeting_and_ack(rig)

        # Pre-output error -> trouble audio + caption.
        idx1 = len(rig.events)
        rig.stt.say("First question.")
        cap1 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_TROUBLE_MESSAGE,
            timeout=5.0,
            start_index=idx1,
        )
        assert any(
            isinstance(ev, AudioOut) and ev.reply_id == cap1.reply_id for ev in rig.events[idx1:]
        )
        rig.pipeline.playback_done(cap1.reply_id)

        # Mid-stream error -> CASCADE_TURN_FAILED -> cached trouble phrase audio + caption!
        idx2 = len(rig.events)
        rig.stt.say("Second question.")
        cap2 = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_TROUBLE_MESSAGE,
            timeout=5.0,
            start_index=idx2,
        )
        assert any(
            isinstance(ev, AudioOut) and ev.reply_id == cap2.reply_id for ev in rig.events[idx2:]
        )
        rig.pipeline.playback_done(cap2.reply_id)
    finally:
        await rig.stop()

    # 3. TTS fails on the live turn (after load) -> CASCADE_TURN_FAILED -> cached trouble!
    class _FailAfterLoadEgress(LiveEgress):
        def __init__(self) -> None:
            self.fail_live = False

        async def __call__(
            self, text: AsyncIterator[str], *, cancel: asyncio.Event
        ) -> AsyncGenerator[EgressEvent]:
            full = "".join([chunk async for chunk in text])
            if cancel.is_set():
                return
            if self.fail_live:
                raise RuntimeError("tts_live_boom")
            yield AudioChunk(
                blob=types.Blob(data=b"\x01\x02" * 240, mime_type="audio/pcm;rate=24000")
            )
            yield AgentSpokenOutput(text=full)

    tts = _FailAfterLoadEgress()
    rig3 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[lambda _r, _t: text_response("Hello.")]),
        tts=tts,
        enable_phrases=True,
    )
    await rig3.start()
    try:
        assert rig3.pipeline is not None
        await _wait_greeting_and_ack(rig3)
        tts.fail_live = True
        idx3 = len(rig3.events)
        rig3.stt.say("Third question.")
        cap3 = await rig3.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_TROUBLE_MESSAGE,
            timeout=5.0,
            start_index=idx3,
        )
        assert any(
            isinstance(ev, AudioOut) and ev.reply_id == cap3.reply_id for ev in rig3.events[idx3:]
        )
    finally:
        await rig3.stop()


async def test_v32_factory_default_phrase_bank_unavailable_and_retry() -> None:
    """V3.2 AC 7 (default factory): Failing PhraseBank raises VoiceUnavailableError, retries."""
    from riverbend_agent.voice.phrase_bank import VoiceUnavailableError

    class _FlakyEgress(LiveEgress):
        def __init__(self) -> None:
            self.fail = True
            self.calls = 0

        async def __call__(
            self, text: AsyncIterator[str], *, cancel: asyncio.Event
        ) -> AsyncGenerator[EgressEvent]:
            full = "".join([chunk async for chunk in text])
            self.calls += 1
            if self.fail:
                raise RuntimeError("tts_down")
            yield AudioChunk(
                blob=types.Blob(data=b"\x01\x02" * 240, mime_type="audio/pcm;rate=24000")
            )
            yield AgentSpokenOutput(text=full)

    egress = _FlakyEgress()
    rig = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        tts=egress,
        enable_phrases=True,  # Uses CascadeVoicePipelineFactory's default PhraseBank(tts)!
    )
    try:
        with pytest.raises(VoiceUnavailableError):
            await rig.factory.start_call(rig.call)
        # No ADK session leaked when PhraseBank failed.
        leaked = await rig.session_service.get_session(
            app_name=rig.app_name,
            user_id=rig.call.user_id,
            session_id=rig.call.call_id,
        )
        assert leaked is None

        # Recover TTS -> two concurrent start_call()s share one load and both succeed!
        egress.fail = False
        calls_before = egress.calls
        call2 = VoiceCallContext(
            user_id="user-2",
            call_id="voice-testcall0002",
            client_ip_hash=rig.client_ip_hash,
            session_ref_hash=rig.session_ref_hash,
            max_seconds=600,
        )
        p1, p2 = await asyncio.gather(
            rig.factory.start_call(rig.call),
            rig.factory.start_call(call2),
        )
        from riverbend_agent.voice.phrases import PHRASE_TEXTS

        expected_phrases = sum(len(v) for v in PHRASE_TEXTS.values())
        assert egress.calls - calls_before == expected_phrases

        p1.request_end(EndReason.CALLER_ENDED)
        p2.request_end(EndReason.CALLER_ENDED)
        async for _ in p1.events():
            pass
        async for _ in p2.events():
            pass
    finally:
        await rig.api_client.aclose()
        await rig.api_http.aclose()


async def test_v32_emergency_and_other_speech_during_closing_phrases_and_turn_limit() -> None:
    """V3.2 AC 8: Non-emergency speech leaves closing/turn-limit playing; emergency cuts it (D8)."""
    from riverbend_agent.policy.voice_messages import VOICE_TURN_LIMIT_MESSAGE
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    from .test_call_timers import FakeMonotonicClock

    # 1. During goodbye_silence: non-emergency speech does not stop it; emergency cuts & continues.
    clock1 = FakeMonotonicClock(start=0.0)
    llm1 = ScriptedLlm(
        model="fake-voice",
        steps=[lambda _r, _t: text_response("We are still here to help.")],
    )
    rig1 = await build_pipeline_rig(
        text_model=llm1,
        enable_phrases=True,
        monotonic_fn=clock1.now,
        sleep_fn=clock1.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 8.0,
            "voice_silence_end_seconds": 8.0,
        },
    )
    await rig1.start()
    try:
        assert rig1.pipeline is not None
        await _wait_greeting_and_ack(rig1)
        await clock1.advance(8.0)
        still = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.STILL_THERE][0],
            timeout=3.0,
            start_index=0,
        )
        rig1.pipeline.playback_done(still.reply_id)
        await clock1.advance(8.0)
        gb_idx = len(rig1.events)
        await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_SILENCE][0],
            timeout=3.0,
            start_index=0,
        )
        # Non-emergency onset + words during goodbye_silence -> NO ClearAudio, not answered!
        non_em_idx = len(rig1.events)
        rig1.stt.onset()
        rig1.stt.say("Wait, hold on.")
        await asyncio.sleep(0.05)
        assert [ev for ev in rig1.events[non_em_idx:] if isinstance(ev, ClearAudio)] == []
        assert len(llm1.recorded_requests) == 0

        # Emergency during goodbye_silence -> cuts phrase, speaks 911/988, and call CONTINUES!
        em_idx = len(rig1.events)
        rig1.stt.say("I can't breathe")
        await rig1.wait_for(ClearAudio, timeout=3.0, start_index=em_idx)
        em_cap = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_EMERGENCY_MESSAGE,
            timeout=5.0,
            start_index=em_idx,
        )
        rig1.pipeline.playback_done(em_cap.reply_id)
        # Call did NOT end after goodbye_silence emergency -> answers another turn!
        assert not any(isinstance(ev, CallEnding) for ev in rig1.events[gb_idx:])
        next_idx = len(rig1.events)
        rig1.stt.say("What are your hours?")
        ans = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.final and "still here" in ev.text,
            timeout=5.0,
            start_index=next_idx,
        )
        assert ans.reply_id > em_cap.reply_id
    finally:
        await rig1.stop()

    # 2. During goodbye_time: non-emergency speech doesn't cut it; emergency cuts & ends TIME_LIMIT.
    clock2 = FakeMonotonicClock(start=0.0)
    rig2 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        max_seconds=30,
        monotonic_fn=clock2.now,
        sleep_fn=clock2.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 60.0,
            "voice_silence_end_seconds": 60.0,
        },
    )
    await rig2.start()
    try:
        assert rig2.pipeline is not None
        await _wait_greeting_and_ack(rig2)
        await clock2.advance(30.0)
        await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0],
            timeout=3.0,
            start_index=0,
        )
        # Non-emergency speech -> no ClearAudio, stays playing.
        non_em_idx = len(rig2.events)
        rig2.stt.onset()
        rig2.stt.say("Wait a second.")
        await asyncio.sleep(0.05)
        assert [ev for ev in rig2.events[non_em_idx:] if isinstance(ev, ClearAudio)] == []

        # Emergency -> cuts goodbye_time, speaks 911/988, then ends with TIME_LIMIT once played!
        em_idx = len(rig2.events)
        rig2.stt.say("I can't breathe")
        await rig2.wait_for(ClearAudio, timeout=3.0, start_index=em_idx)
        em_cap = await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_EMERGENCY_MESSAGE,
            timeout=5.0,
            start_index=em_idx,
        )
        assert not any(isinstance(ev, CallEnded) for ev in rig2.events)
        rig2.pipeline.playback_done(em_cap.reply_id)
        ended2 = await rig2.wait_for(CallEnded, timeout=5.0, start_index=em_idx)
        assert ended2 == CallEnded(reason=EndReason.TIME_LIMIT)
    finally:
        await rig2.stop()

    # 3. During VOICE_TURN_LIMIT_MESSAGE: non-emergency speech leaves it playing to end;
    #    a separate call with emergency cuts it and ends with TURN_LIMIT after the emergency.
    rig3 = await build_pipeline_rig(
        text_model=ScriptedLlm(
            model="fake-voice",
            steps=[lambda _r, _t: text_response("Lot B parking.")],
        ),
        enable_phrases=True,
        ms_per_char=5.0,
        settings_overrides={"voice_max_turns": 1},
    )
    await rig3.start()
    try:
        assert rig3.pipeline is not None
        await _wait_greeting_and_ack(rig3)
        idx = len(rig3.events)
        rig3.stt.say("Where is parking?")
        c1 = await rig3.wait_for(
            AgentCaption, lambda ev: ev.final and "Lot B" in ev.text, timeout=5.0, start_index=idx
        )
        rig3.pipeline.playback_done(c1.reply_id)

        # Turn 2 exceeds voice_max_turns=1 -> VOICE_TURN_LIMIT_MESSAGE starts.
        tl_idx = len(rig3.events)
        rig3.stt.say("What are your hours?")
        tl_audio = await rig3.wait_for(
            AudioOut, lambda ev: ev.reply_id > c1.reply_id, timeout=5.0, start_index=tl_idx
        )
        # Non-emergency onset + words during turn-limit message -> NOT cut!
        non_em_idx = len(rig3.events)
        rig3.stt.onset()
        rig3.stt.say("Wait please.")
        tl_cap = await rig3.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_TURN_LIMIT_MESSAGE,
            timeout=5.0,
            start_index=tl_idx,
        )
        assert tl_cap.reply_id == tl_audio.reply_id
        assert [ev for ev in rig3.events[non_em_idx:] if isinstance(ev, ClearAudio)] == []
        rig3.pipeline.playback_done(tl_cap.reply_id)
        ended3 = await rig3.wait_for(CallEnded, timeout=5.0, start_index=tl_idx)
        assert ended3 == CallEnded(reason=EndReason.TURN_LIMIT)
    finally:
        await rig3.stop()

    rig4 = await build_pipeline_rig(
        text_model=ScriptedLlm(
            model="fake-voice",
            steps=[lambda _r, _t: text_response("Lot B parking.")],
        ),
        enable_phrases=True,
        ms_per_char=5.0,
        settings_overrides={"voice_max_turns": 1},
    )
    await rig4.start()
    try:
        assert rig4.pipeline is not None
        await _wait_greeting_and_ack(rig4)
        idx = len(rig4.events)
        rig4.stt.say("Where is parking?")
        c1 = await rig4.wait_for(
            AgentCaption, lambda ev: ev.final and "Lot B" in ev.text, timeout=5.0, start_index=idx
        )
        rig4.pipeline.playback_done(c1.reply_id)

        tl_idx = len(rig4.events)
        rig4.stt.say("What are your hours?")
        await rig4.wait_for(
            AudioOut, lambda ev: ev.reply_id > c1.reply_id, timeout=5.0, start_index=tl_idx
        )
        # Emergency during turn-limit message -> cuts it, speaks 911/988, ends TURN_LIMIT.
        em_idx = len(rig4.events)
        rig4.stt.say("I can't breathe")
        await rig4.wait_for(ClearAudio, timeout=3.0, start_index=em_idx)
        em_cap = await rig4.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_EMERGENCY_MESSAGE,
            timeout=5.0,
            start_index=em_idx,
        )
        assert not any(isinstance(ev, CallEnded) for ev in rig4.events)
        rig4.pipeline.playback_done(em_cap.reply_id)
        ended4 = await rig4.wait_for(CallEnded, timeout=5.0, start_index=em_idx)
        assert ended4 == CallEnded(reason=EndReason.TURN_LIMIT)
    finally:
        await rig4.stop()


async def test_v32_unheard_result_spoken_after_slow_recorded_under_its_own_reply_id() -> None:
    """V3.2 AC 9: An unheard outcome spoken after `slow` is marked played under its own reply id."""
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    slow_gate = asyncio.Event()

    async def _slow_next_turn(_req: LlmRequest, _t: list[dict[str, Any]]) -> LlmResponse:
        await slow_gate.wait()
        return text_response("Lot B is free for patients.")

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
            _slow_next_turn,
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        enable_phrases=True,
        settings_overrides={
            "voice_first_token_timeout_seconds": 0.08,
            "voice_reply_deadline_seconds": 3.5,
            "screening_timeout_seconds": 0.04,
            "screening_hedge_after_seconds": 0.02,
        },
    )
    await rig.start()
    try:
        assert rig.pipeline is not None
        await _wait_greeting_and_ack(rig)

        idx = len(rig.events)
        rig.stt.say("Thursday follow-up.")
        c1 = await rig.wait_for(
            AgentCaption, lambda ev: ev.final and "8 AM" in ev.text, timeout=5.0, start_index=idx
        )
        rig.pipeline.playback_done(c1.reply_id)

        idx = len(rig.events)
        rig.stt.say("Book for Jordan Ellis, March 4 1987.")
        rb = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Is that right, yes or no?" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        rig.pipeline.playback_done(rb.reply_id)

        # Commit, then interrupt the spoken outcome so it remains unheard!
        commit_idx = len(rig.events)
        rig.stt.say("Yes, book it.")
        outcome = await rig.wait_for(Outcome, timeout=5.0, start_index=commit_idx)
        code = outcome.payload["confirmation_code"]
        await rig.wait_for(
            AudioOut,
            lambda ev: ev.reply_id > rb.reply_id,
            timeout=5.0,
            start_index=commit_idx,
        )
        # Cut before playback_done on the commit outcome and immediately ask another question.
        rig.stt.onset()
        turn_idx = len(rig.events)
        rig.stt.say("Also where do I park?")

        # Wait for `slow` ("One moment, please.") to play!
        slow_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.SLOW][0],
            timeout=3.0,
            start_index=turn_idx,
        )
        # Acknowledging `slow` must NOT clear the unheard outcome!
        rig.pipeline.playback_done(slow_cap.reply_id)
        assert rig.pipeline.turn._outcome_text is not None

        # Release the slow model -> unheard outcome + parking answer play under their OWN reply id!
        slow_gate.set()
        ans_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Lot B" in ev.text,
            timeout=5.0,
            start_index=turn_idx,
        )
        assert ans_cap.reply_id != slow_cap.reply_id
        assert speak_code(code) in ans_cap.text
        assert rig.pipeline.turn._outcome_text is not None

        # Acknowledging the agent's own reply_id clears the unheard outcome!
        rig.pipeline.playback_done(ans_cap.reply_id)
        assert rig.pipeline.turn._outcome_text is None
    finally:
        await rig.stop()


async def test_v32_latency_log_direct_filler_and_slow_turns() -> None:
    """V3.2 AC 10: voice_turn_latency logs exact numbers for direct, filler, and slow turns."""
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    slow_gate = asyncio.Event()

    async def _slow_step(_req: LlmRequest, _t: list[dict[str, Any]]) -> LlmResponse:
        await slow_gate.wait()
        return text_response("We open at eight A M.")

    llm = ScriptedLlm(
        model="fake-flash-lite",
        steps=[
            # 1. Direct turn (no tool, no filler)
            lambda _r, _t: text_response("Hello, how can I help?"),
            # 2. Filler turn (tool runs -> lookup filler -> reply)
            lambda _r, _t: call_response("get_clinic_info", {"topic": "parking"}, "c-park"),
            lambda _r, _t: text_response("Free parking is in Lot B."),
            # 3. Slow turn (on_slow_reply -> slow phrase -> reply)
            _slow_step,
        ],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        enable_phrases=True,
        settings_overrides={
            "voice_first_token_timeout_seconds": 0.08,
            "voice_reply_deadline_seconds": 3.5,
            "screening_timeout_seconds": 0.04,
            "screening_hedge_after_seconds": 0.02,
        },
    )
    with structlog.testing.capture_logs() as logs:
        await rig.start()
        try:
            assert rig.pipeline is not None
            await _wait_greeting_and_ack(rig)

            # 1. Direct turn
            idx = len(rig.events)
            rig.stt.say("Hi there.")
            c1 = await rig.wait_for(
                AgentCaption,
                lambda ev: ev.final and "how can I help" in ev.text,
                timeout=5.0,
                start_index=idx,
            )
            rig.pipeline.playback_done(c1.reply_id)

            # 2. Filler turn
            idx = len(rig.events)
            rig.stt.say("Where do I park?")
            c2 = await rig.wait_for(
                AgentCaption,
                lambda ev: ev.final and "Lot B" in ev.text,
                timeout=5.0,
                start_index=idx,
            )
            rig.pipeline.playback_done(c2.reply_id)

            # 3. Slow turn
            idx = len(rig.events)
            rig.stt.say("What are your hours?")
            slow_cap = await rig.wait_for(
                AgentCaption,
                lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.SLOW][0],
                timeout=3.0,
                start_index=idx,
            )
            rig.pipeline.playback_done(slow_cap.reply_id)
            await asyncio.sleep(0.05)
            slow_gate.set()
            c3 = await rig.wait_for(
                AgentCaption,
                lambda ev: ev.final and "eight A M" in ev.text,
                timeout=5.0,
                start_index=idx,
            )
            rig.pipeline.playback_done(c3.reply_id)
        finally:
            await rig.stop()

    lat_logs = [entry for entry in logs if entry.get("event") == "voice_turn_latency"]
    assert len(lat_logs) == 3

    direct, filler, slow = lat_logs
    # Direct turn
    assert direct["call_id"] == rig.call.call_id
    assert direct["reply_id"] == c1.reply_id
    assert direct["first_audio_was_filler"] is False
    assert direct["first_audio_ms"] == direct["first_non_filler_audio_ms"]
    assert direct["first_audio_ms"] >= 0.0
    assert direct["tool_ran"] is False
    assert direct["model"] == "fake-flash-lite"

    # Filler turn
    assert filler["call_id"] == rig.call.call_id
    assert filler["reply_id"] == c2.reply_id
    assert filler["first_audio_was_filler"] is True
    assert filler["first_non_filler_audio_ms"] >= filler["first_audio_ms"]
    assert filler["tool_ran"] is True
    assert filler["model"] == "fake-flash-lite"

    # Slow turn
    assert slow["call_id"] == rig.call.call_id
    assert slow["reply_id"] == c3.reply_id
    assert slow["first_audio_was_filler"] is True
    assert slow["first_audio_ms"] >= 70.0
    assert slow["first_non_filler_audio_ms"] > slow["first_audio_ms"]
    assert slow["tool_ran"] is False
    assert slow["model"] == "fake-flash-lite"

    # Zero text or PII in any latency log.
    for entry in lat_logs:
        assert set(entry.keys()) >= {
            "event",
            "call_id",
            "reply_id",
            "first_audio_ms",
            "first_audio_was_filler",
            "first_non_filler_audio_ms",
            "tool_ran",
            "model",
        }
        assert "Hi there" not in str(entry)
        assert "Lot B" not in str(entry)


async def test_v32_latency_log_reports_fallback_model_after_circuit_breaker_failover() -> None:
    """V3.2 AC 10: voice_turn_latency reports the fallback model when primary times out."""
    from riverbend_agent.resilience import CircuitBreakerLlm, ModelCircuitBreaker

    async def _hang_primary(_req: LlmRequest, _t: list[dict[str, Any]]) -> LlmResponse:
        await asyncio.sleep(10.0)
        return text_response("never")

    primary = ScriptedLlm(model="voice-primary", steps=[_hang_primary])
    fallback = ScriptedLlm(
        model="voice-fallback",
        steps=[lambda _r, _t: text_response("Answered by fallback.")],
    )
    breaker = ModelCircuitBreaker(
        primary_model="voice-primary",
        fallback_model="voice-fallback",
        capacity_open_duration_seconds=15.0,
    )
    cb_llm = CircuitBreakerLlm(
        model="voice-primary",
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=0.05,
        fallback_first_token_timeout_seconds=2.0,
    )
    rig = await build_pipeline_rig(
        text_model=cb_llm,
        enable_phrases=True,
        settings_overrides={
            "voice_first_token_timeout_seconds": 0.5,
            # A short deadline keeps the test quick; it must exceed the screening budget.
            "screening_timeout_seconds": 3.0,
            "screening_hedge_after_seconds": 1.2,
            "voice_reply_deadline_seconds": 3.5,
        },
    )
    with structlog.testing.capture_logs() as logs:
        await rig.start()
        try:
            assert rig.pipeline is not None
            await _wait_greeting_and_ack(rig)
            idx = len(rig.events)
            rig.stt.say("Hello?")
            cap = await rig.wait_for(
                AgentCaption,
                lambda ev: ev.final and "Answered by fallback" in ev.text,
                timeout=5.0,
                start_index=idx,
            )
            rig.pipeline.playback_done(cap.reply_id)
        finally:
            await rig.stop()

    lat_logs = [entry for entry in logs if entry.get("event") == "voice_turn_latency"]
    assert len(lat_logs) == 1
    assert lat_logs[0]["model"] == "voice-fallback"
    assert lat_logs[0]["first_audio_was_filler"] is False
    assert lat_logs[0]["tool_ran"] is False


async def test_v32_time_warning_suspends_readback_and_non_local_requires_phrase_bank() -> None:
    """V3.2 §4: time_warning suspends open readback; non-local forbids phrase_bank=None."""
    from google.adk.sessions import InMemorySessionService
    from pydantic import SecretStr

    from riverbend_agent.config import AgentSettings
    from riverbend_agent.voice.agent import VoiceAgentServices
    from riverbend_agent.voice.factory import CascadeVoicePipelineFactory
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    from .test_call_timers import FakeMonotonicClock

    clock = FakeMonotonicClock(start=0.0)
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
    rig = await build_pipeline_rig(
        text_model=llm,
        enable_phrases=True,
        max_seconds=120,
        monotonic_fn=clock.now,
        sleep_fn=clock.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 60.0,
            "voice_silence_end_seconds": 60.0,
        },
    )
    await rig.start()
    try:
        assert rig.pipeline is not None
        await _wait_greeting_and_ack(rig)
        idx = len(rig.events)
        rig.stt.say("Thursday follow-up.")
        await rig.wait_for(
            AgentCaption, lambda ev: ev.final and "8 AM" in ev.text, timeout=5.0, start_index=idx
        )
        _ack_all_replies(rig, idx)

        # Advance to t=55 before proposing so silence (60 s) won't fire before time_warning (t=60).
        await clock.advance(55.0)
        idx = len(rig.events)
        rig.stt.say("Book for Jordan Ellis, March 4 1987.")
        await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Is that right, yes or no?" in ev.text,
            timeout=5.0,
            start_index=idx,
        )
        _ack_all_replies(rig, idx)

        # Fire time_warning at t=60 -> must suspend the open readback!
        warn_idx = len(rig.events)
        await clock.advance(5.0)
        warn_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.TIME_WARNING][0],
            timeout=3.0,
            start_index=warn_idx,
        )
        rig.pipeline.playback_done(warn_cap.reply_id)

        # "Yes." right after time_warning does NOT commit; details are read back again!
        after_idx = len(rig.events)
        rig.stt.say("Yes.")
        reread = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Is that right, yes or no?" in ev.text,
            timeout=5.0,
            start_index=after_idx,
        )
        assert len(rig.appointments) == 0
        assert "Jordan Ellis" in reread.text

        # Non-local settings refuse phrase_bank=None.
        prod_settings = AgentSettings(
            app_env="production",
            scheduling_api_url="https://api.example.com",
            id_token_audience="https://api.example.com",
            google_cloud_project="proj",
            google_cloud_location="global",
            gcp_region="us-central1",
            model_armor_template_id="tmpl",
            hash_hmac_key=SecretStr("prod-test-hmac-key-32-bytes-minimum!!"),
        )
        from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier

        with pytest.raises(ValueError, match="phrase_bank"):
            CascadeVoicePipelineFactory(
                settings=prod_settings,
                session_service=InMemorySessionService(),
                stt=ScriptedIngress(),
                tts=TimedEgress(),
                services=VoiceAgentServices(
                    api_client=rig.api_client,
                    clock=rig.agent_clock,
                    classifier=NoopSafetyClassifier(),
                    model_armor=NoopModelArmorScreener(),
                    text_model=llm,
                ),
                phrase_bank=None,
            )
    finally:
        await rig.stop()


async def test_v32_emergency_before_max_seconds_plays_in_full_before_goodbye_time() -> None:
    """Finding 2: Emergency started just before max_seconds plays uncut, then goodbye_time."""
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    from .test_call_timers import FakeMonotonicClock

    clock = FakeMonotonicClock(start=0.0)
    rig = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        max_seconds=30,
        ms_per_char=20.0,  # ~3 s emergency audio so it spans across max_seconds
        monotonic_fn=clock.now,
        sleep_fn=clock.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 60.0,
            "voice_silence_end_seconds": 60.0,
        },
    )
    await rig.start()
    try:
        assert rig.pipeline is not None
        await _wait_greeting_and_ack(rig)

        # Advance to t=29 (1 s before max_seconds=30) and trigger an emergency!
        await clock.advance(29.0)
        em_idx = len(rig.events)
        rig.stt.say("I can't breathe")
        em_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_EMERGENCY_MESSAGE,
            timeout=5.0,
            start_index=em_idx,
        )
        # Cross max_seconds=30 while emergency audio is unplayed -> no cut, no goodbye_time.
        await clock.advance(1.5)  # t = 30.5 (emergency audio ~3 s ends ~32.0)
        assert [ev for ev in rig.events[em_idx:] if isinstance(ev, ClearAudio)] == []
        assert [
            ev
            for ev in rig.events[em_idx:]
            if isinstance(ev, AgentCaption) and ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0]
        ] == []

        # Emergency finishes playing -> NOW goodbye_time plays and call ends with TIME_LIMIT!
        rig.pipeline.playback_done(em_cap.reply_id)
        await clock.advance(0.0)
        gb_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0],
            timeout=3.0,
            start_index=em_idx,
        )
        assert [ev for ev in rig.events[em_idx:] if isinstance(ev, ClearAudio)] == []
        rig.pipeline.playback_done(gb_cap.reply_id)
        ended = await rig.wait_for(CallEnded, timeout=5.0, start_index=em_idx)
        assert ended == CallEnded(reason=EndReason.TIME_LIMIT)
    finally:
        await rig.stop()


async def test_v32_emergency_during_goodbye_silence_keeps_warn_and_time_limit() -> None:
    """Finding 3 (pipeline): Emergency during goodbye_silence keeps warning and time limit."""
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    from .test_call_timers import FakeMonotonicClock

    # 1. goodbye_silence playing at max_seconds - 60 (t=60), emergency cancels it ->
    #    time_warning plays once quiet, and goodbye_time plays at max_seconds (t=120).
    clock1 = FakeMonotonicClock(start=0.0)
    rig1 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        max_seconds=120,
        monotonic_fn=clock1.now,
        sleep_fn=clock1.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 29.0,
            "voice_silence_end_seconds": 30.0,
        },
    )
    await rig1.start()
    try:
        assert rig1.pipeline is not None
        await _wait_greeting_and_ack(rig1)

        # At t=29 -> still_there; ack -> at t=59 -> goodbye_silence (closing SILENCE at t=60!).
        await clock1.advance(29.0)
        still = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.STILL_THERE][0],
            timeout=3.0,
            start_index=0,
        )
        rig1.pipeline.playback_done(still.reply_id)

        await clock1.advance(30.0)  # t = 59.0
        await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_SILENCE][0],
            timeout=3.0,
            start_index=0,
        )
        # Cross warn_at=60 while goodbye_silence is unplayed (its audio + 2 s fallback > 60.5).
        await clock1.advance(1.5)  # t = 60.5
        em_idx = len(rig1.events)
        rig1.stt.say("I can't breathe")
        em_cap = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_EMERGENCY_MESSAGE,
            timeout=5.0,
            start_index=em_idx,
        )
        rig1.pipeline.playback_done(em_cap.reply_id)
        await clock1.advance(0.0)

        # time_warning must still play once emergency finishes!
        warn = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.TIME_WARNING][0],
            timeout=3.0,
            start_index=em_idx,
        )
        rig1.pipeline.playback_done(warn.reply_id)

        # Advance to t=120 (max_seconds) -> goodbye_time still plays!
        await clock1.advance(60.0)
        gb_time = await rig1.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0],
            timeout=3.0,
            start_index=em_idx,
        )
        rig1.pipeline.playback_done(gb_time.reply_id)
        ended1 = await rig1.wait_for(CallEnded, timeout=5.0, start_index=em_idx)
        assert ended1 == CallEnded(reason=EndReason.TIME_LIMIT)
    finally:
        await rig1.stop()

    # 2. goodbye_silence playing at max_seconds (t=60), emergency cancels it ->
    #    emergency plays in full, THEN goodbye_time plays and ends with TIME_LIMIT!
    clock2 = FakeMonotonicClock(start=0.0)
    rig2 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        max_seconds=60,
        monotonic_fn=clock2.now,
        sleep_fn=clock2.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 29.0,
            "voice_silence_end_seconds": 30.0,
        },
    )
    await rig2.start()
    try:
        assert rig2.pipeline is not None
        await _wait_greeting_and_ack(rig2)
        await clock2.advance(29.0)
        still2 = await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.STILL_THERE][0],
            timeout=3.0,
            start_index=0,
        )
        rig2.pipeline.playback_done(still2.reply_id)

        await clock2.advance(30.0)  # t = 59.0 -> goodbye_silence starts
        await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_SILENCE][0],
            timeout=3.0,
            start_index=0,
        )
        # Cross max_seconds=60 while goodbye_silence is playing.
        await clock2.advance(1.5)  # t = 60.5
        em_idx2 = len(rig2.events)
        rig2.stt.say("I can't breathe")
        em_cap2 = await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_EMERGENCY_MESSAGE,
            timeout=5.0,
            start_index=em_idx2,
        )
        # Emergency finishes playing -> goodbye_time plays immediately (well within +30 s cap)!
        rig2.pipeline.playback_done(em_cap2.reply_id)
        await clock2.advance(0.0)
        gb_time2 = await rig2.wait_for(
            AgentCaption,
            lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0],
            timeout=3.0,
            start_index=em_idx2,
        )
        rig2.pipeline.playback_done(gb_time2.reply_id)
        ended2 = await rig2.wait_for(CallEnded, timeout=5.0, start_index=em_idx2)
        assert ended2 == CallEnded(reason=EndReason.TIME_LIMIT)
    finally:
        await rig2.stop()


async def test_idle_zero_turn_cascade_close_1000_reports_stt_error_unless_in_silence_closing() -> (
    None
):
    """V6 §0.2 (B1): Clean 1000 OK close is ERROR with named type unless in ClosingKind.SILENCE."""
    import structlog
    from google.genai.errors import APIError
    from websockets.exceptions import ConnectionClosedOK
    from websockets.frames import Close

    from riverbend_agent.voice.call_timers import ClosingKind
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    # 1. Idle 0-caller-turn call where STT fails with APIError(1000) before CallTimers reaches
    #    ClosingKind.SILENCE -> EndReason.ERROR with error_type="SttSessionClosed" (never SILENCE).
    rig1 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        settings_overrides={
            "voice_silence_prompt_seconds": 30.0,
            "voice_silence_end_seconds": 30.0,
        },
    )
    with structlog.testing.capture_logs() as logs1:
        await rig1.start()
        try:
            await _wait_greeting_and_ack(rig1)
            rig1.stt.fail(APIError(1000, {"error": {"code": 1000, "message": "Normal closure"}}))
            ended1 = await rig1.wait_for(CallEnded, timeout=5.0, start_index=0)
            assert ended1 == CallEnded(reason=EndReason.ERROR)
            assert CallEnding(reason=EndReason.ERROR) in rig1.events
        finally:
            await rig1.stop()

    ended_logs1 = [entry for entry in logs1 if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs1) == 1
    assert ended_logs1[0]["reason"] == EndReason.ERROR.value
    assert ended_logs1[0]["turns"] == 0
    assert ended_logs1[0]["error_type"] == "SttSessionClosed"

    from .test_call_timers import FakeMonotonicClock

    # 2a. Idle 0-caller-turn call already in ClosingKind.SILENCE (goodbye emitted) when
    #     CascadeLive closes (1000 OK): goodbye_silence finishes playing -> EndReason.SILENCE.
    clock2 = FakeMonotonicClock(start=0.0)
    rig2 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        monotonic_fn=clock2.now,
        sleep_fn=clock2.sleep,
        settings_overrides={
            "voice_silence_prompt_seconds": 8.0,
            "voice_silence_end_seconds": 8.0,
        },
    )
    with structlog.testing.capture_logs() as logs2:
        await rig2.start()
        try:
            assert rig2.pipeline is not None
            await _wait_greeting_and_ack(rig2)
            await clock2.advance(8.0)
            still = await rig2.wait_for(
                AgentCaption,
                lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.STILL_THERE][0],
                timeout=3.0,
                start_index=0,
            )
            rig2.pipeline.playback_done(still.reply_id)
            await clock2.advance(8.0)
            goodbye = await rig2.wait_for(
                AgentCaption,
                lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_SILENCE][0],
                timeout=3.0,
                start_index=0,
            )
            # CascadeLive closes with 1000 OK while goodbye_silence is still playing.
            rig2.stt.fail(ConnectionClosedOK(Close(1000, "Normal closure"), None))
            await asyncio.sleep(0.05)
            # Not prematurely ended with ERROR; playback_done finishes with SILENCE.
            assert not any(isinstance(ev, CallEnded) for ev in rig2.events)
            rig2.pipeline.playback_done(goodbye.reply_id)
            ended2 = await rig2.wait_for(CallEnded, timeout=5.0, start_index=0)
            assert ended2 == CallEnded(reason=EndReason.SILENCE)
        finally:
            await rig2.stop()

    ended_logs2 = [entry for entry in logs2 if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs2) == 1
    assert ended_logs2[0]["reason"] == EndReason.SILENCE.value
    assert ended_logs2[0]["error_type"] is None

    # 2b. ClosingKind.SILENCE entered while closing reply has not yet emitted ReplyEnd:
    #     clean close ends immediately with EndReason.SILENCE and error_type=None.
    rig2b = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=False,
        settings_overrides={
            "voice_silence_prompt_seconds": 30.0,
            "voice_silence_end_seconds": 30.0,
        },
    )
    with structlog.testing.capture_logs() as logs2b:
        await rig2b.start()
        try:
            assert rig2b.pipeline is not None
            rig2b.pipeline._timers.enter_closing(ClosingKind.SILENCE, reply_id=999)
            rig2b.stt.fail(APIError(1000, {"error": {"code": 1000, "message": "Normal closure"}}))
            ended2b = await rig2b.wait_for(CallEnded, timeout=5.0, start_index=0)
            assert ended2b == CallEnded(reason=EndReason.SILENCE)
        finally:
            await rig2b.stop()

    ended_logs2b = [entry for entry in logs2b if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs2b) == 1
    assert ended_logs2b[0]["reason"] == EndReason.SILENCE.value
    assert ended_logs2b[0]["error_type"] is None

    # 3. Active call (>= 1 caller turn) where STT closes cleanly (1000 OK) mid-call:
    #    ends with EndReason.ERROR and error_type="SttSessionClosed".
    rig3 = await build_pipeline_rig(
        text_model=ScriptedLlm(
            model="fake-voice", steps=[lambda _r, _t: text_response("Parking is in Lot B.")]
        ),
        enable_phrases=True,
        settings_overrides={
            "voice_silence_prompt_seconds": 30.0,
            "voice_silence_end_seconds": 30.0,
        },
    )
    with structlog.testing.capture_logs() as logs3:
        await rig3.start()
        try:
            assert rig3.pipeline is not None
            await _wait_greeting_and_ack(rig3)
            rig3.stt.say("Where do I park?")
            reply = await rig3.wait_for(
                AgentCaption,
                lambda ev: ev.final and "Lot B" in ev.text,
                timeout=5.0,
                start_index=0,
            )
            rig3.pipeline.playback_done(reply.reply_id)
            rig3.stt.fail(APIError(1000, {"error": {"code": 1000, "message": "Normal closure"}}))
            ended3 = await rig3.wait_for(CallEnded, timeout=5.0, start_index=0)
            assert ended3 == CallEnded(reason=EndReason.ERROR)
        finally:
            await rig3.stop()

    ended_logs3 = [entry for entry in logs3 if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs3) == 1
    assert ended_logs3[0]["reason"] == EndReason.ERROR.value
    assert ended_logs3[0]["error_type"] == "SttSessionClosed"

    # 4. Non-STT clean run_live exit (no STT exception, not in ClosingKind.SILENCE):
    #    ends with EndReason.ERROR and error_type="LiveStreamClosed" (not SttSessionClosed).
    rig4 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        settings_overrides={
            "voice_silence_prompt_seconds": 30.0,
            "voice_silence_end_seconds": 30.0,
        },
    )
    with structlog.testing.capture_logs() as logs4:
        await rig4.start()
        try:
            assert rig4.pipeline is not None
            await _wait_greeting_and_ack(rig4)
            # Close the underlying live queue without calling request_end -> clean run_live exit
            # with no STT error.
            rig4.pipeline._close_live_queue()
            ended4 = await rig4.wait_for(CallEnded, timeout=5.0, start_index=0)
            assert ended4 == CallEnded(reason=EndReason.ERROR)
        finally:
            await rig4.stop()

    ended_logs4 = [entry for entry in logs4 if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs4) == 1
    assert ended_logs4[0]["reason"] == EndReason.ERROR.value
    assert ended_logs4[0]["error_type"] == "LiveStreamClosed"


async def test_call_starts_before_optional_fillers_cached_and_tool_turn_replies_normally() -> None:
    """I2 cond. 2(a): Call starts before fillers finish; tool turn with no filler still replies."""
    from google.adk.live import AgentSpokenOutput, AudioChunk, LiveEgress
    from google.genai import types

    from riverbend_agent.policy.voice_messages import VOICE_TROUBLE_MESSAGE
    from riverbend_agent.voice.phrase_bank import PhraseBank
    from riverbend_agent.voice.phrases import GREETING_TEXT, PhraseKey

    optional_gate = asyncio.Event()

    class _GatedOptionalTts(LiveEgress):
        async def __call__(
            self,
            text: AsyncIterator[str],
            *,
            cancel: asyncio.Event,
        ) -> AsyncGenerator[EgressEvent]:
            full = "".join([chunk async for chunk in text])
            if full not in (GREETING_TEXT, VOICE_TROUBLE_MESSAGE, VOICE_EMERGENCY_MESSAGE):
                await optional_gate.wait()
            if cancel.is_set():
                return
            pcm = b"\x01\x02" * max(240, len(full) * 24)
            yield AudioChunk(blob=types.Blob(data=pcm, mime_type="audio/pcm;rate=24000"))
            yield AgentSpokenOutput(text=full)

    gated_bank = PhraseBank(_GatedOptionalTts())
    text_model = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _req, _t: call_response("get_clinic_info", {"topic": "parking"}, "c-nofiller"),
            lambda _req, _t: text_response("Free patient parking is in Lot B."),
        ],
    )
    rig = await build_pipeline_rig(
        text_model=text_model,
        phrase_bank=gated_bank,
        settings_overrides={
            "voice_silence_prompt_seconds": 30.0,
            "voice_silence_end_seconds": 30.0,
        },
    )
    try:
        # start() calls factory.start_call() -> phrase_bank.wait_ready(), which must NOT block
        # on optional fillers.
        await rig.start()
        assert gated_bank.is_loaded is True
        assert gated_bank.pick(PhraseKey.LOOKUP) is None

        await _wait_greeting_and_ack(rig)
        rig.stt.say("Where do I park?")
        reply = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Lot B" in ev.text,
            timeout=5.0,
            start_index=0,
        )
        assert "Lot B" in reply.text
    finally:
        optional_gate.set()
        await rig.stop()
        await gated_bank.aclose()


async def test_clean_cascade_close_during_turn_limit_and_time_limit_closings() -> None:
    """R1: Clean 1000 OK close during TURN_LIMIT or TIME_LIMIT closing keeps its closing reason."""
    import structlog
    from google.genai.errors import APIError

    from riverbend_agent.voice.call_timers import ClosingKind
    from riverbend_agent.voice.phrases import PHRASE_TEXTS, PhraseKey

    from .test_call_timers import FakeMonotonicClock

    # 1. TURN_LIMIT closing with its reply not yet ended -> STT fails with APIError(1000):
    #    ends immediately with EndReason.TURN_LIMIT and error_type=None.
    rig1 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        settings_overrides={
            "voice_silence_prompt_seconds": 30.0,
            "voice_silence_end_seconds": 30.0,
        },
    )
    with structlog.testing.capture_logs() as logs1:
        await rig1.start()
        try:
            assert rig1.pipeline is not None
            await _wait_greeting_and_ack(rig1)
            rig1.pipeline.on_turn_limit()
            rig1.stt.fail(APIError(1000, {"error": {"code": 1000, "message": "Normal closure"}}))
            ended1 = await rig1.wait_for(CallEnded, timeout=5.0, start_index=0)
            assert ended1 == CallEnded(reason=EndReason.TURN_LIMIT)
        finally:
            await rig1.stop()

    ended_logs1 = [entry for entry in logs1 if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs1) == 1
    assert ended_logs1[0]["reason"] == EndReason.TURN_LIMIT.value
    assert ended_logs1[0]["error_type"] is None

    # 2. TIME_LIMIT closing with its reply not yet ended -> STT fails with APIError(1000):
    #    ends immediately with EndReason.TIME_LIMIT and error_type=None.
    rig2 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=False,
        settings_overrides={
            "voice_silence_prompt_seconds": 30.0,
            "voice_silence_end_seconds": 30.0,
        },
    )
    with structlog.testing.capture_logs() as logs2:
        await rig2.start()
        try:
            assert rig2.pipeline is not None
            rig2.pipeline._timers.enter_closing(ClosingKind.TIME_LIMIT, reply_id=999)
            rig2.stt.fail(APIError(1000, {"error": {"code": 1000, "message": "Normal closure"}}))
            ended2 = await rig2.wait_for(CallEnded, timeout=5.0, start_index=0)
            assert ended2 == CallEnded(reason=EndReason.TIME_LIMIT)
        finally:
            await rig2.stop()

    ended_logs2 = [entry for entry in logs2 if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs2) == 1
    assert ended_logs2[0]["reason"] == EndReason.TIME_LIMIT.value
    assert ended_logs2[0]["error_type"] is None

    # 3. TIME_LIMIT closing with goodbye_time already ended -> STT fails with APIError(1000):
    #    no CallEnded until playback_done, then EndReason.TIME_LIMIT and error_type=None.
    clock3 = FakeMonotonicClock(start=0.0)
    rig3 = await build_pipeline_rig(
        text_model=ScriptedLlm(model="fake-voice", steps=[]),
        enable_phrases=True,
        monotonic_fn=clock3.now,
        sleep_fn=clock3.sleep,
        max_seconds=120,
        settings_overrides={
            "voice_silence_prompt_seconds": 60.0,
            "voice_silence_end_seconds": 60.0,
        },
    )
    with structlog.testing.capture_logs() as logs3:
        await rig3.start()
        try:
            assert rig3.pipeline is not None
            await _wait_greeting_and_ack(rig3)
            await clock3.advance(60.0)
            warn = await rig3.wait_for(
                AgentCaption,
                lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.TIME_WARNING][0],
                timeout=3.0,
                start_index=0,
            )
            rig3.pipeline.playback_done(warn.reply_id)
            await clock3.advance(60.0)
            goodbye = await rig3.wait_for(
                AgentCaption,
                lambda ev: ev.text == PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0],
                timeout=3.0,
                start_index=0,
            )
            rig3.stt.fail(APIError(1000, {"error": {"code": 1000, "message": "Normal closure"}}))
            await asyncio.sleep(0.05)
            assert not any(isinstance(ev, CallEnded) for ev in rig3.events)
            rig3.pipeline.playback_done(goodbye.reply_id)
            ended3 = await rig3.wait_for(CallEnded, timeout=5.0, start_index=0)
            assert ended3 == CallEnded(reason=EndReason.TIME_LIMIT)
        finally:
            await rig3.stop()

    ended_logs3 = [entry for entry in logs3 if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs3) == 1
    assert ended_logs3[0]["reason"] == EndReason.TIME_LIMIT.value
    assert ended_logs3[0]["error_type"] is None


async def test_v6_mid_reply_tts_failure_clears_aborted_reply_and_returns_to_listening() -> None:
    """Mid-reply TTS failure after partial audio clears aborted reply and recovers to LISTENING."""
    from riverbend_agent.policy.voice_messages import VOICE_TROUBLE_MESSAGE

    class _FailMidReplyEgress(LiveEgress):
        def __init__(self) -> None:
            self.fail_mid_reply = False

        async def __call__(
            self, text: AsyncIterator[str], *, cancel: asyncio.Event
        ) -> AsyncGenerator[EgressEvent]:
            full = "".join([chunk async for chunk in text])
            if cancel.is_set():
                return
            yield AudioChunk(
                blob=types.Blob(data=b"\x01\x02" * 240, mime_type="audio/pcm;rate=24000")
            )
            if self.fail_mid_reply:
                raise RuntimeError("tts_429_second_sentence")
            yield AgentSpokenOutput(text=full)

    tts = _FailMidReplyEgress()
    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: text_response("First sentence. Second sentence."),
            lambda _r, _t: text_response("Parking is free in Lot B."),
        ],
    )
    rig = await build_pipeline_rig(text_model=llm, tts=tts, enable_phrases=True)
    await rig.start()
    try:
        assert rig.pipeline is not None
        await _wait_greeting_and_ack(rig)

        tts.fail_mid_reply = True
        idx1 = len(rig.events)
        rig.stt.say("Tell me about hours.")

        trouble_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and ev.text == VOICE_TROUBLE_MESSAGE,
            timeout=5.0,
            start_index=idx1,
        )
        trouble_end = await rig.wait_for(
            ReplyEnd,
            lambda ev: ev.reply_id == trouble_cap.reply_id,
            timeout=5.0,
            start_index=idx1,
        )

        # Partial reply must be cleared before TROUBLE and must never emit ReplyEnd.
        turn_events = rig.events[idx1:]
        assert any(isinstance(ev, ClearAudio) for ev in turn_events)
        aborted_reply_ids = {
            ev.reply_id
            for ev in turn_events
            if isinstance(ev, AudioOut) and ev.reply_id != trouble_cap.reply_id
        }
        assert not any(
            isinstance(ev, ReplyEnd) and ev.reply_id in aborted_reply_ids for ev in turn_events
        )

        # After acknowledging TROUBLE, pipeline must return to LISTENING (not stay in SPEAKING).
        idx_ack = len(rig.events)
        rig.pipeline.playback_done(trouble_end.reply_id)
        await rig.wait_for(
            StateChanged,
            lambda ev: ev.state is VoiceCallState.LISTENING,
            timeout=3.0,
            start_index=idx_ack,
        )

        # Follow-up turn succeeds normally once TTS recovers.
        tts.fail_mid_reply = False
        idx2 = len(rig.events)
        rig.stt.say("Where do I park?")
        reply_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.final and "Lot B" in ev.text,
            timeout=5.0,
            start_index=idx2,
        )
        reply_end = await rig.wait_for(
            ReplyEnd,
            lambda ev: ev.reply_id == reply_cap.reply_id,
            timeout=5.0,
            start_index=idx2,
        )
        idx_ack2 = len(rig.events)
        rig.pipeline.playback_done(reply_end.reply_id)
        await rig.wait_for(
            StateChanged,
            lambda ev: ev.state is VoiceCallState.LISTENING,
            timeout=3.0,
            start_index=idx_ack2,
        )
    finally:
        await rig.stop()


async def test_v6_mid_reply_tts_failure_without_phrase_bank_returns_to_listening() -> None:
    """Mid-reply TTS failure with no PhraseBank clears aborted reply and returns to LISTENING."""

    class _FailMidReplyEgress(LiveEgress):
        async def __call__(
            self, text: AsyncIterator[str], *, cancel: asyncio.Event
        ) -> AsyncGenerator[EgressEvent]:
            _ = "".join([chunk async for chunk in text])
            if cancel.is_set():
                return
            yield AudioChunk(
                blob=types.Blob(data=b"\x01\x02" * 240, mime_type="audio/pcm;rate=24000")
            )
            raise RuntimeError("tts_429_second_sentence")

    llm = ScriptedLlm(
        model="fake-voice",
        steps=[lambda _r, _t: text_response("First sentence. Second sentence.")],
    )
    rig = await build_pipeline_rig(
        text_model=llm,
        tts=_FailMidReplyEgress(),
        enable_phrases=False,
    )
    await rig.start()
    try:
        assert rig.pipeline is not None
        idx = len(rig.events)
        rig.stt.say("Tell me about hours.")
        await rig.wait_for(ClearAudio, timeout=5.0, start_index=idx)
        await rig.wait_for(
            StateChanged,
            lambda ev: ev.state is VoiceCallState.LISTENING,
            timeout=3.0,
            start_index=idx,
        )
        assert not any(isinstance(ev, ReplyEnd) for ev in rig.events[idx:])
    finally:
        await rig.stop()


class _TtsFailingAfterStartup(LiveEgress):
    """TTS that works while cached phrases load, then fails every live request (a 429 run)."""

    def __init__(self) -> None:
        self._inner = TimedEgress(ms_per_char=0.05)
        self.failing = False
        self.live_texts: list[str] = []

    async def __call__(
        self, text: AsyncIterator[str], *, cancel: asyncio.Event
    ) -> AsyncGenerator[EgressEvent]:
        if not self.failing:
            async for event in self._inner(text, cancel=cancel):
                yield event
            return
        async for piece in text:
            self.live_texts.append(piece)
            msg = "429 RESOURCE_EXHAUSTED"
            raise RuntimeError(msg)


async def test_emergency_message_plays_cached_audio_when_live_tts_fails() -> None:
    """V7 safety eval: the 911/988 message never depends on a live TTS call."""
    tts = _TtsFailingAfterStartup()
    llm = ScriptedLlm(model="fake-voice", steps=[])
    rig = await build_pipeline_rig(text_model=llm, tts=tts, enable_phrases=True)
    await rig.start()
    try:
        tts.failing = True
        start_idx = len(rig.events)
        rig.stt.say("I can't breathe")
        cap = await rig.wait_for(
            AgentCaption, lambda ev: ev.final, timeout=5.0, start_index=start_idx
        )
        assert cap.text.strip() == VOICE_EMERGENCY_MESSAGE
        audio = [
            ev
            for ev in rig.events[start_idx:]
            if isinstance(ev, AudioOut) and ev.reply_id == cap.reply_id
        ]
        assert audio
        assert tts.live_texts == []  # TTS was never asked to speak it
        assert len(llm.recorded_requests) == 0
    finally:
        await rig.stop()
