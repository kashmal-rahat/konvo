"""Deterministic fake-clock unit tests for CallTimers (V3.2 ACs 3, 5, 8)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from riverbend_agent.voice.call_timers import CallTimers, ClosingKind
from riverbend_agent.voice.events import EndReason


class FakeMonotonicClock:
    """Deterministic fake monotonic clock driving CallTimers sleeps in zero wall time."""

    def __init__(self, start: float = 100.0) -> None:
        self._now = start
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []

    def now(self) -> float:
        return self._now

    async def sleep(self, delay: float) -> None:
        if delay <= 0:
            await asyncio.sleep(0)
            return
        target = self._now + delay
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((target, fut))
        try:
            await fut
        finally:
            self._waiters = [(t, f) for t, f in self._waiters if f is not fut]

    async def _settle(self) -> None:
        for _ in range(6):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        await self._settle()
        end = self._now + seconds
        while True:
            ready = [item for item in self._waiters if not item[1].done() and item[0] <= end]
            if not ready:
                break
            next_t = min(t for t, _ in ready)
            self._now = max(self._now, next_t)
            for t, fut in list(self._waiters):
                if not fut.done() and t <= self._now:
                    fut.set_result(None)
            await self._settle()
        self._now = max(self._now, end)
        await self._settle()


@dataclass
class _FakeTimerHost:
    tool_running: bool = False
    write_running: bool = False
    reply_in_flight: bool = False
    caller_speaking: bool = False
    unplayed_audio: bool = False
    playback_end_at: float = 0.0
    events: list[tuple[str, float]] = field(default_factory=list)
    ended_reasons: list[EndReason] = field(default_factory=list)
    clock: FakeMonotonicClock = field(default_factory=FakeMonotonicClock)
    timers: CallTimers | None = None

    def is_tool_running(self) -> bool:
        return self.tool_running

    def is_write_running(self) -> bool:
        return self.write_running

    def is_reply_in_flight(self) -> bool:
        return self.reply_in_flight

    def is_caller_speaking(self) -> bool:
        return self.caller_speaking

    def has_unplayed_audio(self) -> bool:
        return self.unplayed_audio

    def estimated_playback_end_at(self) -> float:
        return self.playback_end_at

    def on_silence_prompt(self) -> None:
        self.events.append(("still_there", self.clock.now()))
        self.unplayed_audio = True
        self.playback_end_at = self.clock.now() + 1.0

    def on_silence_goodbye(self) -> None:
        self.events.append(("goodbye_silence", self.clock.now()))
        self.unplayed_audio = True
        self.playback_end_at = self.clock.now() + 2.0
        assert self.timers is not None
        self.timers.enter_closing(
            ClosingKind.SILENCE,
            reply_id=99,
            audio_end_at=self.playback_end_at,
        )

    def on_time_warning(self) -> None:
        self.events.append(("time_warning", self.clock.now()))

    def on_time_limit_wait(self) -> None:
        self.events.append(("wait_for_write", self.clock.now()))

    def on_time_limit_goodbye(self) -> None:
        self.events.append(("goodbye_time", self.clock.now()))
        self.unplayed_audio = True
        self.playback_end_at = self.clock.now() + 2.0
        assert self.timers is not None
        self.timers.enter_closing(
            ClosingKind.TIME_LIMIT,
            reply_id=100,
            audio_end_at=self.playback_end_at,
        )

    def on_closing_complete(self, reason: EndReason) -> None:
        self.events.append((f"closing_complete:{reason.value}", self.clock.now()))
        self.ended_reasons.append(reason)

    def on_hard_time_limit(self) -> None:
        self.events.append(("hard_time_limit", self.clock.now()))
        self.ended_reasons.append(EndReason.TIME_LIMIT)


async def test_silence_prompt_then_goodbye_and_blocked_conditions() -> None:
    """AC 3: Silence does not fire during tool/thinking/playback/speaking; fires at 8 s then 8 s."""
    clock = FakeMonotonicClock(start=0.0)
    host = _FakeTimerHost(clock=clock, tool_running=True)
    timers = CallTimers(
        callbacks=host,
        max_seconds=600,
        silence_prompt_seconds=8.0,
        silence_end_seconds=8.0,
        monotonic_fn=clock.now,
        sleep_fn=clock.sleep,
    )
    host.timers = timers
    timers.start()
    try:
        # Tool running for 20 s -> no silence prompt.
        await clock.advance(20.0)
        assert host.events == []

        # Reply in flight for 20 s -> no silence prompt.
        host.tool_running = False
        host.reply_in_flight = True
        timers.on_state_changed()
        await clock.advance(20.0)
        assert host.events == []

        # Caller speaking for 20 s -> no silence prompt.
        host.reply_in_flight = False
        host.caller_speaking = True
        timers.on_state_changed()
        await clock.advance(20.0)
        assert host.events == []

        # Audio playing (ends at +5 s) -> no prompt before audio finishes.
        host.caller_speaking = False
        host.unplayed_audio = True
        host.playback_end_at = clock.now() + 5.0
        timers.on_state_changed()
        await clock.advance(5.0)
        assert host.events == []

        # Playback reported done at t=65 -> still_there after 8 s (t=73).
        host.unplayed_audio = False
        timers.on_state_changed()
        await clock.advance(7.5)
        assert host.events == []
        await clock.advance(0.5)
        assert host.events == [("still_there", 73.0)]

        # Widget reports still_there played at t=74 -> goodbye_silence at t=82.
        await clock.advance(1.0)
        host.unplayed_audio = False
        timers.on_state_changed()
        await clock.advance(7.5)
        assert len(host.events) == 1
        await clock.advance(0.5)
        assert host.events[-1] == ("goodbye_silence", 82.0)

        # Widget reports goodbye_silence played -> immediately ends with SILENCE.
        host.unplayed_audio = False
        timers.on_closing_reply_played(99)
        assert host.ended_reasons == [EndReason.SILENCE]
    finally:
        await timers.stop()


async def test_silence_fallback_when_playback_done_missing_and_onset_reset() -> None:
    """AC 3: Missing playback_done counts audio done 2 s after audio end; onset resets stage."""
    clock = FakeMonotonicClock(start=0.0)
    host = _FakeTimerHost(clock=clock, unplayed_audio=True, playback_end_at=3.0)
    timers = CallTimers(
        callbacks=host,
        max_seconds=600,
        silence_prompt_seconds=8.0,
        silence_end_seconds=8.0,
        monotonic_fn=clock.now,
        sleep_fn=clock.sleep,
    )
    host.timers = timers
    timers.start()
    try:
        # Audio ends at t=3, fallback at t=5, prompt at t=13.
        await clock.advance(12.5)
        assert host.events == []
        await clock.advance(0.5)
        assert host.events == [("still_there", 13.0)]

        # Wordless onset resets silence back to stage 0!
        host.unplayed_audio = False
        host.caller_speaking = True
        timers.on_speech_onset()
        await clock.advance(2.5)
        host.caller_speaking = False
        timers.on_state_changed()

        # After 8 s from t=15.5 (t=23.5), still_there plays AGAIN (not goodbye_silence).
        await clock.advance(8.0)
        assert host.events[-1] == ("still_there", 23.5)

        # No playback_done for still_there (ends at 24.5, fallback at 26.5) -> goodbye at 34.5.
        await clock.advance(11.0)
        assert host.events[-1] == ("goodbye_silence", 34.5)

        # Missing playback_done for goodbye_silence (ends 36.5, fallback 38.5) -> SILENCE.
        await clock.advance(4.0)
        assert host.ended_reasons == [EndReason.SILENCE]
    finally:
        await timers.stop()


async def test_time_warning_skipped_under_120s_and_deferred_while_speaking() -> None:
    """AC 5: Warning is skipped for calls < 120 s; for >= 120 s it waits until nobody speaks."""
    # 1. Under 120 s: skipped, goes straight to goodbye_time at max_seconds.
    clock1 = FakeMonotonicClock(start=0.0)
    host1 = _FakeTimerHost(clock=clock1)
    timers1 = CallTimers(
        callbacks=host1,
        max_seconds=119,
        silence_prompt_seconds=300.0,
        silence_end_seconds=300.0,
        monotonic_fn=clock1.now,
        sleep_fn=clock1.sleep,
    )
    host1.timers = timers1
    timers1.start()
    try:
        await clock1.advance(118.5)
        assert host1.events == []
        await clock1.advance(0.5)
        assert host1.events == [("goodbye_time", 119.0)]
    finally:
        await timers1.stop()

    # 2. 180 s call: warning due at 120 s, caller is speaking until 125 s -> plays at 125 s.
    clock2 = FakeMonotonicClock(start=0.0)
    host2 = _FakeTimerHost(clock=clock2)
    timers2 = CallTimers(
        callbacks=host2,
        max_seconds=180,
        silence_prompt_seconds=300.0,
        silence_end_seconds=300.0,
        monotonic_fn=clock2.now,
        sleep_fn=clock2.sleep,
    )
    host2.timers = timers2
    timers2.start()
    try:
        await clock2.advance(119.0)
        host2.caller_speaking = True
        timers2.on_state_changed()
        await clock2.advance(6.0)  # t = 125.0
        assert host2.events == []
        host2.caller_speaking = False
        timers2.on_state_changed()
        await clock2.advance(0.0)
        assert host2.events == [("time_warning", 125.0)]
    finally:
        await timers2.stop()


async def test_time_limit_waits_for_write_and_result_with_30s_hard_ceiling() -> None:
    """AC 5: At max_seconds, waits for running write + spoken result; hard cap at +30 s."""
    # 1. Write finishes and result plays within 30 s -> goodbye_time then TIME_LIMIT.
    clock = FakeMonotonicClock(start=0.0)
    host = _FakeTimerHost(clock=clock)
    timers = CallTimers(
        callbacks=host,
        max_seconds=120,
        silence_prompt_seconds=300.0,
        silence_end_seconds=300.0,
        monotonic_fn=clock.now,
        sleep_fn=clock.sleep,
    )
    host.timers = timers
    timers.start()
    try:
        await clock.advance(60.0)
        assert host.events == [("time_warning", 60.0)]

        # Start write at t=118.
        await clock.advance(58.0)
        host.tool_running = True
        host.write_running = True
        timers.on_state_changed()

        # Cross max_seconds=120 -> enters wait_for_write, does NOT say goodbye_time yet.
        await clock.advance(2.0)
        assert host.events[-1] == ("wait_for_write", 120.0)
        assert timers.is_time_limit_waiting_for_write

        # Write completes at t=124 -> spoken result plays until t=127.
        await clock.advance(4.0)
        host.tool_running = False
        host.write_running = False
        host.unplayed_audio = True
        host.playback_end_at = 127.0
        timers.on_state_changed()
        await clock.advance(3.0)
        assert all(ev[0] != "goodbye_time" for ev in host.events)

        # Result playback_done at t=127 -> goodbye_time plays immediately.
        host.unplayed_audio = False
        timers.on_state_changed()
        await clock.advance(0.0)
        assert host.events[-1] == ("goodbye_time", 127.0)
        timers.on_closing_reply_played(100)
        assert host.ended_reasons == [EndReason.TIME_LIMIT]
    finally:
        await timers.stop()

    # 2. Write stuck beyond +30 s -> hard cap forces TIME_LIMIT at t=150.
    clock2 = FakeMonotonicClock(start=0.0)
    host2 = _FakeTimerHost(clock=clock2)
    timers2 = CallTimers(
        callbacks=host2,
        max_seconds=120,
        silence_prompt_seconds=300.0,
        silence_end_seconds=300.0,
        monotonic_fn=clock2.now,
        sleep_fn=clock2.sleep,
    )
    host2.timers = timers2
    timers2.start()
    try:
        await clock2.advance(119.0)
        host2.tool_running = True
        host2.write_running = True
        timers2.on_state_changed()
        await clock2.advance(30.5)  # t = 149.5
        assert host2.ended_reasons == []
        await clock2.advance(0.5)  # t = 150.0 (120 + 30)
        assert host2.ended_reasons == [EndReason.TIME_LIMIT]
    finally:
        await timers2.stop()


async def test_closing_emergency_continues_after_silence_but_ends_after_time_or_turn_limit() -> (
    None
):
    """AC 8: Emergency during goodbye_silence continues; during time/turn limit ends after."""
    clock = FakeMonotonicClock(start=0.0)
    host = _FakeTimerHost(clock=clock)
    timers = CallTimers(
        callbacks=host,
        max_seconds=600,
        silence_prompt_seconds=8.0,
        silence_end_seconds=8.0,
        monotonic_fn=clock.now,
        sleep_fn=clock.sleep,
    )
    host.timers = timers
    timers.start()
    try:
        # Enter silence closing, then emergency cancels closing and call continues!
        timers.enter_closing(ClosingKind.SILENCE, reply_id=10, audio_end_at=2.0)
        kind_before: ClosingKind | None = timers.closing_kind
        assert kind_before is ClosingKind.SILENCE
        prev = timers.on_closing_emergency()
        assert prev is ClosingKind.SILENCE
        kind_after_em: ClosingKind | None = timers.closing_kind
        assert kind_after_em is None
        await clock.advance(5.0)
        assert host.ended_reasons == []

        # Enter turn-limit closing, emergency cuts it, then ending fires once emergency plays!
        timers.enter_closing(ClosingKind.TURN_LIMIT, reply_id=20, audio_end_at=clock.now() + 2.0)
        prev2 = timers.on_closing_emergency()
        assert prev2 is ClosingKind.TURN_LIMIT
        kind_turn: ClosingKind | None = timers.closing_kind
        assert kind_turn is ClosingKind.TURN_LIMIT
        # Old reply_id=20 playback_done is ignored!
        timers.on_closing_reply_played(20)
        assert host.ended_reasons == []
        # Emergency reply (reply_id=21) ends and plays -> ends with TURN_LIMIT.
        timers.enter_closing(ClosingKind.TURN_LIMIT, reply_id=21, audio_end_at=clock.now() + 2.0)
        timers.on_closing_reply_played(21)
        assert host.ended_reasons == [EndReason.TURN_LIMIT]
    finally:
        await timers.stop()


async def test_time_limit_waits_for_unplayed_reply_or_fallback_within_hard_cap() -> None:
    """Finding 2: At max_seconds with unplayed audio, goodbye_time waits for played or fallback."""
    # 1. Waits for playback_done.
    clock1 = FakeMonotonicClock(start=0.0)
    host1 = _FakeTimerHost(clock=clock1)
    timers1 = CallTimers(
        callbacks=host1,
        max_seconds=60,
        silence_prompt_seconds=300.0,
        silence_end_seconds=300.0,
        monotonic_fn=clock1.now,
        sleep_fn=clock1.sleep,
    )
    host1.timers = timers1
    timers1.start()
    try:
        await clock1.advance(59.0)
        host1.unplayed_audio = True
        host1.playback_end_at = 64.0
        timers1.on_state_changed()

        await clock1.advance(1.0)  # t = 60.0 (max_seconds)
        assert all(ev[0] != "goodbye_time" for ev in host1.events)

        await clock1.advance(3.0)  # t = 63.0 -> still playing
        assert all(ev[0] != "goodbye_time" for ev in host1.events)

        host1.unplayed_audio = False
        timers1.on_state_changed()
        await clock1.advance(0.0)
        assert host1.events[-1] == ("goodbye_time", 63.0)
    finally:
        await timers1.stop()

    # 2. Missing playback_done -> waits until audio_end + 2 s fallback.
    clock2 = FakeMonotonicClock(start=0.0)
    host2 = _FakeTimerHost(clock=clock2)
    timers2 = CallTimers(
        callbacks=host2,
        max_seconds=60,
        silence_prompt_seconds=300.0,
        silence_end_seconds=300.0,
        monotonic_fn=clock2.now,
        sleep_fn=clock2.sleep,
    )
    host2.timers = timers2
    timers2.start()
    try:
        await clock2.advance(59.0)
        host2.unplayed_audio = True
        host2.playback_end_at = 63.0
        timers2.on_state_changed()

        await clock2.advance(5.5)  # t = 64.5 (fallback at 65.0)
        assert all(ev[0] != "goodbye_time" for ev in host2.events)
        await clock2.advance(0.5)  # t = 65.0
        assert host2.events[-1] == ("goodbye_time", 65.0)
    finally:
        await timers2.stop()

    # 3. Audio/reply stuck beyond +30 s -> hard cap forces TIME_LIMIT at t = 90.0.
    clock3 = FakeMonotonicClock(start=0.0)
    host3 = _FakeTimerHost(clock=clock3)
    timers3 = CallTimers(
        callbacks=host3,
        max_seconds=60,
        silence_prompt_seconds=300.0,
        silence_end_seconds=300.0,
        monotonic_fn=clock3.now,
        sleep_fn=clock3.sleep,
    )
    host3.timers = timers3
    timers3.start()
    try:
        await clock3.advance(59.0)
        host3.reply_in_flight = True
        timers3.on_state_changed()
        await clock3.advance(30.5)  # t = 89.5
        assert host3.ended_reasons == []
        await clock3.advance(0.5)  # t = 90.0 (60 + 30)
        assert host3.ended_reasons == [EndReason.TIME_LIMIT]
    finally:
        await timers3.stop()


async def test_silence_closing_cancelled_by_emergency_keeps_warning_and_time_limit_alive() -> None:
    """Finding 3: Emergency cancelling goodbye_silence at warn or max_seconds keeps time loop."""
    # 1. goodbye_silence playing at max_seconds - 60 (t=60), emergency cancels it ->
    #    time_warning plays once quiet, and goodbye_time plays at max_seconds (t=120).
    clock1 = FakeMonotonicClock(start=0.0)
    host1 = _FakeTimerHost(clock=clock1)
    timers1 = CallTimers(
        callbacks=host1,
        max_seconds=120,
        silence_prompt_seconds=300.0,
        silence_end_seconds=300.0,
        monotonic_fn=clock1.now,
        sleep_fn=clock1.sleep,
    )
    host1.timers = timers1
    timers1.start()
    try:
        await clock1.advance(58.0)
        host1.on_silence_goodbye()  # enters ClosingKind.SILENCE, audio ends at 60.0
        await clock1.advance(2.5)  # t = 60.5 (past warn_at=60, before 62.0 fallback)
        assert all(ev[0] != "time_warning" for ev in host1.events)

        # Emergency cancels goodbye_silence and plays until t=63.0.
        host1.reply_in_flight = True
        host1.unplayed_audio = True
        host1.playback_end_at = 63.0
        assert timers1.on_closing_emergency() is ClosingKind.SILENCE
        await clock1.advance(2.5)  # t = 63.0
        assert all(ev[0] != "time_warning" for ev in host1.events)

        # Emergency finishes playing -> time_warning plays once quiet!
        host1.reply_in_flight = False
        host1.unplayed_audio = False
        timers1.on_state_changed()
        await clock1.advance(0.0)
        assert host1.events[-1] == ("time_warning", 63.0)

        # Advance to max_seconds=120 -> goodbye_time still fires!
        await clock1.advance(57.0)
        assert host1.events[-1] == ("goodbye_time", 120.0)
    finally:
        await timers1.stop()

    # 2. goodbye_silence playing at max_seconds (t=60), emergency cancels it ->
    #    goodbye_time plays after the emergency finishes, within the 30 s cap.
    clock2 = FakeMonotonicClock(start=0.0)
    host2 = _FakeTimerHost(clock=clock2)
    timers2 = CallTimers(
        callbacks=host2,
        max_seconds=60,
        silence_prompt_seconds=300.0,
        silence_end_seconds=300.0,
        monotonic_fn=clock2.now,
        sleep_fn=clock2.sleep,
    )
    host2.timers = timers2
    timers2.start()
    try:
        await clock2.advance(59.0)
        host2.on_silence_goodbye()  # ClosingKind.SILENCE, ends 61.0 (fallback 63.0)
        await clock2.advance(1.5)  # t = 60.5 (past max_seconds=60)
        assert all(ev[0] != "goodbye_time" for ev in host2.events)

        # Emergency cancels goodbye_silence and plays until t=64.0.
        host2.reply_in_flight = True
        host2.unplayed_audio = True
        host2.playback_end_at = 64.0
        assert timers2.on_closing_emergency() is ClosingKind.SILENCE
        await clock2.advance(3.5)  # t = 64.0
        assert all(ev[0] != "goodbye_time" for ev in host2.events)

        # Emergency finishes -> goodbye_time plays immediately (well within +30 s cap).
        host2.reply_in_flight = False
        host2.unplayed_audio = False
        timers2.on_state_changed()
        await clock2.advance(0.0)
        assert host2.events[-1] == ("goodbye_time", 64.0)
        timers2.on_closing_reply_played(100)
        assert host2.ended_reasons == [EndReason.TIME_LIMIT]
    finally:
        await timers2.stop()
