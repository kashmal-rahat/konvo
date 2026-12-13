"""Resilience primitives: per-instance circuit breaker, turn budgets, and shielded commits.

Per-instance circuit breaker state is intentionally held in process memory to avoid
per-turn database writes (documented in docs/ARCHITECTURE.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import time
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

import structlog
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from google.genai.errors import APIError
from opentelemetry import metrics, trace
from pydantic import ConfigDict, Field

from riverbend_agent.clock import Clock
from riverbend_agent.pending import PendingAction
from riverbend_agent.state import (
    LastActionOutcome,
    WritableState,
    extract_commit_state_delta,
    set_last_action_outcome,
)
from riverbend_agent.tools._common import AgentToolCode, ToolDependencies

logger = structlog.get_logger(__name__)
_meter = metrics.get_meter("riverbend_agent.resilience")
_circuit_transitions_counter = _meter.create_counter(
    "riverbend.agent.circuit_breaker_transitions",
    description="Per-instance LLM circuit breaker state transitions.",
)
_commit_reconciliations_counter = _meter.create_counter(
    "riverbend.agent.commit_reconciliations",
    description="Shielded commit write reconciliation attempts and outcomes.",
)

DEFAULT_FIRST_TOKEN_TIMEOUT_SECONDS = 8.0
DEFAULT_TURN_TIMEOUT_SECONDS = 30.0
DEFAULT_COMMIT_GRACE_SECONDS = 5.0
DEFAULT_RECONCILE_POLL_SECONDS = 0.2
DEFAULT_CAPACITY_OPEN_DURATION_SECONDS = 60.0


def is_capacity_error(exc: BaseException) -> bool:
    """Return True for Vertex AI / Gemini HTTP 429 capacity errors (by type and code only)."""
    return isinstance(exc, APIError) and exc.code == 429


def _copy_http_options(http_options: types.HttpOptions) -> types.HttpOptions:
    """Copy mutable containers on HttpOptions without deep-copying live HTTP clients."""
    updates: dict[str, Any] = {}
    for name in ("headers", "extra_body", "client_args", "async_client_args"):
        value = getattr(http_options, name)
        if value is not None:
            updates[name] = dict(value)
    if http_options.retry_options is not None:
        updates["retry_options"] = http_options.retry_options.model_copy()
    return http_options.model_copy(update=updates)


def _clone_llm_request(llm_request: LlmRequest, *, model_name: str) -> LlmRequest:
    """Clone an LlmRequest for ``model_name`` without mutating the caller's original request."""
    copied_http_options = (
        _copy_http_options(llm_request.config.http_options)
        if llm_request.config.http_options is not None
        else None
    )
    temp_config = llm_request.config.model_copy(update={"http_options": None})
    temp_request = llm_request.model_copy(update={"config": temp_config, "tools_dict": {}})
    cloned = temp_request.model_copy(deep=True)
    cloned.model = model_name
    cloned.tools_dict = dict(llm_request.tools_dict)
    if copied_http_options is not None:
        cloned.config.http_options = copied_http_options
    return cloned


def _extract_traffic_type(response: LlmResponse) -> str | None:
    """Extract Vertex AI usage_metadata.traffic_type string if present."""
    usage = response.usage_metadata
    if usage is None or usage.traffic_type is None:
        return None
    return usage.traffic_type.value


class TurnTimeoutError(TimeoutError):
    """Raised when a whole conversation turn exceeds its hard 30 s budget."""


@dataclass(frozen=True, slots=True)
class CapturedCommitOutcome:
    """Reconciled commit outcome captured when outer turn cancellation interrupts a tool."""

    state_delta: dict[str, Any]
    result: dict[str, Any]


_RECONCILED_COMMIT_CAPTURE: contextvars.ContextVar[list[CapturedCommitOutcome] | None] = (
    contextvars.ContextVar("riverbend_reconciled_commit_capture", default=None)
)
_ACTIVE_MODEL_SINK: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "riverbend_active_model_sink", default=None
)


@contextlib.contextmanager
def capture_answering_model() -> Iterator[list[str]]:
    """Capture which model actually produced output inside an async call context."""
    models: list[str] = []
    token = _ACTIVE_MODEL_SINK.set(models)
    try:
        yield models
    finally:
        _ACTIVE_MODEL_SINK.reset(token)


def record_answering_model(model_name: str) -> None:
    """Append ``model_name`` to the active call's answering-model sink, if present."""
    sink = _ACTIVE_MODEL_SINK.get()
    if sink is not None and model_name:
        sink.append(model_name)


@contextlib.contextmanager
def capture_reconciled_commit() -> Iterator[list[CapturedCommitOutcome]]:
    """Capture shielded commit state deltas if a hard turn cancel interrupts commit_pending_action.

    ADK persists ``tool_context.state`` mutations only when the tool response event is appended.
    When ``asyncio.timeout(30)`` cancels ``Runner.run_async`` mid-commit, ``shielded_commit``
    still completes and reconciles within its 5 s grace window; this hook hands the reconciled
    ``state_delta`` back to the gateway so it can persist it via ``session_service.append_event``.
    """
    captured: list[CapturedCommitOutcome] = []
    token = _RECONCILED_COMMIT_CAPTURE.set(captured)
    try:
        yield captured
    finally:
        _RECONCILED_COMMIT_CAPTURE.reset(token)


def _record_captured_commit(state: WritableState, result: dict[str, Any]) -> None:
    captured = _RECONCILED_COMMIT_CAPTURE.get()
    if captured is not None:
        captured.append(
            CapturedCommitOutcome(
                state_delta=extract_commit_state_delta(state),
                result=dict(result),
            )
        )


class CircuitState(StrEnum):
    """Per-instance primary-model circuit breaker states."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True, slots=True)
class ModelSelection:
    """Result of querying ModelCircuitBreaker before issuing an LLM call."""

    model_name: str
    is_primary: bool
    is_half_open_probe: bool = False


class ModelCircuitBreaker:
    """Per-instance circuit breaker routing primary model failures to AGENT_FALLBACK_MODEL.

    Opens after ``failure_threshold`` consecutive errors/timeouts within
    ``failure_window_seconds`` (default 5 in 60 s), routes to ``fallback_model`` for
    ``open_duration_seconds`` (default 120 s), then allows a single half-open probe.
    """

    def __init__(
        self,
        *,
        primary_model: str,
        fallback_model: str,
        failure_threshold: int = 5,
        failure_window_seconds: float = 60.0,
        open_duration_seconds: float = 120.0,
        capacity_open_duration_seconds: float = DEFAULT_CAPACITY_OPEN_DURATION_SECONDS,
        channel: str = "web",
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._primary_model = primary_model
        self._fallback_model = fallback_model
        self._failure_threshold = failure_threshold
        self._failure_window_seconds = failure_window_seconds
        self._open_duration_seconds = open_duration_seconds
        self._capacity_open_duration_seconds = capacity_open_duration_seconds
        self._active_open_duration_seconds = open_duration_seconds
        self._channel = channel
        self._monotonic_fn = monotonic_fn

        self._state: CircuitState = CircuitState.CLOSED
        self._failure_timestamps: deque[float] = deque()
        self._opened_at: float | None = None
        self._half_open_probe_in_flight = False

    @property
    def primary_model(self) -> str:
        """Configured primary model identifier."""
        return self._primary_model

    @property
    def fallback_model(self) -> str:
        """Configured fallback model identifier."""
        return self._fallback_model

    @property
    def channel(self) -> str:
        """Channel label emitted on circuit-breaker transitions ('web' or 'voice')."""
        return self._channel

    @property
    def state(self) -> CircuitState:
        """Current circuit breaker state."""
        return self._state

    def _prune_window(self, now: float) -> None:
        cutoff = now - self._failure_window_seconds
        while self._failure_timestamps and self._failure_timestamps[0] < cutoff:
            self._failure_timestamps.popleft()

    def _transition(self, new_state: CircuitState, *, reason: str) -> None:
        previous = self._state
        if previous == new_state:
            return
        self._state = new_state
        _circuit_transitions_counter.add(
            1,
            {
                "from_state": previous.value,
                "to_state": new_state.value,
                "reason": reason,
                "channel": self._channel,
            },
        )
        logger.warning(
            "model_circuit_breaker_transition",
            from_state=previous.value,
            to_state=new_state.value,
            primary_model=self._primary_model,
            fallback_model=self._fallback_model,
            reason=reason,
            channel=self._channel,
        )

    def select_model(self) -> ModelSelection:
        """Choose primary or fallback model according to current breaker state."""
        now = self._monotonic_fn()
        if self._state == CircuitState.CLOSED:
            return ModelSelection(model_name=self._primary_model, is_primary=True)

        if self._state == CircuitState.OPEN:
            if (
                self._opened_at is not None
                and (now - self._opened_at) >= self._active_open_duration_seconds
            ):
                self._transition(CircuitState.HALF_OPEN, reason="open_cooldown_elapsed")
                self._half_open_probe_in_flight = True
                return ModelSelection(
                    model_name=self._primary_model,
                    is_primary=True,
                    is_half_open_probe=True,
                )
            return ModelSelection(model_name=self._fallback_model, is_primary=False)

        # HALF_OPEN: allow only one concurrent probe; route other callers to fallback.
        if not self._half_open_probe_in_flight:
            self._half_open_probe_in_flight = True
            return ModelSelection(
                model_name=self._primary_model,
                is_primary=True,
                is_half_open_probe=True,
            )
        return ModelSelection(model_name=self._fallback_model, is_primary=False)

    def record_success(self, *, is_primary: bool) -> None:
        """Record a successful model call; closes a half-open breaker or resets failure streak."""
        if not is_primary:
            return
        self._failure_timestamps.clear()
        self._half_open_probe_in_flight = False
        if self._state == CircuitState.HALF_OPEN:
            self._opened_at = None
            self._active_open_duration_seconds = self._open_duration_seconds
            self._transition(CircuitState.CLOSED, reason="half_open_probe_succeeded")

    def release_probe_on_cancel(self, *, is_half_open_probe: bool) -> None:
        """Release the half-open probe slot if an outer turn cancels the probe mid-flight."""
        if is_half_open_probe and self._state == CircuitState.HALF_OPEN:
            self._half_open_probe_in_flight = False

    def record_capacity_failure(self, *, is_primary: bool) -> None:
        """Immediately open the breaker for ``capacity_open_duration_seconds`` on primary 429."""
        if not is_primary:
            return
        now = self._monotonic_fn()
        self._half_open_probe_in_flight = False
        self._opened_at = now
        self._active_open_duration_seconds = self._capacity_open_duration_seconds
        self._failure_timestamps.clear()
        self._transition(CircuitState.OPEN, reason="capacity_exhausted")

    def record_failure(self, *, is_primary: bool) -> None:
        """Record a primary model error or first-token timeout; opens breaker at threshold."""
        if not is_primary:
            return
        now = self._monotonic_fn()
        if self._state == CircuitState.HALF_OPEN:
            self._half_open_probe_in_flight = False
            self._opened_at = now
            self._active_open_duration_seconds = self._open_duration_seconds
            self._failure_timestamps.clear()
            self._transition(CircuitState.OPEN, reason="half_open_probe_failed")
            return

        self._prune_window(now)
        self._failure_timestamps.append(now)
        if len(self._failure_timestamps) >= self._failure_threshold:
            self._opened_at = now
            self._active_open_duration_seconds = self._open_duration_seconds
            self._failure_timestamps.clear()
            self._transition(CircuitState.OPEN, reason="failure_threshold_reached")


class CircuitBreakerLlm(BaseLlm):
    """ADK BaseLlm wrapper enforcing first-token timeout and per-instance model failover."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    primary_llm: BaseLlm
    fallback_llm: BaseLlm
    breaker: ModelCircuitBreaker
    first_token_timeout_seconds: float = Field(default=DEFAULT_FIRST_TOKEN_TIMEOUT_SECONDS, gt=0.0)
    fallback_first_token_timeout_seconds: float | None = Field(default=None, gt=0.0)

    def _timeout_for(self, *, is_primary: bool) -> float:
        if is_primary or self.fallback_first_token_timeout_seconds is None:
            return self.first_token_timeout_seconds
        return self.fallback_first_token_timeout_seconds

    async def _run_model_stream(
        self,
        *,
        target_llm: BaseLlm,
        request: LlmRequest,
        model_name: str,
        stream: bool,
        first_token_timeout_seconds: float,
    ) -> AsyncGenerator[LlmResponse]:
        """Stream from one target LLM, enforcing first-token timeout and logging traffic_type."""
        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("riverbend.model_id", model_name)

        last_traffic_type: str | None = None
        async with contextlib.aclosing(
            target_llm.generate_content_async(request, stream=stream)
        ) as agen:
            try:
                async with asyncio.timeout(first_token_timeout_seconds):
                    first_response = await anext(agen)
            except StopAsyncIteration:
                return

            record_answering_model(model_name)
            last_traffic_type = _extract_traffic_type(first_response) or last_traffic_type
            yield first_response

            async for response in agen:
                last_traffic_type = _extract_traffic_type(response) or last_traffic_type
                yield response

            if last_traffic_type is not None:
                logger.info(
                    "model_traffic_type",
                    model=model_name,
                    traffic_type=last_traffic_type,
                )

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        """Generate responses via primary or fallback model with immediate 429/timeout failover."""
        selection = self.breaker.select_model()
        target_llm = self.primary_llm if selection.is_primary else self.fallback_llm
        target_request = _clone_llm_request(llm_request, model_name=selection.model_name)
        target_timeout = self._timeout_for(is_primary=selection.is_primary)

        yielded_any = False
        recorded_outcome = False
        try:
            try:
                async with contextlib.aclosing(
                    self._run_model_stream(
                        target_llm=target_llm,
                        request=target_request,
                        model_name=selection.model_name,
                        stream=stream,
                        first_token_timeout_seconds=target_timeout,
                    )
                ) as model_stream:
                    async for response in model_stream:
                        yielded_any = True
                        yield response
            except Exception as exc:
                if (
                    selection.is_primary
                    and not yielded_any
                    and (is_capacity_error(exc) or isinstance(exc, TimeoutError))
                ):
                    self.breaker.record_capacity_failure(is_primary=True)
                    recorded_outcome = True
                    fallback_model = self.breaker.fallback_model
                    fallback_request = _clone_llm_request(llm_request, model_name=fallback_model)
                    fallback_timeout = self._timeout_for(is_primary=False)
                    try:
                        async with contextlib.aclosing(
                            self._run_model_stream(
                                target_llm=self.fallback_llm,
                                request=fallback_request,
                                model_name=fallback_model,
                                stream=stream,
                                first_token_timeout_seconds=fallback_timeout,
                            )
                        ) as fallback_stream:
                            async for fb_response in fallback_stream:
                                yield fb_response
                    except Exception:
                        logger.warning(
                            "model_capacity_fallback",
                            from_model=self.breaker.primary_model,
                            to_model=fallback_model,
                            result="error",
                        )
                        raise
                    logger.warning(
                        "model_capacity_fallback",
                        from_model=self.breaker.primary_model,
                        to_model=fallback_model,
                        result="ok",
                    )
                    return

                self.breaker.record_failure(is_primary=selection.is_primary)
                recorded_outcome = True
                raise

            self.breaker.record_success(is_primary=selection.is_primary)
            recorded_outcome = True
        finally:
            if not recorded_outcome:
                self.breaker.release_probe_on_cancel(
                    is_half_open_probe=selection.is_half_open_probe
                )


async def run_with_turn_budget[T](
    coro: Awaitable[T],
    *,
    timeout_seconds: float = DEFAULT_TURN_TIMEOUT_SECONDS,
) -> T:
    """Execute a full conversation turn under a hard asyncio.timeout ceiling (30 s default)."""
    try:
        async with asyncio.timeout(timeout_seconds):
            return await coro
    except TimeoutError as exc:
        raise TurnTimeoutError(
            f"Conversation turn exceeded hard {timeout_seconds:.1f}s timeout budget."
        ) from exc


def _record_unknown_outcome(
    state: WritableState,
    pending: PendingAction,
    *,
    clock: Clock,
) -> dict[str, Any]:
    set_last_action_outcome(
        state,
        LastActionOutcome(
            action_type=pending.action_type,
            status="unknown",
            summary=(
                f"Submitted {pending.action_type.value} request; final confirmation is still "
                "pending verification."
            ),
            appointment_id=pending.args.appointment_id,
            occurred_at=clock.now(),
        ),
    )
    return {
        "status": "unknown",
        "action_type": pending.action_type.value,
        "code": AgentToolCode.OUTCOME_UNKNOWN.value,
        "retryable": True,
        "message": (
            "The scheduling request was sent, but its outcome could not be confirmed yet. "
            "Do not tell the patient it failed; retry or re-check their appointment."
        ),
    }


async def _reconcile_within_deadline(
    execute_fn: Callable[[], Awaitable[dict[str, Any]]],
    pending: PendingAction,
    *,
    clock: Clock,
    state: WritableState,
    deadline: float,
    poll_seconds: float,
    monotonic_fn: Callable[[], float],
) -> dict[str, Any]:
    """Retry a pending mutation with the exact same Idempotency-Key until confirmed or timeout."""
    while True:
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            _commit_reconciliations_counter.add(1, {"outcome": "grace_exhausted"})
            return _record_unknown_outcome(state, pending, clock=clock)

        sleep_for = min(poll_seconds, remaining)
        if sleep_for > 0:
            await asyncio.sleep(sleep_for)

        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            _commit_reconciliations_counter.add(1, {"outcome": "grace_exhausted"})
            return _record_unknown_outcome(state, pending, clock=clock)

        _commit_reconciliations_counter.add(1, {"outcome": "retry"})
        try:
            async with asyncio.timeout(remaining):
                result = await execute_fn()
        except TimeoutError:
            _commit_reconciliations_counter.add(1, {"outcome": "grace_exhausted"})
            return _record_unknown_outcome(state, pending, clock=clock)

        if result.get("status") != "unknown":
            _commit_reconciliations_counter.add(1, {"outcome": str(result.get("status"))})
            return result


async def shielded_commit(  # noqa: C901
    execute_fn: Callable[[], Awaitable[dict[str, Any]]],
    *,
    pending: PendingAction,
    clock: Clock,
    state: WritableState,
    grace_seconds: float = DEFAULT_COMMIT_GRACE_SECONDS,
    reconcile_poll_seconds: float = DEFAULT_RECONCILE_POLL_SECONDS,
    reraise_cancel: bool = True,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Shield an in-flight commit coroutine from outer turn cancellation and reconcile unknowns."""

    async def _run_once() -> dict[str, Any]:
        return await execute_fn()

    commit_task: asyncio.Task[dict[str, Any]] = asyncio.create_task(_run_once())
    cancelled_externally = False
    first_result: dict[str, Any] | None = None

    try:
        first_result = await asyncio.shield(commit_task)
    except asyncio.CancelledError:
        cancelled_externally = True

    if cancelled_externally:
        grace_deadline = monotonic_fn() + grace_seconds
        try:
            remaining = max(0.0, grace_deadline - monotonic_fn())
            async with asyncio.timeout(remaining):
                first_result = await commit_task
        except TimeoutError:
            if not commit_task.done():
                commit_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await commit_task
            _commit_reconciliations_counter.add(1, {"outcome": "grace_exhausted_after_cancel"})
            unknown_res = _record_unknown_outcome(state, pending, clock=clock)
            _record_captured_commit(state, unknown_res)
            if reraise_cancel:
                raise asyncio.CancelledError from None
            return unknown_res
        except BaseException:
            if not commit_task.done():
                commit_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await commit_task
            raise

        if first_result is not None and first_result.get("status") == "unknown":
            first_result = await _reconcile_within_deadline(
                execute_fn,
                pending,
                clock=clock,
                state=state,
                deadline=grace_deadline,
                poll_seconds=reconcile_poll_seconds,
                monotonic_fn=monotonic_fn,
            )

        if first_result is not None:
            _record_captured_commit(state, first_result)

        if reraise_cancel:
            raise asyncio.CancelledError
        return first_result

    if first_result is not None and first_result.get("status") != "unknown":
        return first_result

    # Normal execution returned unknown (e.g. 409 idempotency_in_progress or transient timeout):
    # reconcile within the grace window using the exact same Idempotency-Key.
    grace_deadline = monotonic_fn() + grace_seconds
    return await _reconcile_within_deadline(
        execute_fn,
        pending,
        clock=clock,
        state=state,
        deadline=grace_deadline,
        poll_seconds=reconcile_poll_seconds,
        monotonic_fn=monotonic_fn,
    )


async def shielded_execute_pending_action(
    pending: PendingAction,
    *,
    deps: ToolDependencies,
    state: WritableState,
    grace_seconds: float = DEFAULT_COMMIT_GRACE_SECONDS,
    reconcile_poll_seconds: float = DEFAULT_RECONCILE_POLL_SECONDS,
    reraise_cancel: bool = True,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Shield ``execute_pending_action`` from outer turn cancellation and reconcile unknowns."""
    from riverbend_agent.tools.commit import execute_pending_action

    # One cache per commit: retries reuse the first attempt's verification token (F-03).
    token_cache: dict[UUID, str] = {}
    return await shielded_commit(
        lambda: execute_pending_action(pending, deps=deps, state=state, token_cache=token_cache),
        pending=pending,
        clock=deps.clock,
        state=state,
        grace_seconds=grace_seconds,
        reconcile_poll_seconds=reconcile_poll_seconds,
        reraise_cancel=reraise_cancel,
        monotonic_fn=monotonic_fn,
    )
