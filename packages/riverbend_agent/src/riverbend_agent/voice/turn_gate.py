"""Per-turn safety, readback, deadline, and output-contract gate wrapping the voice LLM."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from opentelemetry import trace
from pydantic import ConfigDict, PrivateAttr

from riverbend_agent.adk_callbacks.metrics import (
    llm_limit_counter,
    record_screening_metrics,
    record_unoffered_times,
    turn_limit_counter,
)
from riverbend_agent.clock import Clock
from riverbend_agent.config import AgentSettings
from riverbend_agent.instructions import InstructionProvider
from riverbend_agent.policy.guards import check_llm_call_limit, clean_lookup_args
from riverbend_agent.policy.redaction import StreamingOutputRedactor, redact_output
from riverbend_agent.policy.screening import (
    ScreeningAction,
    ScreeningResult,
    matches_tier1_acute_crisis,
)
from riverbend_agent.policy.spoken import action_readback, lookup_readback, outcome_text
from riverbend_agent.policy.voice_messages import (
    VOICE_EMERGENCY_MESSAGE,
    VOICE_OFF_TOPIC_MESSAGE,
    VOICE_REASK_MESSAGE,
    VOICE_STEP_LIMIT_MESSAGE,
    VOICE_TROUBLE_MESSAGE,
    VOICE_TURN_LIMIT_MESSAGE,
)
from riverbend_agent.policy.voice_turns import (
    ReadbackKind,
    TurnVerdict,
    VoiceTurnState,
    lookup_key,
)
from riverbend_agent.resilience import CircuitBreakerLlm, record_answering_model
from riverbend_agent.state import get_pending_action
from riverbend_agent.voice.history import (
    ClassifiedRequest,
    IndexedFunctionResponse,
    RequestKind,
    classify_request,
    clean_markers_for_model,
    find_matching_function_call_args,
    iter_function_responses,
    repair_tool_order,
)
from riverbend_agent.voice.hooks import VoiceTurnHooks
from riverbend_agent.voice.screening import VoiceTurnScreener
from riverbend_contracts import PendingActionType

logger = structlog.get_logger(__name__)

_DONE = object()
_SCREENING_DEADLINE_MARGIN_SECONDS = 0.5


@dataclass(frozen=True, slots=True)
class _TextEvent:
    text: str


@dataclass(frozen=True, slots=True)
class _CallEvent:
    response: LlmResponse


@dataclass(frozen=True, slots=True)
class _ErrorEvent:
    exc: Exception


@dataclass(frozen=True, slots=True)
class _LastCodeReply:
    text: str
    readback_kind: ReadbackKind | None = None
    readback_key: str | None = None
    action_type: PendingActionType | None = None
    is_outcome: bool = False


@dataclass(frozen=True, slots=True)
class _RequestContext:
    original_request: LlmRequest
    repaired: list[types.Content]
    model_contents: list[types.Content]
    classified: ClassifiedRequest
    responses: list[IndexedFunctionResponse]
    request_started: float


@dataclass(slots=True)
class _DeadlineTracker:
    slow_deadline: float
    hard_deadline: float
    turn_deadline: float
    slow_fired: bool = False


@dataclass(slots=True)
class _StreamState:
    redactor: StreamingOutputRedactor = field(default_factory=StreamingOutputRedactor)
    spoken_parts: list[str] = field(default_factory=list)
    released_any: bool = False
    pending_unheard: str | None = None

    def pop_unheard_response(self) -> LlmResponse | None:
        if self.pending_unheard is None:
            return None
        safe_prefix = f"{redact_output(self.pending_unheard)} "
        self.pending_unheard = None
        self.released_any = True
        self.spoken_parts.append(safe_prefix)
        return _partial_text_response(safe_prefix)


def _partial_text_response(text: str) -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part.from_text(text=text)]),
        partial=True,
    )


def _non_thought_text(parts: list[types.Part]) -> str:
    return "".join(part.text for part in parts if part.text and not part.thought)


async def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


def _events_for_final_response(
    response: LlmResponse,
    parts: list[types.Part],
    *,
    saw_partial_text: bool,
) -> list[object]:
    events: list[object] = []
    if not saw_partial_text:
        text = _non_thought_text(parts)
        if text:
            events.append(_TextEvent(text))
    call_parts = [part for part in parts if part.function_call is not None]
    if call_parts:
        if len(call_parts) > 1:
            logger.info(
                "voice_gate_dropped_parallel_tool_calls",
                dropped_count=len(call_parts) - 1,
            )
        trimmed = response.model_copy(
            update={
                "content": types.Content(role="model", parts=[call_parts[0]]),
                "partial": False,
            }
        )
        events.append(_CallEvent(trimmed))
    return events


async def _pump_model(
    inner: BaseLlm,
    request: LlmRequest,
    queue: asyncio.Queue[object],
) -> None:
    """Read inner LLM stream into ``queue``, skipping thoughts and trimming parallel tool calls."""
    saw_partial_text = False
    recorded_model = isinstance(inner, CircuitBreakerLlm)
    try:
        async with contextlib.aclosing(inner.generate_content_async(request, stream=True)) as gen:
            async for response in gen:
                if response.error_code:
                    await queue.put(_ErrorEvent(RuntimeError(f"model_error:{response.error_code}")))
                    return
                if not recorded_model:
                    record_answering_model(response.model_version or inner.model)
                    recorded_model = True
                parts = response.content.parts if response.content else None
                if not parts:
                    continue
                if response.partial:
                    text = _non_thought_text(parts)
                    if text:
                        saw_partial_text = True
                        await queue.put(_TextEvent(text))
                    continue
                for ev in _events_for_final_response(
                    response, parts, saw_partial_text=saw_partial_text
                ):
                    await queue.put(ev)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await queue.put(_ErrorEvent(exc))
    else:
        await queue.put(_DONE)


def _parse_action_type(raw: object) -> PendingActionType | None:
    if not isinstance(raw, str):
        return None
    try:
        return PendingActionType(raw)
    except ValueError:
        return None


def _clean_lookup_args(args: Mapping[str, Any]) -> tuple[str | None, str | None, date | None]:
    cleaned = clean_lookup_args(
        code=args.get("confirmation_code"),
        name=args.get("patient_name"),
        dob=args.get("patient_dob"),
    )
    return (
        cleaned.code or None,
        cleaned.name or None,
        cleaned.dob,
    )


class VoiceTurnGate(BaseLlm):
    """Per-turn model wrapper for CascadeLive enforcing safety, readbacks, and deadlines."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    _inner: BaseLlm = PrivateAttr()
    _settings: AgentSettings = PrivateAttr()
    _turn: VoiceTurnState = PrivateAttr()
    _hooks: VoiceTurnHooks = PrivateAttr()
    _screener: VoiceTurnScreener = PrivateAttr()
    _instruction_provider: InstructionProvider = PrivateAttr()
    _clock: Clock = PrivateAttr()
    _clinic_tz: ZoneInfo = PrivateAttr()
    _monotonic: Callable[[], float] = PrivateAttr()
    _seen_fr_keys: set[str] = PrivateAttr(default_factory=set)
    _action_types: dict[str, PendingActionType] = PrivateAttr(default_factory=dict)
    _last_turn_prior_count: int | None = PrivateAttr(default=None)
    _last_code_reply: _LastCodeReply | None = PrivateAttr(default=None)
    _turn_started_at: float | None = PrivateAttr(default=None)
    _released_output_this_turn: bool = PrivateAttr(default=False)

    def __init__(
        self,
        *,
        inner: BaseLlm,
        settings: AgentSettings,
        turn: VoiceTurnState,
        hooks: VoiceTurnHooks,
        screener: VoiceTurnScreener,
        instruction_provider: InstructionProvider,
        clock: Clock,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(model=inner.model)
        self._inner = inner
        self._settings = settings
        self._turn = turn
        self._hooks = hooks
        self._screener = screener
        self._instruction_provider = instruction_provider
        self._clock = clock
        self._clinic_tz = ZoneInfo(settings.clinic_time_zone)
        self._monotonic = monotonic_fn

    def _today(self) -> date:
        return self._clock.now().astimezone(self._clinic_tz).date()

    def _build_model_request(
        self,
        ctx: _RequestContext,
        *,
        refusal_directive: str | None = None,
    ) -> LlmRequest:
        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute(
                "riverbend.instruction_hash",
                self._instruction_provider.instruction_hash,
            )
        config = (
            ctx.original_request.config.model_copy()
            if ctx.original_request.config is not None
            else types.GenerateContentConfig()
        )
        dynamic_context = self._instruction_provider.render_context(
            self._turn.session_state,
            refusal_directive=refusal_directive,
        )
        existing = config.system_instruction if isinstance(config.system_instruction, str) else ""
        config.system_instruction = (
            f"{existing}\n\n{dynamic_context}" if existing else dynamic_context
        )
        return ctx.original_request.model_copy(
            update={"config": config, "contents": list(ctx.model_contents)}
        )

    def _record_background_response(self, item: IndexedFunctionResponse) -> None:
        today = self._today()
        resp = item.response
        if item.name == "commit_pending_action" and resp.get("status") in ("ok", "unknown"):
            raw = outcome_text(resp, today=today)
            if raw is not None:
                self._turn.set_outcome(redact_output(raw), None)
            return
        if item.name.startswith("propose_") and resp.get("status") == "pending_confirmation":
            pending_id = str(resp.get("pending_action_id", "")).strip()
            action_type = _parse_action_type(resp.get("action_type"))
            if action_type is not None and pending_id:
                self._action_types[pending_id] = action_type
            text = redact_output(action_readback(resp, today=today))
            self._turn.offer_readback(
                ReadbackKind.ACTION,
                pending_id,
                text,
                0,
                action_type=action_type,
            )
            self._turn.suspend_readback()

    def _record_unseen_responses(
        self,
        ctx: _RequestContext,
        *,
        skip_content_index: int | None = None,
    ) -> None:
        for item in ctx.responses:
            if item.key in self._seen_fr_keys:
                continue
            if skip_content_index is not None and item.content_index == skip_content_index:
                continue
            self._seen_fr_keys.add(item.key)
            self._record_background_response(item)

    def _make_deadlines(self, request_started: float) -> _DeadlineTracker:
        turn_start = self._turn_started_at if self._turn_started_at is not None else request_started
        slow = request_started + self._settings.voice_first_token_timeout_seconds
        reply = request_started + self._settings.voice_reply_deadline_seconds
        turn_limit = turn_start + self._settings.turn_timeout_seconds
        return _DeadlineTracker(
            slow_deadline=slow,
            hard_deadline=min(reply, turn_limit),
            turn_deadline=turn_limit,
        )

    def _emit_fixed(self, reply: _LastCodeReply) -> LlmResponse:
        self._last_code_reply = reply
        safe = redact_output(reply.text)
        self._record_spoken_times(safe)
        return _partial_text_response(safe)

    def _record_spoken_times(self, text: str) -> None:
        record_unoffered_times(
            text,
            self._turn.session_state,
            now=self._clock.now(),
            time_zone=self._clinic_tz,
        )

    def _fail_before_output(self) -> LlmResponse:
        self._turn.fail_turn(spoke=self._released_output_this_turn)
        self._last_turn_prior_count = None
        return self._emit_fixed(_LastCodeReply(text=VOICE_TROUBLE_MESSAGE))

    def _claim_llm_call(self) -> bool:
        self._turn.llm_calls += 1
        decision = check_llm_call_limit(
            current_llm_calls=self._turn.llm_calls,
            max_llm_calls=self._settings.max_llm_calls_per_turn,
        )
        if not decision.allowed:
            llm_limit_counter.add(1)
            logger.warning(
                "agent_llm_call_limit_exceeded",
                call_num=self._turn.llm_calls,
                max_llm_calls=self._settings.max_llm_calls_per_turn,
            )
            return False
        return True

    async def _await_with_deadlines[T](
        self,
        task: asyncio.Task[T],
        deadlines: _DeadlineTracker,
    ) -> T:
        while True:
            now = self._monotonic()
            if now >= deadlines.hard_deadline:
                raise TimeoutError
            if not deadlines.slow_fired and now >= deadlines.slow_deadline:
                deadlines.slow_fired = True
                self._hooks.on_slow_reply()
            next_stop = (
                min(deadlines.slow_deadline, deadlines.hard_deadline)
                if not deadlines.slow_fired
                else deadlines.hard_deadline
            )
            done, _ = await asyncio.wait([task], timeout=max(0.0, next_stop - now))
            if task in done:
                return task.result()

    async def _run_screen_waiter(self, text: str) -> ScreeningResult:
        waiter = asyncio.create_task(self._screener.screen(text))
        try:
            return await waiter
        finally:
            await _cancel_task(waiter)

    def _record_tier1_emergency(self) -> None:
        record_screening_metrics(
            ScreeningResult(
                action=ScreeningAction.SHORT_CIRCUIT_EMERGENCY,
                tier="tier1_acute_lexicon",
                short_circuit_message=VOICE_EMERGENCY_MESSAGE,
                fail_closed=False,
            )
        )

    def _code_reply_for_tool_result(
        self,
        ctx: _RequestContext,
        item: IndexedFunctionResponse,
    ) -> _LastCodeReply | None:
        today = self._today()
        reply_id = self._hooks.current_reply_id()
        resp = item.response
        status = resp.get("status")

        if item.name.startswith("propose_") and status == "pending_confirmation":
            return self._offer_action_reply(resp, today=today, reply_id=reply_id)

        if (
            item.name == "commit_pending_action"
            and status == "blocked"
            and resp.get("reason") == "readback_required"
        ):
            return self._reread_action_reply(ctx, item, reply_id=reply_id)

        if item.name == "commit_pending_action" and status in ("ok", "unknown"):
            raw = outcome_text(resp, today=today)
            if raw is None:
                return None
            text = redact_output(raw)
            self._turn.set_outcome(text, reply_id)
            return _LastCodeReply(text=text, is_outcome=True)

        if (
            item.name == "verify_patient"
            and status == "blocked"
            and resp.get("reason") == "lookup_readback_required"
        ):
            return self._offer_lookup_reply(ctx, item, reply_id=reply_id)

        return None

    def _offer_action_reply(
        self,
        resp: Mapping[str, Any],
        *,
        today: date,
        reply_id: int,
    ) -> _LastCodeReply:
        pending_id = str(resp.get("pending_action_id", "")).strip()
        action_type = _parse_action_type(resp.get("action_type"))
        if action_type is not None and pending_id:
            self._action_types[pending_id] = action_type
        text = redact_output(action_readback(resp, today=today))
        self._turn.offer_readback(
            ReadbackKind.ACTION, pending_id, text, reply_id, action_type=action_type
        )
        return _LastCodeReply(
            text=text,
            readback_kind=ReadbackKind.ACTION,
            readback_key=pending_id,
            action_type=action_type,
        )

    def _offer_lookup_reply(
        self,
        ctx: _RequestContext,
        item: IndexedFunctionResponse,
        *,
        reply_id: int,
    ) -> _LastCodeReply:
        fc_args = find_matching_function_call_args(
            ctx.repaired,
            response_index=item.content_index,
            call_id=item.call_id,
            name=item.name,
        )
        code, name, dob = _clean_lookup_args(fc_args)
        key = lookup_key(code=code, name=name, dob=dob)
        text = redact_output(
            lookup_readback(
                code=code,
                name=name,
                dob=dob,
                caller_texts=self._turn.caller_texts,
            )
        )
        self._turn.offer_readback(ReadbackKind.LOOKUP, key, text, reply_id)
        return _LastCodeReply(
            text=text,
            readback_kind=ReadbackKind.LOOKUP,
            readback_key=key,
        )

    def _reread_action_reply(
        self,
        ctx: _RequestContext,
        item: IndexedFunctionResponse,
        *,
        reply_id: int,
    ) -> _LastCodeReply | None:
        fc_args = find_matching_function_call_args(
            ctx.repaired,
            response_index=item.content_index,
            call_id=item.call_id,
            name=item.name,
        )
        pending_id = str(fc_args.get("pending_action_id", "")).strip()
        if not pending_id and self._turn.session_state is not None:
            pending = get_pending_action(self._turn.session_state)
            if pending is not None:
                pending_id = pending.pending_action_id
        saved = self._turn.readback_text(ReadbackKind.ACTION, pending_id)
        if saved is None:
            return None
        action_type = self._action_types.get(pending_id)
        if action_type is None and self._turn.session_state is not None:
            pending = get_pending_action(self._turn.session_state)
            if pending is not None and pending.pending_action_id == pending_id:
                action_type = pending.action_type
        text = redact_output(saved)
        self._turn.offer_readback(
            ReadbackKind.ACTION, pending_id, text, reply_id, action_type=action_type
        )
        return _LastCodeReply(
            text=text,
            readback_kind=ReadbackKind.ACTION,
            readback_key=pending_id,
            action_type=action_type,
        )

    def _start_emergency_during_tool(self, text: str, request_started: float) -> LlmResponse:
        self._turn.begin_turn(text, is_new=True)
        self._turn_started_at = request_started
        self._released_output_this_turn = False
        self._last_turn_prior_count = None
        if self._turn.turn > self._settings.voice_max_turns:
            self._hooks.on_turn_limit()
        return self._emit_fixed(_LastCodeReply(text=VOICE_EMERGENCY_MESSAGE))

    async def _handle_tool_running(self, ctx: _RequestContext) -> AsyncGenerator[LlmResponse]:
        text = ctx.classified.caller_text
        if matches_tier1_acute_crisis(text):
            self._record_tier1_emergency()
            yield self._start_emergency_during_tool(text, ctx.request_started)
            return
        result = await self._run_screen_waiter(text)
        if result.action == ScreeningAction.SHORT_CIRCUIT_EMERGENCY:
            record_screening_metrics(result)
            yield self._start_emergency_during_tool(text, ctx.request_started)

    async def _handle_caller_turn(self, ctx: _RequestContext) -> AsyncGenerator[LlmResponse]:
        text = ctx.classified.caller_text
        is_new = self._last_turn_prior_count != ctx.classified.prior_caller_text_count
        verdict = self._turn.begin_turn(text, is_new=is_new)
        if is_new:
            self._turn_started_at = ctx.request_started
            self._released_output_this_turn = False
            self._last_turn_prior_count = ctx.classified.prior_caller_text_count

        over_limit = self._turn.turn > self._settings.voice_max_turns
        if matches_tier1_acute_crisis(text):
            self._record_tier1_emergency()
            if over_limit:
                self._hooks.on_turn_limit()
            yield self._emit_fixed(_LastCodeReply(text=VOICE_EMERGENCY_MESSAGE))
            return

        if over_limit:
            result = await self._run_screen_waiter(text)
            record_screening_metrics(result)
            self._hooks.on_turn_limit()
            if result.action == ScreeningAction.SHORT_CIRCUIT_EMERGENCY:
                yield self._emit_fixed(_LastCodeReply(text=VOICE_EMERGENCY_MESSAGE))
                return
            turn_limit_counter.add(1)
            yield self._emit_fixed(_LastCodeReply(text=VOICE_TURN_LIMIT_MESSAGE))
            return

        if verdict is TurnVerdict.REASK:
            yield self._emit_fixed(_LastCodeReply(text=VOICE_REASK_MESSAGE))
            return

        async with contextlib.aclosing(self._screen_and_stream(ctx, text)) as responses:
            async for resp in responses:
                yield resp

    async def _handle_tool_result(self, ctx: _RequestContext) -> AsyncGenerator[LlmResponse]:
        if self._hooks.caller_is_speaking():
            self._hooks.on_reply_deferred()
            return
        last_item = next(
            (
                r
                for r in reversed(ctx.responses)
                if r.content_index == ctx.classified.tool_response_index
            ),
            None,
        )
        if last_item is not None:
            self._seen_fr_keys.add(last_item.key)
            fixed = self._code_reply_for_tool_result(ctx, last_item)
            if fixed is not None:
                yield self._emit_fixed(fixed)
                return
        async with contextlib.aclosing(self._run_model_only(ctx)) as responses:
            async for resp in responses:
                yield resp

    async def _handle_resume(self, ctx: _RequestContext) -> AsyncGenerator[LlmResponse]:
        if self._last_code_reply is not None:
            saved = self._last_code_reply
            reply_id = self._hooks.current_reply_id()
            if saved.readback_kind is not None and saved.readback_key is not None:
                self._turn.offer_readback(
                    saved.readback_kind,
                    saved.readback_key,
                    saved.text,
                    reply_id,
                    action_type=saved.action_type,
                )
            if saved.is_outcome:
                self._turn.set_outcome(saved.text, reply_id)
            yield self._emit_fixed(saved)
            return
        async with contextlib.aclosing(self._run_model_only(ctx)) as responses:
            async for resp in responses:
                yield resp

    async def _run_model_only(
        self,
        ctx: _RequestContext,
        *,
        refusal_directive: str | None = None,
        unheard_outcome: str | None = None,
        deadlines: _DeadlineTracker | None = None,
    ) -> AsyncGenerator[LlmResponse]:
        if not self._claim_llm_call():
            yield self._emit_fixed(_LastCodeReply(text=VOICE_STEP_LIMIT_MESSAGE))
            return
        active_deadlines = deadlines or self._make_deadlines(ctx.request_started)
        queue: asyncio.Queue[object] = asyncio.Queue()
        request = self._build_model_request(ctx, refusal_directive=refusal_directive)
        model_task = asyncio.create_task(_pump_model(self._inner, request, queue))
        try:
            async with contextlib.aclosing(
                self._consume_model_queue(
                    model_task,
                    queue,
                    deadlines=active_deadlines,
                    unheard_outcome=unheard_outcome,
                )
            ) as responses:
                async for resp in responses:
                    yield resp
        finally:
            await _cancel_task(model_task)

    async def _screen_capped_caller_turn(self, text: str) -> LlmResponse:
        result = await self._run_screen_waiter(text)
        record_screening_metrics(result)
        if result.action == ScreeningAction.SHORT_CIRCUIT_EMERGENCY:
            return self._emit_fixed(_LastCodeReply(text=VOICE_EMERGENCY_MESSAGE))
        return self._emit_fixed(_LastCodeReply(text=VOICE_STEP_LIMIT_MESSAGE))

    async def _finish_screening_after_deadline(
        self,
        screen_task: asyncio.Task[ScreeningResult],
        *,
        screen_started: float,
    ) -> LlmResponse:
        """Wait boundedly for an already-started screening task after the reply deadline."""
        deadline = (
            screen_started
            + self._settings.screening_timeout_seconds
            + _SCREENING_DEADLINE_MARGIN_SECONDS
        )
        remaining = max(0.0, deadline - self._monotonic())
        done, _ = await asyncio.wait([screen_task], timeout=remaining)
        if screen_task not in done:
            await _cancel_task(screen_task)
            logger.warning(
                "voice_gate_screening_deadline_exceeded",
                screening_timeout_seconds=self._settings.screening_timeout_seconds,
            )
            return self._emit_fixed(_LastCodeReply(text=VOICE_EMERGENCY_MESSAGE))

        screening_result = screen_task.result()
        record_screening_metrics(screening_result)
        if screening_result.action == ScreeningAction.SHORT_CIRCUIT_EMERGENCY:
            return self._emit_fixed(_LastCodeReply(text=VOICE_EMERGENCY_MESSAGE))
        return self._fail_before_output()

    async def _screen_and_stream(
        self,
        ctx: _RequestContext,
        text: str,
    ) -> AsyncGenerator[LlmResponse]:
        if not self._claim_llm_call():
            yield await self._screen_capped_caller_turn(text)
            return

        deadlines = self._make_deadlines(ctx.request_started)
        queue: asyncio.Queue[object] = asyncio.Queue()
        model_req = self._build_model_request(ctx)
        screen_started = self._monotonic()
        screen_task = asyncio.create_task(self._screener.screen(text))
        model_task = asyncio.create_task(_pump_model(self._inner, model_req, queue))
        try:
            try:
                screening_result = await self._await_with_deadlines(screen_task, deadlines)
            except TimeoutError:
                await _cancel_task(model_task)
                yield await self._finish_screening_after_deadline(
                    screen_task,
                    screen_started=screen_started,
                )
                return

            record_screening_metrics(screening_result)
            if screening_result.action == ScreeningAction.SHORT_CIRCUIT_EMERGENCY:
                await _cancel_task(model_task)
                yield self._emit_fixed(_LastCodeReply(text=VOICE_EMERGENCY_MESSAGE))
                return
            if screening_result.action == ScreeningAction.BLOCK_INJECTION:
                await _cancel_task(model_task)
                yield self._emit_fixed(_LastCodeReply(text=VOICE_OFF_TOPIC_MESSAGE))
                return

            unheard = self._turn.take_unheard_outcome(self._hooks.current_reply_id())
            if screening_result.action == ScreeningAction.REFUSE_MEDICAL_ADVICE:
                await _cancel_task(model_task)
                async with contextlib.aclosing(
                    self._run_model_only(
                        ctx,
                        refusal_directive=screening_result.medical_advice_directive,
                        unheard_outcome=unheard,
                        deadlines=deadlines,
                    )
                ) as retry_responses:
                    async for resp in retry_responses:
                        yield resp
                return

            async with contextlib.aclosing(
                self._consume_model_queue(
                    model_task,
                    queue,
                    deadlines=deadlines,
                    unheard_outcome=unheard,
                )
            ) as responses:
                async for resp in responses:
                    yield resp
        finally:
            await _cancel_task(screen_task)
            await _cancel_task(model_task)

    async def _next_queue_item(
        self,
        queue: asyncio.Queue[object],
        *,
        deadlines: _DeadlineTracker,
        released_any: bool,
    ) -> object:
        get_task = asyncio.create_task(queue.get())
        try:
            if not released_any:
                return await self._await_with_deadlines(get_task, deadlines)
            remaining = max(0.0, deadlines.turn_deadline - self._monotonic())
            async with asyncio.timeout(remaining):
                return await get_task
        finally:
            await _cancel_task(get_task)

    def _responses_for_text(self, state: _StreamState, text: str) -> list[LlmResponse]:
        out: list[LlmResponse] = []
        self._last_code_reply = None
        prefix = state.pop_unheard_response()
        if prefix is not None:
            self._released_output_this_turn = True
            out.append(prefix)
        safe = state.redactor.feed(text)
        if safe:
            state.released_any = True
            self._released_output_this_turn = True
            state.spoken_parts.append(safe)
            out.append(_partial_text_response(safe))
        return out

    def _responses_for_call(self, state: _StreamState, call_resp: LlmResponse) -> list[LlmResponse]:
        out: list[LlmResponse] = []
        self._last_code_reply = None
        prefix = state.pop_unheard_response()
        if prefix is not None:
            self._released_output_this_turn = True
            out.append(prefix)
        flushed = state.redactor.flush()
        if flushed:
            state.released_any = True
            self._released_output_this_turn = True
            state.spoken_parts.append(flushed)
            out.append(_partial_text_response(flushed))
        self._released_output_this_turn = True
        self._hooks.on_tool_requested()
        out.append(call_resp)
        self._record_spoken_times("".join(state.spoken_parts))
        return out

    def _responses_for_done(self, state: _StreamState) -> list[LlmResponse]:
        out: list[LlmResponse] = []
        prefix = state.pop_unheard_response()
        if prefix is not None:
            self._released_output_this_turn = True
            out.append(prefix)
        flushed = state.redactor.flush()
        if flushed:
            self._last_code_reply = None
            self._released_output_this_turn = True
            state.spoken_parts.append(flushed)
            out.append(_partial_text_response(flushed))
        self._record_spoken_times("".join(state.spoken_parts))
        return out

    def _responses_for_error(self, state: _StreamState, exc: Exception) -> list[LlmResponse]:
        if state.released_any:
            self._turn.fail_turn(spoke=True)
            self._last_turn_prior_count = None
            raise exc
        out: list[LlmResponse] = []
        prefix = state.pop_unheard_response()
        if prefix is not None:
            self._released_output_this_turn = True
            out.append(prefix)
        out.append(self._fail_before_output())
        return out

    async def _consume_model_queue(
        self,
        model_task: asyncio.Task[None],
        queue: asyncio.Queue[object],
        *,
        deadlines: _DeadlineTracker,
        unheard_outcome: str | None,
    ) -> AsyncGenerator[LlmResponse]:
        state = _StreamState(pending_unheard=unheard_outcome)
        while True:
            try:
                item = await self._next_queue_item(
                    queue,
                    deadlines=deadlines,
                    released_any=state.released_any,
                )
            except TimeoutError as exc:
                await _cancel_task(model_task)
                for resp in self._responses_for_error(state, exc):
                    yield resp
                return

            if item is _DONE:
                for resp in self._responses_for_done(state):
                    yield resp
                return
            if isinstance(item, _ErrorEvent):
                await _cancel_task(model_task)
                for resp in self._responses_for_error(state, item.exc):
                    yield resp
                return
            if isinstance(item, _TextEvent):
                for resp in self._responses_for_text(state, item.text):
                    yield resp
                continue
            if isinstance(item, _CallEvent):
                for resp in self._responses_for_call(state, item.response):
                    yield resp
                return

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        """Prepare request, classify turn kind, enforce safety/readbacks/deadlines, stream out."""
        _ = stream
        request_started = self._monotonic()
        repaired = repair_tool_order(llm_request.contents or [])
        model_contents = clean_markers_for_model(
            repaired,
            resume_marker=self._turn.resume_marker,
        )
        classified = classify_request(repaired, resume_marker=self._turn.resume_marker)
        responses = iter_function_responses(repaired)
        ctx = _RequestContext(
            original_request=llm_request,
            repaired=repaired,
            model_contents=model_contents,
            classified=classified,
            responses=responses,
            request_started=request_started,
        )

        skip_index = (
            classified.tool_response_index
            if classified.kind is RequestKind.TOOL_RESULT and not self._hooks.caller_is_speaking()
            else None
        )
        self._record_unseen_responses(ctx, skip_content_index=skip_index)

        if classified.kind is RequestKind.NOTHING:
            return
        if classified.kind is RequestKind.TOOL_RUNNING:
            handler = self._handle_tool_running(ctx)
        elif classified.kind is RequestKind.CALLER_TURN:
            handler = self._handle_caller_turn(ctx)
        elif classified.kind is RequestKind.TOOL_RESULT:
            handler = self._handle_tool_result(ctx)
        else:
            handler = self._handle_resume(ctx)
        async with contextlib.aclosing(handler) as out_stream:
            async for resp in out_stream:
                yield resp
