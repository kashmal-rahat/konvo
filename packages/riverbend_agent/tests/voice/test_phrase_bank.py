"""Unit tests for phrases.py and PhraseBank loading, partial failures, and concurrency (AC 7)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator

import pytest
from google.adk.live import AgentSpokenOutput, AudioChunk, EgressEvent, LiveEgress
from google.genai import types

from riverbend_agent.policy.voice_messages import VOICE_TROUBLE_MESSAGE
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
