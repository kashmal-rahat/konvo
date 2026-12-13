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
    """Slow primary first token times out within budget and immediately switches to fallback."""
    now = [3000.0]
    primary = FakeStreamingLlm(model="gemini-4-hydrogen", first_chunk_delay=0.5)
    fallback = FakeStreamingLlm(model="gemini-3.8-flash", chunks=["from fallback"])
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        failure_threshold=5,
        failure_window_seconds=60.0,
        open_duration_seconds=120.0,
        capacity_open_duration_seconds=60.0,
        monotonic_fn=lambda: now[0],
    )
    wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=0.08,
    )

    start = time.monotonic()
    responses = [
        chunk
        async for chunk in wrapper.generate_content_async(
            LlmRequest(model="gemini-4-hydrogen"), stream=True
        )
    ]
    assert (time.monotonic() - start) < 0.3
    assert _breaker_state(breaker) == CircuitState.OPEN
    assert primary.call_count == 1
    assert fallback.call_count == 1
    assert len(responses) == 1
    assert responses[0].content is not None
    assert responses[0].content.parts is not None
    assert responses[0].content.parts[0].text == "from fallback"

    # Next call within 60 s stays on fallback without calling primary
    now[0] += 30.0
    responses2 = [
        chunk
        async for chunk in wrapper.generate_content_async(
            LlmRequest(model="gemini-4-hydrogen"), stream=True
        )
    ]
    assert len(responses2) == 1
    assert primary.call_count == 1
    assert fallback.call_count == 2

    # When fallback ALSO times out after a primary first-token timeout, TimeoutError propagates
    slow_primary = FakeStreamingLlm(model="gemini-4-hydrogen", first_chunk_delay=0.5)
    slow_fallback = FakeStreamingLlm(model="gemini-3.8-flash", first_chunk_delay=0.5)
    breaker2 = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        capacity_open_duration_seconds=60.0,
    )
    wrapper2 = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=slow_primary,
        fallback_llm=slow_fallback,
        breaker=breaker2,
        first_token_timeout_seconds=0.06,
    )

    async def _drain_both_timeout() -> None:
        async for _chunk in wrapper2.generate_content_async(
            LlmRequest(model="gemini-4-hydrogen"), stream=True
        ):
            pass

    with pytest.raises(TimeoutError):
        await _drain_both_timeout()
    assert slow_primary.call_count == 1
    assert slow_fallback.call_count == 1
    assert _breaker_state(breaker2) == CircuitState.OPEN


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


class RecordingStreamingLlm(BaseLlm):
    """Fake BaseLlm recording every LlmRequest.model/headers and optional header mutation."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    chunks: list[str] = Field(default_factory=lambda: ["ok"])
    raise_error: Exception | None = None
    raise_after_first_chunk: Exception | None = None
    mutate_headers: bool = False
    traffic_type: types.TrafficType | None = None
    recorded_models: list[str | None] = Field(default_factory=list)
    recorded_headers: list[dict[str, str]] = Field(default_factory=list)
    call_count: int = 0

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        _ = stream
        self.call_count += 1
        self.recorded_models.append(llm_request.model)
        if llm_request.config.http_options and llm_request.config.http_options.headers:
            self.recorded_headers.append(dict(llm_request.config.http_options.headers))
        else:
            self.recorded_headers.append({})
        if self.mutate_headers:
            if llm_request.config.http_options is None:
                llm_request.config.http_options = types.HttpOptions(headers={})
            if llm_request.config.http_options.headers is None:
                llm_request.config.http_options.headers = {}
            llm_request.config.http_options.headers["x-goog-api-client"] = "mutated-by-primary"
        if self.raise_error is not None:
            raise self.raise_error
        for idx, text in enumerate(self.chunks):
            is_last = idx == len(self.chunks) - 1
            usage = (
                types.GenerateContentResponseUsageMetadata(traffic_type=self.traffic_type)
                if self.traffic_type is not None
                else None
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text=text)]),
                partial=(not is_last),
                usage_metadata=usage,
            )
            if idx == 0 and self.raise_after_first_chunk is not None:
                raise self.raise_after_first_chunk


def _make_429_error(*, adk_wrapped: bool = True) -> Exception:
    from google.adk.models.google_llm import _ResourceExhaustedError
    from google.genai.errors import ClientError

    ce = ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})
    return _ResourceExhaustedError(ce) if adk_wrapped else ce


async def test_p0_fallback_receives_fallback_model_and_never_mutates_original_request() -> None:
    """P0: Open breaker passes cloned LlmRequest with fallback model & preserves http_options."""
    primary = RecordingStreamingLlm(model="gemini-4-hydrogen", mutate_headers=True)
    fallback = RecordingStreamingLlm(model="gemini-3.8-flash", chunks=["fallback reply"])
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        failure_threshold=1,
    )
    breaker.record_failure(is_primary=True)
    assert breaker.state == CircuitState.OPEN

    wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=1.0,
    )

    async with httpx.AsyncClient() as live_client:
        original_req = LlmRequest(
            model="gemini-4-hydrogen",
            contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])],
            config=types.GenerateContentConfig(
                http_options=types.HttpOptions(
                    headers={"X-Vertex-AI-LLM-Shared-Request-Type": "priority"},
                    retry_options=types.HttpRetryOptions(attempts=1),
                    httpx_async_client=live_client,
                )
            ),
        )
        chunks = [c async for c in wrapper.generate_content_async(original_req, stream=True)]

    assert len(chunks) == 1
    assert fallback.recorded_models == ["gemini-3.8-flash"]
    assert fallback.recorded_headers == [{"X-Vertex-AI-LLM-Shared-Request-Type": "priority"}]
    # record_capacity_failure(is_primary=False) is a safe no-op
    breaker.record_capacity_failure(is_primary=False)
    assert _breaker_state(breaker) == CircuitState.OPEN
    # Original request was not mutated
    assert original_req.model == "gemini-4-hydrogen"
    assert original_req.config.http_options is not None
    assert original_req.config.http_options.headers == {
        "X-Vertex-AI-LLM-Shared-Request-Type": "priority"
    }


async def test_capacity_429_switches_immediately_holds_60s_and_half_open_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a)(b)(c) Primary 429 switches immediately to fallback, holds 60s, then half-open probes."""
    from opentelemetry import trace as otel_trace

    from riverbend_agent import resilience as resilience_mod

    logs: list[tuple[str, str, dict[str, object]]] = []

    class _SpyLogger:
        def info(self, event: str, **kwargs: object) -> None:
            logs.append(("info", event, dict(kwargs)))

        def warning(self, event: str, **kwargs: object) -> None:
            logs.append(("warning", event, dict(kwargs)))

    span_attrs: dict[str, object] = {}

    class _SpySpan:
        def is_recording(self) -> bool:
            return True

        def set_attribute(self, key: str, value: object) -> None:
            span_attrs[key] = value

    monkeypatch.setattr(resilience_mod, "logger", _SpyLogger())
    monkeypatch.setattr(otel_trace, "get_current_span", lambda: _SpySpan())

    now = [1000.0]
    primary = RecordingStreamingLlm(
        model="gemini-4-hydrogen",
        raise_error=_make_429_error(adk_wrapped=True),
        mutate_headers=True,
    )
    fallback = RecordingStreamingLlm(
        model="gemini-3.8-flash",
        chunks=["hi ", "from flash"],
        traffic_type=types.TrafficType.ON_DEMAND,
    )
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        failure_threshold=5,
        failure_window_seconds=60.0,
        open_duration_seconds=120.0,
        capacity_open_duration_seconds=60.0,
        monotonic_fn=lambda: now[0],
    )
    wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=1.0,
    )

    # (a) Primary 429 before first token -> immediate fallback in same call, no primary retry
    req1 = LlmRequest(
        model="gemini-4-hydrogen",
        config=types.GenerateContentConfig(
            http_options=types.HttpOptions(
                headers={
                    "X-Vertex-AI-LLM-Shared-Request-Type": "priority",
                    "X-Vertex-AI-LLM-Request-Type": "shared",
                }
            )
        ),
    )
    out1 = [c async for c in wrapper.generate_content_async(req1, stream=True)]
    text1 = "".join(
        part.text
        for chunk in out1
        if chunk.content and chunk.content.parts
        for part in chunk.content.parts
        if part.text
    )
    assert text1 == "hi from flash"
    assert primary.call_count == 1
    assert fallback.call_count == 1
    assert fallback.recorded_models == ["gemini-3.8-flash"]
    assert "x-goog-api-client" not in fallback.recorded_headers[0]
    assert fallback.recorded_headers[0]["X-Vertex-AI-LLM-Shared-Request-Type"] == "priority"
    assert req1.model == "gemini-4-hydrogen"
    assert req1.config.http_options is not None
    assert "x-goog-api-client" not in (req1.config.http_options.headers or {})
    assert _breaker_state(breaker) == CircuitState.OPEN
    assert span_attrs["riverbend.model_id"] == "gemini-3.8-flash"

    cap_events = [kw for _lvl, ev, kw in logs if ev == "model_capacity_fallback"]
    assert cap_events == [
        {
            "from_model": "gemini-4-hydrogen",
            "to_model": "gemini-3.8-flash",
            "result": "ok",
        }
    ]
    # traffic_type logged strictly once for the multi-chunk response, with model + traffic_type only
    tt_events = [kw for _lvl, ev, kw in logs if ev == "model_traffic_type"]
    assert tt_events == [{"model": "gemini-3.8-flash", "traffic_type": "ON_DEMAND"}]
    assert any(ev == "model_circuit_breaker_transition" for _lvl, ev, _kw in logs)

    # (b) Next call within 60 s goes straight to fallback; primary is NOT called
    now[0] += 59.0
    out2 = [c async for c in wrapper.generate_content_async(LlmRequest(model="gemini-4-hydrogen"))]
    assert len(out2) == 2
    assert primary.call_count == 1
    assert fallback.call_count == 2
    assert fallback.recorded_models[-1] == "gemini-3.8-flash"

    # While open, a fallback 429 raises directly (does NOT switch back to primary)
    fallback.raise_error = _make_429_error(adk_wrapped=False)
    with pytest.raises(Exception, match="429"):
        async for _chunk in wrapper.generate_content_async(LlmRequest(model="gemini-4-hydrogen")):
            pass
    assert primary.call_count == 1
    fallback.raise_error = None

    # (c) After 60 s, half-open probe calls primary and closes breaker on success
    now[0] += 1.0  # total 60.0s elapsed
    primary.raise_error = None
    primary.chunks = ["back on hydrogen"]
    primary.traffic_type = types.TrafficType.ON_DEMAND_PRIORITY
    logs.clear()
    span_attrs.clear()
    out3 = [c async for c in wrapper.generate_content_async(LlmRequest(model="gemini-4-hydrogen"))]
    assert len(out3) == 1
    assert primary.call_count == 2
    assert primary.recorded_models[-1] == "gemini-4-hydrogen"
    assert _breaker_state(breaker) == CircuitState.CLOSED
    assert span_attrs.get("riverbend.model_id") == "gemini-4-hydrogen"
    tt_events3 = [kw for _lvl, ev, kw in logs if ev == "model_traffic_type"]
    assert tt_events3 == [{"model": "gemini-4-hydrogen", "traffic_type": "ON_DEMAND_PRIORITY"}]


async def test_primary_429_and_fallback_429_raises_and_logs_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(d) Primary 429 followed by fallback 429 raises and logs model_capacity_fallback error."""
    from riverbend_agent import resilience as resilience_mod

    logs: list[tuple[str, dict[str, object]]] = []

    class _SpyLogger:
        def info(self, event: str, **kwargs: object) -> None:
            logs.append((event, dict(kwargs)))

        def warning(self, event: str, **kwargs: object) -> None:
            logs.append((event, dict(kwargs)))

    monkeypatch.setattr(resilience_mod, "logger", _SpyLogger())

    primary = RecordingStreamingLlm(
        model="gemini-4-hydrogen",
        raise_error=_make_429_error(adk_wrapped=True),
    )
    fallback = RecordingStreamingLlm(
        model="gemini-3.8-flash",
        raise_error=_make_429_error(adk_wrapped=True),
    )
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        capacity_open_duration_seconds=60.0,
    )
    wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=1.0,
    )

    with pytest.raises(Exception, match="429"):
        async for _chunk in wrapper.generate_content_async(LlmRequest(model="gemini-4-hydrogen")):
            pass

    assert primary.call_count == 1
    assert fallback.call_count == 1
    assert breaker.state == CircuitState.OPEN
    cap_events = [kw for ev, kw in logs if ev == "model_capacity_fallback"]
    assert cap_events == [
        {
            "from_model": "gemini-4-hydrogen",
            "to_model": "gemini-3.8-flash",
            "result": "error",
        }
    ]


async def test_non_429_error_keeps_five_failure_rule_with_no_immediate_switch() -> None:
    """(e) Non-429 errors (e.g. APIError 503) never switch immediately; 5 in 60s -> 120s."""
    from google.genai.errors import ServerError

    now = [2000.0]
    primary = RecordingStreamingLlm(
        model="gemini-4-hydrogen",
        raise_error=ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}}),
    )
    fallback = RecordingStreamingLlm(model="gemini-3.8-flash", chunks=["fb"])
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        failure_threshold=5,
        failure_window_seconds=60.0,
        open_duration_seconds=120.0,
        capacity_open_duration_seconds=60.0,
        monotonic_fn=lambda: now[0],
    )
    wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=1.0,
    )

    for _ in range(4):
        with pytest.raises(ServerError):
            async for _chunk in wrapper.generate_content_async(
                LlmRequest(model="gemini-4-hydrogen")
            ):
                pass
    assert _breaker_state(breaker) == CircuitState.CLOSED
    assert fallback.call_count == 0

    with pytest.raises(ServerError):
        async for _chunk in wrapper.generate_content_async(LlmRequest(model="gemini-4-hydrogen")):
            pass
    assert _breaker_state(breaker) == CircuitState.OPEN
    assert fallback.call_count == 0

    # Must stay OPEN past 60s (normal open_duration is 120s, not 60s)
    now[0] += 65.0
    assert breaker.select_model().is_primary is False
    now[0] += 55.0
    assert breaker.select_model().is_primary is True


async def test_error_after_first_token_never_switches_even_on_429() -> None:
    """(f) Any error after the first yielded response never switches models mid-stream."""
    primary = RecordingStreamingLlm(
        model="gemini-4-hydrogen",
        chunks=["first", "second"],
        raise_after_first_chunk=_make_429_error(adk_wrapped=True),
    )
    fallback = RecordingStreamingLlm(model="gemini-3.8-flash", chunks=["should-not-run"])
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        failure_threshold=5,
        capacity_open_duration_seconds=60.0,
    )
    wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=1.0,
    )

    yielded: list[LlmResponse] = []

    async def _drain() -> None:
        async for chunk in wrapper.generate_content_async(
            LlmRequest(model="gemini-4-hydrogen"), stream=True
        ):
            yielded.append(chunk)

    with pytest.raises(Exception, match="429"):
        await _drain()

    assert len(yielded) == 1
    assert primary.call_count == 1
    assert fallback.call_count == 0
    assert breaker.state == CircuitState.CLOSED


async def test_run_model_stream_closes_inner_generator_via_aclosing_on_cancel() -> None:
    """Cancelling an in-flight stream closes the inner LLM async generator deterministically."""
    inner_closed = asyncio.Event()
    started_streaming = asyncio.Event()

    class _CancellableStreamLlm(BaseLlm):
        async def generate_content_async(
            self,
            llm_request: LlmRequest,
            stream: bool = False,
        ) -> AsyncGenerator[LlmResponse]:
            _ = (llm_request, stream)
            try:
                yield LlmResponse(
                    content=types.Content(
                        role="model", parts=[types.Part.from_text(text="chunk1")]
                    ),
                    partial=True,
                )
                started_streaming.set()
                await asyncio.sleep(10.0)
                yield LlmResponse(  # pragma: no cover
                    content=types.Content(
                        role="model", parts=[types.Part.from_text(text="chunk2")]
                    ),
                    partial=False,
                )
            finally:
                inner_closed.set()

    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
    )
    wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=_CancellableStreamLlm(model="gemini-4-hydrogen"),
        fallback_llm=FakeStreamingLlm(model="gemini-3.8-flash"),
        breaker=breaker,
        first_token_timeout_seconds=1.0,
    )

    async def _consume() -> None:
        async for _chunk in wrapper.generate_content_async(
            LlmRequest(model="gemini-4-hydrogen"), stream=True
        ):
            pass

    task = asyncio.create_task(_consume())
    await asyncio.wait_for(started_streaming.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inner_closed.is_set()


@respx.mock
async def test_reconciliation_reuses_the_first_attempts_token_across_its_expiry() -> None:
    """F-03: when the first attempt's outcome is unknown and the verification token expires
    before the retry, the retry must still send that token (so scheduling-api can replay the
    completed write) instead of stopping with a local verification_expired."""
    from datetime import timedelta
    from uuid import UUID

    from riverbend_agent.pending import create_cancel_pending_action
    from riverbend_agent.state import store_verification_token

    appt_id = UUID("01930000-0000-7000-8000-000000000301")
    clock = FixedClock(FROZEN_NOW)
    calls: list[str] = []

    async def _timeout_then_ok(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["x-appointment-token"])
        if len(calls) == 1:
            # The write commits server-side, but the response is lost and the token's
            # 15 minutes run out before the retry.
            clock.advance(timedelta(seconds=5))
            raise httpx.ReadTimeout("response lost")
        return httpx.Response(
            200,
            json={
                "appointment": {
                    "id": str(appt_id),
                    "confirmation_code": "7KQ4M2XD",
                    "type_id": "follow-up",
                    "type_name": "Follow-up Visit",
                    "duration_minutes": 30,
                    "starts_at": "2026-12-03T10:00:00-07:00",
                    "ends_at": "2026-12-03T10:30:00-07:00",
                    "status": "cancelled",
                    "is_past": False,
                    "version": 2,
                }
            },
        )

    route = respx.post(f"{BASE_URL}/v1/appointments/{appt_id}:cancel").mock(
        side_effect=_timeout_then_ok
    )
    sealer = PendingActionSealer(TEST_KEY)
    settings = AgentSettings(
        app_env="local",
        scheduling_api_url=BASE_URL,
        hash_hmac_key=SecretStr(TEST_KEY),
        mutation_max_retries=0,
    )
    state: dict[str, Any] = {}
    store_verification_token(
        state,
        appt_id,
        "tok-about-to-expire",
        FROZEN_NOW + timedelta(seconds=2),
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
    )
    pending = create_cancel_pending_action(
        appointment_id=appt_id,
        expected_version=1,
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        advisory_note=None,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(state, pending)

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider(), mutation_max_retries=0
    ) as client:
        deps = ToolDependencies(client=client, clock=clock, sealer=sealer, settings=settings)
        result = await shielded_execute_pending_action(
            pending, deps=deps, state=state, grace_seconds=2.0, reconcile_poll_seconds=0.01
        )

    assert result["status"] == "ok"
    assert route.call_count == 2
    assert calls == ["tok-about-to-expire", "tok-about-to-expire"]
    outcome = get_last_action_outcome(state)
    assert outcome is not None
    assert outcome.status == "succeeded"


def test_circuit_breaker_transition_logs_channel_for_web_and_voice() -> None:
    """V6 §2: Circuit-breaker transition log includes channel so alert stays on text ('web')."""
    import structlog

    from riverbend_agent.agent import build_resilient_model
    from riverbend_agent.voice.agent import build_voice_text_model

    settings = AgentSettings(
        app_env="local",
        google_cloud_project="test-project",
        google_cloud_location="global",
        gcp_region="us-central1",
        scheduling_api_url=BASE_URL,
        hash_hmac_key=SecretStr(TEST_KEY),
    )

    web_llm = build_resilient_model(settings)
    voice_llm = build_voice_text_model(settings)
    assert web_llm.breaker.channel == "web"
    assert voice_llm.breaker.channel == "voice"

    with structlog.testing.capture_logs() as logs:
        web_llm.breaker.record_capacity_failure(is_primary=True)
        voice_llm.breaker.record_capacity_failure(is_primary=True)

    transitions = [
        entry for entry in logs if entry.get("event") == "model_circuit_breaker_transition"
    ]
    assert len(transitions) == 2
    assert transitions[0]["to_state"] == "open"
    assert transitions[0]["channel"] == "web"
    assert transitions[1]["to_state"] == "open"
    assert transitions[1]["channel"] == "voice"
