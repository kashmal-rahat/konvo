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

import structlog
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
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
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._primary_model = primary_model
        self._fallback_model = fallback_model
        self._failure_threshold = failure_threshold
        self._failure_window_seconds = failure_window_seconds
        self._open_duration_seconds = open_duration_seconds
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
            },
        )
        logger.warning(
            "model_circuit_breaker_transition",
            from_state=previous.value,
            to_state=new_state.value,
            primary_model=self._primary_model,
            fallback_model=self._fallback_model,
            reason=reason,
        )

    def select_model(self) -> ModelSelection:
        """Choose primary or fallback model according to current breaker state."""
        now = self._monotonic_fn()
        if self._state == CircuitState.CLOSED:
            return ModelSelection(model_name=self._primary_model, is_primary=True)

        if self._state == CircuitState.OPEN:
            if (
                self._opened_at is not None
                and (now - self._opened_at) >= self._open_duration_seconds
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
            self._transition(CircuitState.CLOSED, reason="half_open_probe_succeeded")

    def release_probe_on_cancel(self, *, is_half_open_probe: bool) -> None:
        """Release the half-open probe slot if an outer turn cancels the probe mid-flight."""
        if is_half_open_probe and self._state == CircuitState.HALF_OPEN:
            self._half_open_probe_in_flight = False

    def record_failure(self, *, is_primary: bool) -> None:
        """Record a primary model error or first-token timeout; opens breaker at threshold."""
        if not is_primary:
            return
        now = self._monotonic_fn()
        if self._state == CircuitState.HALF_OPEN:
            self._half_open_probe_in_flight = False
            self._opened_at = now
            self._failure_timestamps.clear()
            self._transition(CircuitState.OPEN, reason="half_open_probe_failed")
            return

        self._prune_window(now)
        self._failure_timestamps.append(now)
        if len(self._failure_timestamps) >= self._failure_threshold:
            self._opened_at = now
            self._failure_timestamps.clear()
            self._transition(CircuitState.OPEN, reason="failure_threshold_reached")


class CircuitBreakerLlm(BaseLlm):
    """ADK BaseLlm wrapper enforcing first-token timeout and per-instance model failover."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    primary_llm: BaseLlm
    fallback_llm: BaseLlm
    breaker: ModelCircuitBreaker
    first_token_timeout_seconds: float = Field(default=DEFAULT_FIRST_TOKEN_TIMEOUT_SECONDS, gt=0.0)

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        """Generate responses via primary or fallback model with first-token timeout enforcement."""
        selection = self.breaker.select_model()
        target_llm = self.primary_llm if selection.is_primary else self.fallback_llm

        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("riverbend.model_id", selection.model_name)

        agen = target_llm.generate_content_async(llm_request, stream=stream)
        recorded_outcome = False
        try:
            try:
                async with asyncio.timeout(self.first_token_timeout_seconds):
                    first_response = await anext(agen)
            except StopAsyncIteration:
                self.breaker.record_success(is_primary=selection.is_primary)
                recorded_outcome = True
                return
            except TimeoutError:
                self.breaker.record_failure(is_primary=selection.is_primary)
                recorded_outcome = True
                raise
            except Exception:
                self.breaker.record_failure(is_primary=selection.is_primary)
                recorded_outcome = True
                raise

            yield first_response

            try:
                async for response in agen:
                    yield response
            except Exception:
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
            with contextlib.suppress(Exception):
                await agen.aclose()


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


async def shielded_commit(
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

    return await shielded_commit(
        lambda: execute_pending_action(pending, deps=deps, state=state),
        pending=pending,
        clock=deps.clock,
        state=state,
        grace_seconds=grace_seconds,
        reconcile_poll_seconds=reconcile_poll_seconds,
        reraise_cancel=reraise_cancel,
        monotonic_fn=monotonic_fn,
    )
