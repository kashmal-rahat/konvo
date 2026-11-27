"""Layer 5 unit tests for circuit breaker, first-token/turn timeouts, and shielded commits."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
import respx
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import ConfigDict, Field, SecretStr

from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.pending import PendingActionSealer, create_book_pending_action
from riverbend_agent.resilience import (
    CircuitBreakerLlm,
    CircuitState,
    ModelCircuitBreaker,
    TurnTimeoutError,
    run_with_turn_budget,
    shielded_execute_pending_action,
)
from riverbend_agent.state import (
    get_last_action_outcome,
    get_pending_action,
    set_pending_action,
)
from riverbend_agent.tools import ToolDependencies
from riverbend_contracts import AppointmentTypeId

BASE_URL = "http://scheduling-api.test"
FROZEN_NOW = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
TEST_KEY = "resilience-unit-test-key-32-bytes-!!"


class FakeStreamingLlm(BaseLlm):
    """Deterministic BaseLlm supporting delayed first tokens, slow drips, and scripted errors."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    first_chunk_delay: float = 0.0
    subsequent_chunk_delay: float = 0.0
    chunks: list[str] = Field(default_factory=lambda: ["ok"])
    raise_error: Exception | None = None
    call_count: int = 0

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        _ = llm_request, stream
        self.call_count += 1
        if self.first_chunk_delay > 0:
            await asyncio.sleep(self.first_chunk_delay)
        if self.raise_error is not None:
            raise self.raise_error
        for idx, text in enumerate(self.chunks):
            if idx > 0 and self.subsequent_chunk_delay > 0:
                await asyncio.sleep(self.subsequent_chunk_delay)
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text=text)]),
                partial=(idx < len(self.chunks) - 1),
            )


def _breaker_state(breaker: ModelCircuitBreaker) -> CircuitState:
    return breaker.state


def test_circuit_breaker_transitions_closed_open_half_open_and_rolling_window() -> None:
    """5 consecutive failures in 60s open breaker for 120s -> half-open -> closed/re-open."""
    now = [1000.0]
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        failure_threshold=5,
        failure_window_seconds=60.0,
        open_duration_seconds=120.0,
        monotonic_fn=lambda: now[0],
    )

    # 4 failures do not open; failures older than 60s expire out of the rolling window
    for _ in range(4):
        sel = breaker.select_model()
        assert sel.model_name == "gemini-4-hydrogen"
        assert sel.is_primary is True
        breaker.record_failure(is_primary=True)
        now[0] += 5.0
    assert _breaker_state(breaker) == CircuitState.CLOSED

    # Advance 65s so earlier failures fall out of 60s window -> 1 new failure does NOT open
    now[0] += 65.0
    breaker.record_failure(is_primary=True)
    assert _breaker_state(breaker) == CircuitState.CLOSED

    # A success resets streak
    breaker.record_success(is_primary=True)

    # 5 consecutive failures within 60s -> OPEN
    for _ in range(5):
        breaker.record_failure(is_primary=True)
        now[0] += 2.0
    assert _breaker_state(breaker) == CircuitState.OPEN

    # While OPEN (< 120s), traffic routes to fallback
    sel_open = breaker.select_model()
    assert sel_open.model_name == "gemini-3.8-flash"
    assert sel_open.is_primary is False

    # After 120s -> HALF_OPEN: first caller probes primary, concurrent second caller uses fallback
    now[0] += 120.0
    probe = breaker.select_model()
    assert _breaker_state(breaker) == CircuitState.HALF_OPEN
    assert probe.model_name == "gemini-4-hydrogen"
    assert probe.is_primary is True
    assert probe.is_half_open_probe is True

    concurrent = breaker.select_model()
    assert concurrent.model_name == "gemini-3.8-flash"
    assert concurrent.is_primary is False

    # Failed probe re-opens for another 120s
    breaker.record_failure(is_primary=True)
    assert _breaker_state(breaker) == CircuitState.OPEN
    assert breaker.select_model().model_name == "gemini-3.8-flash"

    # After another 120s, successful probe closes breaker
    now[0] += 120.0
    probe2 = breaker.select_model()
    assert probe2.is_primary is True
    breaker.record_success(is_primary=True)
    assert _breaker_state(breaker) == CircuitState.CLOSED
    assert breaker.select_model().model_name == "gemini-4-hydrogen"


async def test_circuit_breaker_llm_enforces_first_token_timeout_and_fails_over() -> None:
    """Slow first token triggers TimeoutError within budget and opens breaker to fallback."""
    primary = FakeStreamingLlm(model="gemini-4-hydrogen", first_chunk_delay=0.5)
    fallback = FakeStreamingLlm(model="gemini-3.8-flash", chunks=["from fallback"])
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        failure_threshold=2,
        failure_window_seconds=60.0,
        open_duration_seconds=120.0,
    )
    wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=0.08,
    )

    for _ in range(2):
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            async for _chunk in wrapper.generate_content_async(LlmRequest(), stream=True):
                pass
        assert (time.monotonic() - start) < 0.3

    assert breaker.state == CircuitState.OPEN
    responses = [chunk async for chunk in wrapper.generate_content_async(LlmRequest(), stream=True)]
    assert len(responses) == 1
    assert responses[0].content is not None
    assert responses[0].content.parts is not None
    assert responses[0].content.parts[0].text == "from fallback"
    assert fallback.call_count == 1


async def test_run_with_turn_budget_hard_cancels_slow_turn() -> None:
    """run_with_turn_budget enforces hard asyncio.timeout and raises TurnTimeoutError."""

    async def _hang() -> str:
        await asyncio.sleep(5.0)
        return "never"

    start = time.monotonic()
    with pytest.raises(TurnTimeoutError):
        await run_with_turn_budget(_hang(), timeout_seconds=0.1)
    assert (time.monotonic() - start) < 0.35


@respx.mock
async def test_shielded_commit_survives_outer_cancel_and_reconciles_409_in_progress() -> None:
    """Shielded commit survives outer cancel and retries 409 idempotency_in_progress."""
    call_count = 0
    appt_payload: dict[str, Any] = {
        "id": "01930000-0000-7000-8000-000000000101",
        "confirmation_code": "7KQ4M2XD",
        "type_id": "follow-up",
        "type_name": "Follow-up Visit",
        "duration_minutes": 30,
        "starts_at": "2026-12-03T10:00:00-07:00",
        "ends_at": "2026-12-03T10:30:00-07:00",
        "status": "booked",
        "is_past": False,
        "version": 1,
    }

    async def _slow_then_replay(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            await asyncio.sleep(0.12)
            return httpx.Response(
                409,
                json={
                    "type": "/problems/idempotency_in_progress",
                    "title": "In progress",
                    "status": 409,
                    "detail": "Still processing.",
                    "code": "idempotency_in_progress",
                },
            )
        return httpx.Response(
            201,
            json={
                "appointment": appt_payload,
                "verification_token": "tok-reconciled",
                "verification_token_expires_at": "2026-12-01T16:15:00+00:00",
            },
        )

    route = respx.post(f"{BASE_URL}/v1/appointments").mock(side_effect=_slow_then_replay)

    clock = FixedClock(FROZEN_NOW)
    sealer = PendingActionSealer(TEST_KEY)
    settings = AgentSettings(
        app_env="local",
        scheduling_api_url=BASE_URL,
        hash_hmac_key=SecretStr(TEST_KEY),
        mutation_max_retries=0,
    )
    state: dict[str, Any] = {}
    pending = create_book_pending_action(
        slot_id="slot-1",
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        patient_name="Jane Doe",
        patient_dob=date(1990, 5, 14),
        sealer=sealer,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(state, pending)

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        mutation_max_retries=0,
    ) as client:
        deps = ToolDependencies(client=client, clock=clock, sealer=sealer, settings=settings)

        # Trigger outer turn cancellation at 0.05s while commit is in flight (takes 0.12s + retry)
        with pytest.raises(TurnTimeoutError):
            await run_with_turn_budget(
                shielded_execute_pending_action(
                    pending,
                    deps=deps,
                    state=state,
                    grace_seconds=2.0,
                    reconcile_poll_seconds=0.02,
                ),
                timeout_seconds=0.05,
            )

    # Shielded commit finished AND reconciled with identical Idempotency-Key!
    assert route.call_count == 2
    assert (
        route.calls[0].request.headers["idempotency-key"]
        == route.calls[1].request.headers["idempotency-key"]
        == pending.idempotency_key
    )
    assert get_pending_action(state) is None
    outcome = get_last_action_outcome(state)
    assert outcome is not None
    assert outcome.status == "succeeded"
    assert outcome.code_last4 == "M2XD"


@respx.mock
async def test_shielded_commit_grace_exhaustion_records_unknown_never_failed() -> None:
    """Exhausted grace deadline keeps pending_action and records status='unknown'."""
    respx.post(f"{BASE_URL}/v1/appointments").mock(
        return_value=httpx.Response(
            409,
            json={
                "type": "/problems/idempotency_in_progress",
                "title": "In progress",
                "status": 409,
                "detail": "Still processing.",
                "code": "idempotency_in_progress",
            },
        )
    )

    clock = FixedClock(FROZEN_NOW)
    sealer = PendingActionSealer(TEST_KEY)
    settings = AgentSettings(
        app_env="local",
        scheduling_api_url=BASE_URL,
        hash_hmac_key=SecretStr(TEST_KEY),
        mutation_max_retries=0,
    )
    state: dict[str, Any] = {}
    pending = create_book_pending_action(
        slot_id="slot-1",
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        patient_name="Jane Doe",
        patient_dob=date(1990, 5, 14),
        sealer=sealer,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(state, pending)

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        mutation_max_retries=0,
    ) as client:
        deps = ToolDependencies(client=client, clock=clock, sealer=sealer, settings=settings)
        res = await shielded_execute_pending_action(
            pending,
            deps=deps,
            state=state,
            grace_seconds=0.12,
            reconcile_poll_seconds=0.03,
        )

    assert res["status"] == "unknown"
    assert get_pending_action(state) is not None
    outcome = get_last_action_outcome(state)
    assert outcome is not None
    assert outcome.status == "unknown"


async def test_circuit_breaker_half_open_probe_released_on_cancel_and_build_resilient_model() -> (
    None
):
    """Cancelling a half-open probe releases the probe slot; build_resilient_model works."""
    from riverbend_agent.agent import build_resilient_model

    now = [1000.0]
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        failure_threshold=1,
        failure_window_seconds=60.0,
        open_duration_seconds=10.0,
        monotonic_fn=lambda: now[0],
    )
    breaker.record_failure(is_primary=True)
    assert _breaker_state(breaker) == CircuitState.OPEN
    now[0] += 10.0

    primary = FakeStreamingLlm(model="gemini-4-hydrogen", first_chunk_delay=1.0)
    fallback = FakeStreamingLlm(model="gemini-3.8-flash", chunks=["fallback"])
    settings = AgentSettings(
        app_env="local",
        scheduling_api_url=BASE_URL,
        hash_hmac_key=SecretStr(TEST_KEY),
        first_token_timeout_seconds=5.0,
    )
    wrapper = build_resilient_model(
        settings,
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
    )
    assert isinstance(wrapper, CircuitBreakerLlm)

    async def _run_probe() -> None:
        async for _chunk in wrapper.generate_content_async(LlmRequest(), stream=True):
            pass

    task = asyncio.create_task(_run_probe())
    await asyncio.sleep(0.03)
    assert _breaker_state(breaker) == CircuitState.HALF_OPEN
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Because probe slot was released on cancel, next call can probe primary again (not wedged!)
    next_sel = breaker.select_model()
    assert next_sel.is_primary is True
    assert next_sel.is_half_open_probe is True


async def test_shielded_commit_grace_exhausted_after_outer_cancel_cancels_hanging_task() -> None:
    """Hanging commit past grace window cancels task and records status='unknown'."""
    from riverbend_agent.resilience import shielded_commit

    clock = FixedClock(FROZEN_NOW)
    sealer = PendingActionSealer(TEST_KEY)
    state: dict[str, Any] = {}
    pending = create_book_pending_action(
        slot_id="slot-1",
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        patient_name="Jane Doe",
        patient_dob=date(1990, 5, 14),
        sealer=sealer,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(state, pending)

    async def _hang_forever() -> dict[str, Any]:
        await asyncio.sleep(10.0)
        return {"status": "ok"}

    with pytest.raises(TurnTimeoutError):
        await run_with_turn_budget(
            shielded_commit(
                _hang_forever,
                pending=pending,
                clock=clock,
                state=state,
                grace_seconds=0.06,
                reconcile_poll_seconds=0.02,
            ),
            timeout_seconds=0.03,
        )

    assert get_pending_action(state) is not None
    outcome = get_last_action_outcome(state)
    assert outcome is not None
    assert outcome.status == "unknown"


async def test_circuit_breaker_llm_empty_stream_and_mid_stream_error() -> None:
    """Empty stream records success; mid-stream failure records failure and opens breaker."""

    class _EmptyLlm(BaseLlm):
        async def generate_content_async(
            self,
            llm_request: LlmRequest,
            stream: bool = False,
        ) -> AsyncGenerator[LlmResponse]:
            _ = llm_request, stream
            empty: tuple[LlmResponse, ...] = ()
            for item in empty:  # pragma: no cover
                yield item

    class _MidStreamFailLlm(BaseLlm):
        async def generate_content_async(
            self,
            llm_request: LlmRequest,
            stream: bool = False,
        ) -> AsyncGenerator[LlmResponse]:
            _ = llm_request, stream
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="first")]),
                partial=True,
            )
            msg = "stream dropped mid-response"
            raise RuntimeError(msg)

    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        failure_threshold=1,
    )
    fallback = FakeStreamingLlm(model="gemini-3.8-flash", chunks=["fb"])

    empty_wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=_EmptyLlm(model="gemini-4-hydrogen"),
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=1.0,
    )
    chunks = [c async for c in empty_wrapper.generate_content_async(LlmRequest(), stream=True)]
    assert chunks == []
    assert _breaker_state(breaker) == CircuitState.CLOSED

    mid_wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=_MidStreamFailLlm(model="gemini-4-hydrogen"),
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=1.0,
    )
    got_first = False

    async def _drain_mid_stream() -> None:
        nonlocal got_first
        async for _chunk in mid_wrapper.generate_content_async(LlmRequest(), stream=True):
            got_first = True

    with pytest.raises(RuntimeError, match="stream dropped"):
        await _drain_mid_stream()
    assert got_first is True
    assert _breaker_state(breaker) == CircuitState.OPEN


async def test_shielded_commit_reraise_cancel_false_returns_reconciled_and_unknown_outcomes() -> (
    None
):
    """reraise_cancel=False returns reconciled ok or unknown directly (for M7 button commits)."""
    from riverbend_agent.resilience import shielded_commit

    clock = FixedClock(FROZEN_NOW)
    sealer = PendingActionSealer(TEST_KEY)
    state: dict[str, Any] = {}
    pending = create_book_pending_action(
        slot_id="slot-1",
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        patient_name="Jane Doe",
        patient_dob=date(1990, 5, 14),
        sealer=sealer,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(state, pending)

    # 1. Outer cancel while first call returns unknown -> reconciles to ok and returns it
    calls = 0

    async def _unknown_then_ok() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(0.06)
            return {"status": "unknown", "code": "idempotency_in_progress", "retryable": True}
        return {"status": "ok", "confirmation_code": "7KQ4M2XD"}

    task = asyncio.create_task(
        shielded_commit(
            _unknown_then_ok,
            pending=pending,
            clock=clock,
            state=state,
            grace_seconds=1.0,
            reconcile_poll_seconds=0.01,
            reraise_cancel=False,
        )
    )
    await asyncio.sleep(0.02)
    task.cancel()
    reconciled = await task
    assert reconciled == {"status": "ok", "confirmation_code": "7KQ4M2XD"}
    assert calls == 2

    # 2. Outer cancel while commit hangs past grace window (reraise_cancel=False) -> returns unknown
    async def _hang() -> dict[str, Any]:
        await asyncio.sleep(5.0)
        return {"status": "ok"}

    task2 = asyncio.create_task(
        shielded_commit(
            _hang,
            pending=pending,
            clock=clock,
            state=state,
            grace_seconds=0.05,
            reconcile_poll_seconds=0.01,
            reraise_cancel=False,
        )
    )
    await asyncio.sleep(0.02)
    task2.cancel()
    unknown_res = await task2
    assert unknown_res["status"] == "unknown"
