"""Unit tests for phrases.py and PhraseBank loading, partial failures, and concurrency (AC 7)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator

import pytest
from google.adk.live import AgentSpokenOutput, AudioChunk, EgressEvent, LiveEgress
from google.genai import types

from riverbend_agent.policy.voice_messages import VOICE_EMERGENCY_MESSAGE, VOICE_TROUBLE_MESSAGE
from riverbend_agent.voice.phrase_bank import (
    DEFAULT_PHRASE_CONCURRENCY,
    PhraseBank,
    VoiceUnavailableError,
)
from riverbend_agent.voice.phrases import (
    GREETING_TEXT,
    PHRASE_TEXTS,
    PhraseKey,
    filler_key_for_tool,
)


class _ConfigurablePhraseEgress(LiveEgress):
    """Fake LiveEgress for testing PhraseBank concurrency, partial failures, skipped sentences."""

    def __init__(
        self,
        *,
        fail_texts: set[str] | None = None,
        drop_last_sentence_texts: set[str] | None = None,
        hang_texts: set[str] | None = None,
        fail_all: bool = False,
        gate: asyncio.Event | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self.fail_texts: set[str] = set(fail_texts or ())
        self.drop_last_sentence_texts: set[str] = set(drop_last_sentence_texts or ())
        self.hang_texts: set[str] = set(hang_texts or ())
        self.fail_all: bool = fail_all
        self.gate = gate
        self.delay_seconds = delay_seconds

        self.calls: list[str] = []
        self.in_flight: int = 0
        self.max_in_flight: int = 0
        self.cancel_events: dict[str, asyncio.Event] = {}
        self.closed_texts: list[str] = []

    async def __call__(
        self,
        text: AsyncIterator[str],
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent]:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        full = ""
        try:
            full = "".join([chunk async for chunk in text])
            self.calls.append(full)
            self.cancel_events[full] = cancel
            if full in self.hang_texts:
                await asyncio.Event().wait()
            if self.gate is not None:
                await self.gate.wait()
            if self.delay_seconds > 0:
                await asyncio.sleep(self.delay_seconds)
            if cancel.is_set():
                return
            if self.fail_all or full in self.fail_texts:
                raise RuntimeError(f"tts_failed:{full[:16]}")
            if full in self.drop_last_sentence_texts:
                # Mimic GeminiTTS skipping a sentence that returned no audio without raising.
                first_sentence = full.split(".")[0] + "."
                yield AudioChunk(
                    blob=types.Blob(data=b"\x01\x02" * 240, mime_type="audio/pcm;rate=24000")
                )
                yield AgentSpokenOutput(text=first_sentence)
                return
            pcm = b"\x01\x02" * max(240, len(full) * 24)
            yield AudioChunk(blob=types.Blob(data=pcm, mime_type="audio/pcm;rate=24000"))
            yield AgentSpokenOutput(text=full)
        finally:
            if full:
                self.closed_texts.append(full)
            self.in_flight -= 1


def test_phrases_wording_and_tool_filler_mapping() -> None:
    """All fixed phrase wordings and tool-to-filler mappings match V3.2 §1-§2 and README D3."""
    assert GREETING_TEXT == (
        "Hi, this is Riverbend's automated scheduling assistant. "
        "I can book, change or cancel a visit, or answer insurance questions. How can I help?"
    )
    assert PHRASE_TEXTS[PhraseKey.GREETING] == (GREETING_TEXT,)
    assert PHRASE_TEXTS[PhraseKey.LOOKUP] == (
        "Let me check that.",
        "One moment while I look.",
        "Let me take a look.",
    )
    assert PHRASE_TEXTS[PhraseKey.INSURANCE] == (
        "Let me check that plan.",
        "I'll look that up.",
        "Checking our insurance list.",
    )
    assert PHRASE_TEXTS[PhraseKey.WRITE] == (
        "Okay, I'll do that now.",
        "One moment while I save that.",
        "Working on that now.",
    )
    assert PHRASE_TEXTS[PhraseKey.SLOW] == ("One moment, please.",)
    assert PHRASE_TEXTS[PhraseKey.STILL_THERE] == ("Are you still there?",)
    assert PHRASE_TEXTS[PhraseKey.GOODBYE_SILENCE] == (
        "I'll end the call now. You can call again or type in the chat. Goodbye.",
    )
    assert PHRASE_TEXTS[PhraseKey.TIME_WARNING] == ("We have about one minute left on this call.",)
    assert PHRASE_TEXTS[PhraseKey.GOODBYE_TIME] == (
        "We've reached the time limit. Please type in the chat to continue. Goodbye.",
    )
    assert PHRASE_TEXTS[PhraseKey.TROUBLE] == (VOICE_TROUBLE_MESSAGE,)

    for tool_name in (
        "find_available_slots",
        "verify_patient",
        "get_clinic_info",
        "list_appointment_types",
    ):
        assert filler_key_for_tool(tool_name) is PhraseKey.LOOKUP
    assert filler_key_for_tool("check_insurance") is PhraseKey.INSURANCE
    assert filler_key_for_tool("commit_pending_action") is PhraseKey.WRITE
    for no_filler in (
        "propose_booking",
        "propose_reschedule",
        "propose_cancellation",
        "propose_confirmation",
        "propose_replacement",
        "request_staff_handoff",
    ):
        assert filler_key_for_tool(no_filler) is None


async def test_phrase_bank_loads_all_once_with_bounded_concurrency() -> None:
    """AC 7: Two calls waiting at once trigger a single load with at most 4 concurrent requests."""
    gate = asyncio.Event()
    egress = _ConfigurablePhraseEgress(gate=gate, delay_seconds=0.01)
    bank = PhraseBank(egress)

    t1 = asyncio.create_task(bank.wait_ready(timeout_seconds=5.0))
    t2 = asyncio.create_task(bank.wait_ready(timeout_seconds=5.0))
    await asyncio.sleep(0.02)
    gate.set()
    await asyncio.gather(t1, t2)
    await bank.wait_all_loaded(timeout_seconds=5.0)

    expected_total = sum(len(variants) for variants in PHRASE_TEXTS.values())
    assert len(egress.calls) == expected_total
    assert egress.max_in_flight <= DEFAULT_PHRASE_CONCURRENCY
    assert bank.is_loaded

    # Subsequent calls reuse cached audio with zero extra TTS requests.
    await bank.wait_ready(timeout_seconds=1.0)
    assert len(egress.calls) == expected_total

    greeting = bank.get(PhraseKey.GREETING)
    assert greeting is not None
    assert greeting.text == GREETING_TEXT
    assert len(greeting.pcm) > 0
    assert greeting.duration_seconds > 0

    # Pick never repeats the immediately preceding text when multiple variants exist.
    last_text: str | None = None
    for _ in range(25):
        picked = bank.pick(PhraseKey.LOOKUP, exclude_text=last_text)
        assert picked is not None
        assert picked.text != last_text
        last_text = picked.text

    await bank.aclose()


async def test_phrase_bank_partial_failure_keeps_other_phrases_and_skips_missing() -> None:
    """AC 7: Non-required phrase failure is skipped while the call can proceed."""
    missing_lookup = PHRASE_TEXTS[PhraseKey.LOOKUP][0]
    missing_still_there = PHRASE_TEXTS[PhraseKey.STILL_THERE][0]
    egress = _ConfigurablePhraseEgress(fail_texts={missing_lookup, missing_still_there})
    bank = PhraseBank(egress)

    await bank.wait_ready(timeout_seconds=5.0)
    assert bank.is_loaded
    assert bank.get(PhraseKey.GREETING) is not None
    assert bank.get(PhraseKey.TROUBLE) is not None
    assert bank.get(PhraseKey.STILL_THERE) is None

    seen_lookup = {
        picked.text for _ in range(15) if (picked := bank.pick(PhraseKey.LOOKUP)) is not None
    }
    assert missing_lookup not in seen_lookup
    assert seen_lookup <= set(PHRASE_TEXTS[PhraseKey.LOOKUP][1:])
    await bank.aclose()


async def test_phrase_bank_rejects_phrase_with_missing_sentence() -> None:
    """AC 7: A phrase whose TTS output skips a sentence is rejected (not kept)."""
    goodbye = PHRASE_TEXTS[PhraseKey.GOODBYE_SILENCE][0]
    egress = _ConfigurablePhraseEgress(drop_last_sentence_texts={goodbye})
    bank = PhraseBank(egress)

    await bank.wait_ready(timeout_seconds=5.0)
    assert bank.is_loaded
    assert bank.get(PhraseKey.GOODBYE_SILENCE) is None

    # Dropping a sentence in a required phrase (greeting or trouble) raises VoiceUnavailableError.
    egress_bad_greeting = _ConfigurablePhraseEgress(drop_last_sentence_texts={GREETING_TEXT})
    bank_bad = PhraseBank(egress_bad_greeting)
    with pytest.raises(VoiceUnavailableError):
        await bank_bad.wait_ready(timeout_seconds=5.0)
    assert not bank_bad.is_loaded

    await bank.aclose()
    await bank_bad.aclose()


async def test_phrase_bank_missing_required_phrase_fails_and_retries_on_next_call() -> None:
    """AC 7: Total failure or missing greeting/trouble fails, then the next call retries."""
    egress = _ConfigurablePhraseEgress(fail_all=True)
    bank = PhraseBank(egress)

    with pytest.raises(VoiceUnavailableError):
        await bank.wait_ready(timeout_seconds=5.0)
    assert not bank.is_loaded

    # Missing trouble alone also fails.
    egress.fail_all = False
    egress.fail_texts = {VOICE_TROUBLE_MESSAGE}
    with pytest.raises(VoiceUnavailableError):
        await bank.wait_ready(timeout_seconds=5.0)
    assert bank.is_loaded is False

    # Next call retries and succeeds once TTS recovers.
    egress.fail_texts.clear()
    await bank.wait_ready(timeout_seconds=5.0)
    assert bool(bank.is_loaded) is True
    assert bank.get(PhraseKey.GREETING) is not None
    assert bank.get(PhraseKey.TROUBLE) is not None
    await bank.aclose()


async def test_phrase_bank_slow_load_survives_wait_timeout_without_restarting() -> None:
    """Finding 1(a): wait_ready timeout does not cancel slow load; later call reuses single load."""
    gate = asyncio.Event()
    egress = _ConfigurablePhraseEgress(gate=gate)
    bank = PhraseBank(egress, synthesis_timeout_seconds=2.0)

    bank.start_loading()
    with pytest.raises(VoiceUnavailableError):
        await bank.wait_ready(timeout_seconds=0.04)
    assert bank.is_loaded is False

    # Calling start_loading again while load is still running must not start a second load.
    bank.start_loading()
    gate.set()
    await bank.wait_ready(timeout_seconds=5.0)
    await bank.wait_all_loaded(timeout_seconds=5.0)
    assert bool(bank.is_loaded) is True

    expected_total = sum(len(variants) for variants in PHRASE_TEXTS.values())
    assert len(egress.calls) == expected_total
    await bank.aclose()


async def test_phrase_bank_hung_greeting_times_out_per_phrase_and_retries() -> None:
    """Finding 1(b): Hung greeting hits per-phrase timeout, closes stream, fails, then retries."""
    import structlog

    egress = _ConfigurablePhraseEgress(hang_texts={GREETING_TEXT})
    bank = PhraseBank(egress, synthesis_timeout_seconds=0.05)

    with structlog.testing.capture_logs() as logs, pytest.raises(VoiceUnavailableError):
        await bank.wait_ready(timeout_seconds=5.0)
    assert bank.is_loaded is False
    assert egress.cancel_events[GREETING_TEXT].is_set()
    assert GREETING_TEXT in egress.closed_texts

    timeout_logs = [
        entry
        for entry in logs
        if entry.get("event") == "voice_phrase_synthesis_failed"
        and entry.get("phrase_key") == PhraseKey.GREETING.value
    ]
    assert len(timeout_logs) == 1
    assert timeout_logs[0]["error_type"] == "TimeoutError"
    assert GREETING_TEXT not in str(timeout_logs[0])

    # Recover greeting and verify next call retries and succeeds.
    egress.hang_texts.clear()
    await bank.wait_ready(timeout_seconds=5.0)
    assert bool(bank.is_loaded) is True
    assert bank.get(PhraseKey.GREETING) is not None
    await bank.aclose()


async def test_phrase_bank_hung_filler_skipped_while_bank_loads() -> None:
    """Finding 1(c): Hung optional filler times out and is skipped; bank still loads."""
    hung_filler = PHRASE_TEXTS[PhraseKey.LOOKUP][0]
    egress = _ConfigurablePhraseEgress(hang_texts={hung_filler})
    bank = PhraseBank(egress, synthesis_timeout_seconds=0.05)

    await bank.wait_ready(timeout_seconds=5.0)
    await bank.wait_all_loaded(timeout_seconds=5.0)
    assert bank.is_loaded is True
    assert egress.cancel_events[hung_filler].is_set()
    assert hung_filler in egress.closed_texts
    assert bank.get(PhraseKey.GREETING) is not None
    assert bank.get(PhraseKey.TROUBLE) is not None
    picked_texts = {
        picked.text for _ in range(15) if (picked := bank.pick(PhraseKey.LOOKUP)) is not None
    }
    assert hung_filler not in picked_texts
    assert picked_texts <= set(PHRASE_TEXTS[PhraseKey.LOOKUP][1:])
    await bank.aclose()


async def test_phrase_bank_retries_429_with_backoff_and_succeeds() -> None:
    """V6 §0.1: 429 RESOURCE_EXHAUSTED retries with backoff and loads all phrases cleanly."""
    import structlog
    from google.genai.errors import APIError

    failures_left: dict[str, int] = {
        GREETING_TEXT: 2,
        VOICE_TROUBLE_MESSAGE: 1,
        PHRASE_TEXTS[PhraseKey.LOOKUP][0]: 1,
    }
    now = 100.0
    recorded_sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        nonlocal now
        recorded_sleeps.append(delay)
        now += delay
        await asyncio.sleep(0)

    class _RateLimitedEgress(LiveEgress):
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def __call__(
            self,
            text: AsyncIterator[str],
            *,
            cancel: asyncio.Event,
        ) -> AsyncGenerator[EgressEvent]:
            full = "".join([chunk async for chunk in text])
            self.calls.append(full)
            if cancel.is_set():
                return
            remaining = failures_left.get(full, 0)
            if remaining > 0:
                failures_left[full] = remaining - 1
                raise APIError(
                    429,
                    {
                        "error": {
                            "code": 429,
                            "message": "Resource exhausted",
                            "status": "RESOURCE_EXHAUSTED",
                        }
                    },
                )
            pcm = b"\x01\x02" * max(240, len(full) * 24)
            yield AudioChunk(blob=types.Blob(data=pcm, mime_type="audio/pcm;rate=24000"))
            yield AgentSpokenOutput(text=full)

    egress = _RateLimitedEgress()
    bank = PhraseBank(
        egress,
        rate_limit_retry_delays=(1.5, 3.0, 6.0),
        monotonic_fn=lambda: now,
        sleep_fn=_fake_sleep,
    )

    with structlog.testing.capture_logs() as logs:
        await bank.wait_ready(timeout_seconds=5.0)
        await bank.wait_all_loaded(timeout_seconds=5.0)

    assert bank.is_loaded is True
    assert bank.get(PhraseKey.GREETING) is not None
    assert bank.get(PhraseKey.TROUBLE) is not None
    assert recorded_sleeps
    assert any(delay >= 1.5 for delay in recorded_sleeps)
    expected_total = sum(len(variants) for variants in PHRASE_TEXTS.values())
    assert len(egress.calls) == expected_total + 4

    rate_limit_logs = [e for e in logs if e.get("event") == "voice_phrase_synthesis_rate_limited"]
    assert len(rate_limit_logs) == 4
    for entry in rate_limit_logs:
        assert GREETING_TEXT not in str(entry)
        assert VOICE_TROUBLE_MESSAGE not in str(entry)

    synth_logs = [e for e in logs if e.get("event") == "voice_phrase_synthesized"]
    assert len(synth_logs) == expected_total
    assert all(isinstance(e.get("duration_ms"), (int, float)) for e in synth_logs)

    loaded_logs = [e for e in logs if e.get("event") == "voice_phrase_bank_loaded"]
    assert len(loaded_logs) == 1
    assert isinstance(loaded_logs[0].get("duration_ms"), (int, float))
    await bank.aclose()


async def test_phrase_bank_paces_requests_by_min_interval() -> None:
    """V6 §0.1: min_interval_seconds spaces TTS starts across workers to stay within RPM quota."""
    now = 0.0
    start_times: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        nonlocal now
        now += delay
        await asyncio.sleep(0)

    class _RecordingEgress(LiveEgress):
        async def __call__(
            self,
            text: AsyncIterator[str],
            *,
            cancel: asyncio.Event,
        ) -> AsyncGenerator[EgressEvent]:
            start_times.append(now)
            full = "".join([chunk async for chunk in text])
            if cancel.is_set():
                return
            pcm = b"\x01\x02" * max(240, len(full) * 24)
            yield AudioChunk(blob=types.Blob(data=pcm, mime_type="audio/pcm;rate=24000"))
            yield AgentSpokenOutput(text=full)

    bank = PhraseBank(
        _RecordingEgress(),
        min_interval_seconds=4.0,
        monotonic_fn=lambda: now,
        sleep_fn=_fake_sleep,
    )
    await bank.wait_ready(timeout_seconds=5.0)
    await bank.wait_all_loaded(timeout_seconds=5.0)
    assert bank.is_loaded is True

    expected_total = sum(len(variants) for variants in PHRASE_TEXTS.values())
    assert len(start_times) == expected_total
    import itertools

    for prev, curr in itertools.pairwise(start_times):
        assert curr - prev >= 4.0 - 1e-9
    await bank.aclose()


async def test_phrase_bank_retains_succeeded_phrases_across_retries() -> None:
    """V6 §0.1: Succeeded phrases are kept across load retries (never re-synthesized)."""
    from google.genai.errors import APIError

    fail_trouble_with_429 = True
    calls: list[str] = []

    async def _fast_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    class _RetainingCheckEgress(LiveEgress):
        async def __call__(
            self,
            text: AsyncIterator[str],
            *,
            cancel: asyncio.Event,
        ) -> AsyncGenerator[EgressEvent]:
            full = "".join([chunk async for chunk in text])
            calls.append(full)
            if cancel.is_set():
                return
            if fail_trouble_with_429 and full == VOICE_TROUBLE_MESSAGE:
                raise APIError(
                    429,
                    {
                        "error": {
                            "code": 429,
                            "message": "Resource exhausted",
                            "status": "RESOURCE_EXHAUSTED",
                        }
                    },
                )
            pcm = b"\x01\x02" * max(240, len(full) * 24)
            yield AudioChunk(blob=types.Blob(data=pcm, mime_type="audio/pcm;rate=24000"))
            yield AgentSpokenOutput(text=full)

    bank = PhraseBank(
        _RetainingCheckEgress(),
        rate_limit_retry_delays=(0.01,),
        sleep_fn=_fast_sleep,
    )

    with pytest.raises(VoiceUnavailableError):
        await bank.wait_ready(timeout_seconds=5.0)
    assert bank.is_loaded is False

    # Required phase runs greeting and emergency (1 success each, cached) and trouble
    # (initial + 1 retry = 2 calls).
    assert calls.count(GREETING_TEXT) == 1
    assert calls.count(VOICE_EMERGENCY_MESSAGE) == 1
    assert calls.count(VOICE_TROUBLE_MESSAGE) == 2
    assert len(calls) == 4
    calls.clear()

    # Recover trouble: retry synthesizes ONLY trouble (not cached greeting), then optional phrases.
    fail_trouble_with_429 = False
    await bank.wait_ready(timeout_seconds=5.0)
    await bank.wait_all_loaded(timeout_seconds=5.0)
    assert bool(bank.is_loaded) is True
    assert GREETING_TEXT not in calls
    assert VOICE_EMERGENCY_MESSAGE not in calls
    assert calls[0] == VOICE_TROUBLE_MESSAGE
    expected_total = sum(len(variants) for variants in PHRASE_TEXTS.values())
    assert len(calls) == expected_total - 2
    assert bank.get(PhraseKey.GREETING) is not None
    assert bank.get(PhraseKey.TROUBLE) is not None
    assert bank.get(PhraseKey.EMERGENCY) is not None
    assert bank.get(PhraseKey.STILL_THERE) is not None
    await bank.aclose()

    # Negative pacing or backoff configuration is rejected immediately.
    with pytest.raises(ValueError, match="min_interval_seconds"):
        PhraseBank(_RetainingCheckEgress(), min_interval_seconds=-1.0)
    with pytest.raises(ValueError, match="rate_limit_retry_delays"):
        PhraseBank(_RetainingCheckEgress(), rate_limit_retry_delays=(1.0, -0.5))


async def test_phrase_bank_ready_before_optional_fillers_finish_and_ordered_synthesis() -> None:
    """I2: is_loaded/wait_ready finish on required phrases, exact synthesis order, separate logs."""
    import structlog

    optional_gate = asyncio.Event()
    started_order: list[str] = []

    class _OrderedGatedEgress(LiveEgress):
        async def __call__(
            self,
            text: AsyncIterator[str],
            *,
            cancel: asyncio.Event,
        ) -> AsyncGenerator[EgressEvent]:
            full = "".join([chunk async for chunk in text])
            started_order.append(full)
            if full not in (GREETING_TEXT, VOICE_TROUBLE_MESSAGE, VOICE_EMERGENCY_MESSAGE):
                await optional_gate.wait()
            if cancel.is_set():
                return
            pcm = b"\x01\x02" * max(240, len(full) * 24)
            yield AudioChunk(blob=types.Blob(data=pcm, mime_type="audio/pcm;rate=24000"))
            yield AgentSpokenOutput(text=full)

    bank = PhraseBank(_OrderedGatedEgress(), max_concurrency=1)
    with structlog.testing.capture_logs() as logs:
        await bank.wait_ready(timeout_seconds=2.0)
        # Required phrases are cached and bank is ready BEFORE optional fillers finish.
        assert bank.is_loaded is True
        assert bank.get(PhraseKey.GREETING) is not None
        assert bank.get(PhraseKey.TROUBLE) is not None
        assert bank.get(PhraseKey.EMERGENCY) is not None
        assert bank.get(PhraseKey.STILL_THERE) is None
        assert bank.pick(PhraseKey.LOOKUP) is None

        ready_logs = [e for e in logs if e.get("event") == "voice_phrase_bank_ready"]
        loaded_logs = [e for e in logs if e.get("event") == "voice_phrase_bank_loaded"]
        assert len(ready_logs) == 1
        assert isinstance(ready_logs[0]["duration_ms"], float)
        assert loaded_logs == []

        # Release optional phrases and wait for all phrases to finish.
        optional_gate.set()
        await bank.wait_all_loaded(timeout_seconds=2.0)

        assert bank.get(PhraseKey.STILL_THERE) is not None
        assert bank.pick(PhraseKey.LOOKUP) is not None
        assert bank.pick(PhraseKey.INSURANCE) is not None
        assert bank.pick(PhraseKey.WRITE) is not None

        loaded_logs_after = [e for e in logs if e.get("event") == "voice_phrase_bank_loaded"]
        assert len(loaded_logs_after) == 1
        assert isinstance(loaded_logs_after[0]["duration_ms"], float)

    expected_order = [
        GREETING_TEXT,
        VOICE_TROUBLE_MESSAGE,
        VOICE_EMERGENCY_MESSAGE,
        PHRASE_TEXTS[PhraseKey.STILL_THERE][0],
        PHRASE_TEXTS[PhraseKey.GOODBYE_SILENCE][0],
        PHRASE_TEXTS[PhraseKey.SLOW][0],
        PHRASE_TEXTS[PhraseKey.TIME_WARNING][0],
        PHRASE_TEXTS[PhraseKey.GOODBYE_TIME][0],
        PHRASE_TEXTS[PhraseKey.LOOKUP][0],
        PHRASE_TEXTS[PhraseKey.INSURANCE][0],
        PHRASE_TEXTS[PhraseKey.WRITE][0],
        *PHRASE_TEXTS[PhraseKey.LOOKUP][1:],
        *PHRASE_TEXTS[PhraseKey.INSURANCE][1:],
        *PHRASE_TEXTS[PhraseKey.WRITE][1:],
    ]
    assert started_order == expected_order
    await bank.aclose()


async def test_phrase_bank_aclose_during_optional_load_cancels_and_wait_all_returns() -> None:
    """I2 cond. 2(b): aclose() cancels in-flight optional phrases and wait_all_loaded() returns."""
    optional_started = asyncio.Event()
    optional_closed = asyncio.Event()
    cancel_events: list[asyncio.Event] = []

    class _HangingOptionalEgress(LiveEgress):
        async def __call__(
            self,
            text: AsyncIterator[str],
            *,
            cancel: asyncio.Event,
        ) -> AsyncGenerator[EgressEvent]:
            full = "".join([chunk async for chunk in text])
            if full in (GREETING_TEXT, VOICE_TROUBLE_MESSAGE, VOICE_EMERGENCY_MESSAGE):
                pcm = b"\x01\x02" * max(240, len(full) * 24)
                yield AudioChunk(blob=types.Blob(data=pcm, mime_type="audio/pcm;rate=24000"))
                yield AgentSpokenOutput(text=full)
                return
            cancel_events.append(cancel)
            optional_started.set()
            try:
                await asyncio.sleep(60.0)
            finally:
                optional_closed.set()

    bank = PhraseBank(_HangingOptionalEgress(), synthesis_timeout_seconds=30.0)
    await bank.wait_ready(timeout_seconds=2.0)
    assert bank.is_loaded is True
    # Calling start_loading() again once loaded is a no-op.
    bank.start_loading()
    await asyncio.wait_for(optional_started.wait(), timeout=2.0)

    # Timeout on wait_all_loaded() propagates TimeoutError without cancelling the background task.
    with pytest.raises(TimeoutError):
        await bank.wait_all_loaded(timeout_seconds=0.02)

    # Start a concurrent waiter on wait_all_loaded(), then call aclose().
    waiter = asyncio.create_task(bank.wait_all_loaded(timeout_seconds=5.0))
    await asyncio.sleep(0.01)
    await bank.aclose()

    await asyncio.wait_for(waiter, timeout=2.0)
    assert optional_closed.is_set()
    assert cancel_events
    assert all(ev.is_set() for ev in cancel_events)
    # Calling wait_all_loaded() after aclose() also returns immediately without hanging.
    await asyncio.wait_for(bank.wait_all_loaded(timeout_seconds=1.0), timeout=1.0)


def test_default_factory_wires_phrase_bank_pacing_from_settings() -> None:
    """I2 cond. 4 (AGENTS §9): Default CascadeVoicePipelineFactory wires 4.0 s pacing."""
    from datetime import UTC, datetime

    import httpx
    from google.adk.sessions import InMemorySessionService
    from pydantic import SecretStr

    from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
    from riverbend_agent.clock import FixedClock
    from riverbend_agent.config import AgentSettings
    from riverbend_agent.policy.screening import (
        NoopModelArmorScreener,
        NoopSafetyClassifier,
    )
    from riverbend_agent.voice.agent import VoiceAgentServices
    from riverbend_agent.voice.factory import CascadeVoicePipelineFactory

    from .fakes import ScriptedIngress, ScriptedLlm, TimedEgress

    settings = AgentSettings(
        app_env="local",
        scheduling_api_url="http://127.0.0.1:8001",
        hash_hmac_key=SecretStr("test-hash-key-minimum-length"),
    )
    assert settings.voice_phrase_bank_min_interval_seconds == 4.0

    api_client = SchedulingApiClient(
        base_url="http://127.0.0.1:8001",
        http_client=httpx.AsyncClient(base_url="http://127.0.0.1:8001"),
        id_token_provider=NoopIdTokenProvider(),
    )
    factory = CascadeVoicePipelineFactory(
        settings=settings,
        session_service=InMemorySessionService(),
        stt=ScriptedIngress(),
        tts=TimedEgress(),
        services=VoiceAgentServices(
            api_client=api_client,
            clock=FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=UTC)),
            classifier=NoopSafetyClassifier(),
            model_armor=NoopModelArmorScreener(),
            text_model=ScriptedLlm(model="fake-voice", steps=[]),
        ),
    )
    assert factory.phrase_bank is not None
    assert factory.phrase_bank.min_interval_seconds == 4.0


async def test_phrase_bank_skips_empty_audio_and_ignores_empty_audio_chunk() -> None:
    """PhraseBank skips phrases with no audio bytes and still loads after an empty AudioChunk."""
    import structlog

    empty_audio_text = PHRASE_TEXTS[PhraseKey.STILL_THERE][0]
    leading_empty_chunk_text = PHRASE_TEXTS[PhraseKey.SLOW][0]

    class _EdgeAudioEgress(LiveEgress):
        async def __call__(
            self,
            text: AsyncIterator[str],
            *,
            cancel: asyncio.Event,
        ) -> AsyncGenerator[EgressEvent]:
            full = "".join([chunk async for chunk in text])
            if cancel.is_set():
                return
            if full == empty_audio_text:
                yield AgentSpokenOutput(text=full)
                return
            if full == leading_empty_chunk_text:
                yield AudioChunk(blob=types.Blob(data=b"", mime_type="audio/pcm;rate=24000"))
            pcm = b"\x01\x02" * max(240, len(full) * 24)
            yield AudioChunk(blob=types.Blob(data=pcm, mime_type="audio/pcm;rate=24000"))
            yield AgentSpokenOutput(text=full)

    bank = PhraseBank(_EdgeAudioEgress())
    with structlog.testing.capture_logs() as logs:
        await bank.wait_ready(timeout_seconds=5.0)
        await bank.wait_all_loaded(timeout_seconds=5.0)

    assert bank.is_loaded is True
    assert bank.get(PhraseKey.STILL_THERE) is None
    empty_logs = [
        entry
        for entry in logs
        if entry.get("event") == "voice_phrase_empty_audio"
        and entry.get("phrase_key") == PhraseKey.STILL_THERE.value
    ]
    assert len(empty_logs) == 1

    slow = bank.get(PhraseKey.SLOW)
    assert slow is not None
    assert slow.text == leading_empty_chunk_text
    assert len(slow.pcm) > 0
    await bank.aclose()
