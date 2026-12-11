"""Unit tests for HeldTurnIngress: holding, barge-in passthrough, emergencies, and cleanup."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import pytest
from google.adk.live import (
    IngressEvent,
    PartialTranscript,
    UserSpeechStarted,
    UserTurnFinished,
)
from google.genai import types

from riverbend_agent.policy.screening import (
    ClassifierDecision,
    NoopModelArmorScreener,
    NoopSafetyClassifier,
)
from riverbend_agent.policy.voice_turns import ReadbackKind, ReadbackStatus, VoiceTurnState
from riverbend_agent.voice.held_turns import HeldTurnIngress
from riverbend_agent.voice.screening import VoiceTurnScreener

from .fakes import ConfigurableClassifier, ScriptedIngress


@dataclass
class _StubCallbacks:
    speaking: bool = False
    speech_started_count: int = 0
    partial_count: int = 0
    turn_finished_count: int = 0
    turn_released_count: int = 0
    held_emergency_count: int = 0
    audio_consumed_bytes: int = 0
    events_order: list[str] = field(default_factory=list)

    def caller_is_speaking(self) -> bool:
        return self.speaking

    def on_speech_started(self) -> None:
        self.speaking = True
        self.speech_started_count += 1
        self.events_order.append("speech_started")

    def on_partial_transcript(self) -> None:
        self.partial_count += 1
        self.events_order.append("partial")

    def on_turn_finished(self) -> None:
        self.speaking = False
        self.turn_finished_count += 1
        self.events_order.append("turn_finished")

    def on_turn_released(self) -> None:
        self.turn_released_count += 1
        self.events_order.append("turn_released")

    def on_held_emergency(self) -> None:
        self.held_emergency_count += 1
        self.events_order.append("held_emergency")

    def on_audio_consumed(self, byte_count: int) -> None:
        self.audio_consumed_bytes += byte_count


_STREAM_DONE = object()


class _StreamPump:
    """Drives HeldTurnIngress.__call__ into a queue without cancelling the generator on waits."""

    def __init__(self, ingress: HeldTurnIngress) -> None:
        self._ingress = ingress
        self._stop_audio = asyncio.Event()
        self._queue: asyncio.Queue[object] = asyncio.Queue()
        self._task: asyncio.Task[None] = asyncio.create_task(self._run())

    async def _audio(self) -> AsyncIterator[types.Blob]:
        yield types.Blob(data=b"\x01\x02" * 16, mime_type="audio/pcm;rate=16000")
        await self._stop_audio.wait()

    async def _run(self) -> None:
        try:
            async for ev in self._ingress(self._audio()):
                self._queue.put_nowait(ev)
            self._queue.put_nowait(_STREAM_DONE)
        except Exception as exc:
            self._queue.put_nowait(exc)

    async def next_event(self, *, timeout: float = 2.0) -> IngressEvent:
        async with asyncio.timeout(timeout):
            item = await self._queue.get()
        if isinstance(item, Exception):
            raise item
        assert isinstance(item, (UserSpeechStarted, PartialTranscript, UserTurnFinished))
        return item

    async def stop(self) -> None:
        self._stop_audio.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        await self._ingress.aclose()


async def test_open_ingress_passes_events_and_tracks_consumed_audio() -> None:
    inner = ScriptedIngress()
    turn = VoiceTurnState()
    screener = VoiceTurnScreener(
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        budget_seconds=1.0,
    )
    cb = _StubCallbacks()
    ingress = HeldTurnIngress(inner, turn=turn, screener=screener, callbacks=cb, call_id="c1")
    pump = _StreamPump(ingress)

    try:
        inner.onset()
        assert isinstance(await pump.next_event(), UserSpeechStarted)
        assert cb.speech_started_count == 1

        inner.partial("mornings")
        ev = await pump.next_event()
        assert isinstance(ev, PartialTranscript)
        assert ev.text == "mornings"

        inner.say("mornings please")
        ev = await pump.next_event()
        assert isinstance(ev, UserTurnFinished)
        assert ev.text == "mornings please"
        assert cb.turn_released_count == 1
        assert cb.audio_consumed_bytes == 32
    finally:
        inner.close()
        await pump.stop()
        await screener.aclose()


async def test_held_turns_pass_onsets_immediately_join_multiple_and_suspend_readback() -> None:
    inner = ScriptedIngress()
    turn = VoiceTurnState()
    turn.offer_readback(ReadbackKind.ACTION, "pa-1", "Book Tuesday at 10 AM.", reply_id=1)
    turn.mark_played(1)
    screener = VoiceTurnScreener(
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        budget_seconds=1.0,
    )
    cb = _StubCallbacks()
    ingress = HeldTurnIngress(inner, turn=turn, screener=screener, callbacks=cb, call_id="c2")
    pump = _StreamPump(ingress)

    try:
        ingress.hold()
        inner.onset()
        assert isinstance(await pump.next_event(), UserSpeechStarted)
        inner.partial("yes")
        assert isinstance(await pump.next_event(), PartialTranscript)
        inner.say("yes")
        inner.say("mornings if possible")
        await asyncio.sleep(0.05)

        assert ingress.has_waiting_turns()
        # Still held: nothing released yet.
        with pytest.raises(TimeoutError):
            await pump.next_event(timeout=0.05)

        # Open while caller is speaking -> still waits until caller stops.
        cb.speaking = True
        ingress.open()
        with pytest.raises(TimeoutError):
            await pump.next_event(timeout=0.05)

        # Caller finishes another phrase -> all waiting + new phrase released as ONE event.
        inner.say("with Dr Ortiz")
        ev = await pump.next_event()
        assert isinstance(ev, UserTurnFinished)
        assert ev.text == "yes mornings if possible with Dr Ortiz"
        assert not ingress.has_waiting_turns()

        # Readback was suspended before releasing held words, so "yes" cannot confirm it.
        turn.begin_turn("yes", is_new=True)
        assert turn.readback_status(ReadbackKind.ACTION, "pa-1") is ReadbackStatus.NOT_HEARD
    finally:
        inner.close()
        await pump.stop()
        await screener.aclose()


async def test_held_emergency_interrupts_immediately_even_while_holding_and_speaking() -> None:
    inner = ScriptedIngress()
    turn = VoiceTurnState()
    classifier_gate = asyncio.Event()
    classifier = ConfigurableClassifier(
        by_substring={
            "chest pain": ClassifierDecision(is_active_emergency=True, is_medical_advice=False)
        },
        gate=classifier_gate,
    )
    screener = VoiceTurnScreener(
        classifier=classifier,
        model_armor=NoopModelArmorScreener(),
        budget_seconds=1.0,
    )
    cb = _StubCallbacks()
    ingress = HeldTurnIngress(inner, turn=turn, screener=screener, callbacks=cb, call_id="c3")
    pump = _StreamPump(ingress)

    try:
        ingress.hold()
        inner.say("I have chest pain")
        await asyncio.wait_for(classifier.started.wait(), timeout=2.0)
        # Caller starts speaking again while classifier is still running.
        cb.speaking = True
        classifier_gate.set()

        ev1 = await pump.next_event()
        ev2 = await pump.next_event()
        assert isinstance(ev1, UserSpeechStarted)
        assert isinstance(ev2, UserTurnFinished)
        assert ev2.text == "I have chest pain"
        assert cb.held_emergency_count == 1
        # Synthetic UserSpeechStarted must NOT trigger on_speech_started callback.
        assert cb.speech_started_count == 0
        assert not ingress.has_waiting_turns()

        # Gate calling screener.screen with the same text gets cached result (1 classifier call).
        cached = await screener.screen("I have chest pain")
        assert cached.action.value == "short_circuit_emergency"
        assert len(classifier.calls) == 1
    finally:
        inner.close()
        await pump.stop()
        await screener.aclose()


async def test_stt_error_propagates_and_leaves_no_tasks() -> None:
    inner = ScriptedIngress()
    turn = VoiceTurnState()
    screener = VoiceTurnScreener(
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        budget_seconds=1.0,
    )
    cb = _StubCallbacks()
    ingress = HeldTurnIngress(inner, turn=turn, screener=screener, callbacks=cb, call_id="c4")
    before_tasks = set(asyncio.all_tasks())
    pump = _StreamPump(ingress)

    try:
        inner.fail(RuntimeError("stt_connection_lost"))
        with pytest.raises(RuntimeError, match="stt_connection_lost"):
            await pump.next_event()
    finally:
        await pump.stop()
        await screener.aclose()

    await asyncio.sleep(0.02)
    leaked = set(asyncio.all_tasks()) - before_tasks
    assert leaked == set()
