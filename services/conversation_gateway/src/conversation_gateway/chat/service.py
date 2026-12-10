"""Chat turn orchestration: direct zero-LLM button commits, SSE streaming, and shielded writes."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import structlog
from google.adk.agents import LlmAgent, RunConfig
from google.adk.agents.run_config import StreamingMode  # type: ignore[attr-defined]
from google.adk.events import Event, EventActions
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService
from google.genai import types
from opentelemetry import trace

from conversation_gateway.chat.sse import format_sse_event
from conversation_gateway.config import GatewaySettings
from conversation_gateway.degraded import DegradedResponder
from conversation_gateway.observability.telemetry import current_trace_id
from conversation_gateway.persistence.session_lock import SessionLease, SessionLockStore
from conversation_gateway.security.masking import mask_history_text
from riverbend_agent.client import SchedulingApiClient
from riverbend_agent.clock import Clock
from riverbend_agent.pending import PendingAction, PendingActionSealer
from riverbend_agent.policy.guards import (
    ConfirmationSignal,
    check_commit_allowed,
    should_clear_stale_pending_action,
)
from riverbend_agent.policy.redaction import StreamingOutputRedactor, redact_output
from riverbend_agent.resilience import (
    CapturedCommitOutcome,
    capture_reconciled_commit,
    shielded_execute_pending_action,
)
from riverbend_agent.state import (
    LastActionOutcome,
    build_clear_pending_state_delta,
    build_decline_state_delta,
    build_temp_request_context_delta,
    extract_commit_state_delta,
    get_last_action_outcome,
    get_pending_action,
    set_last_action_outcome,
    set_temp_request_context,
)
from riverbend_agent.tools._common import ToolDependencies
from riverbend_contracts import (
    ChatActionEventInput,
    ChatActionEventType,
    ChatDoneSsePayload,
    ChatHistoryItem,
    ChatHistoryResponse,
    ChatSseEventType,
    ErrorCode,
    PendingActionType,
)

logger = structlog.get_logger(__name__)

_PROPOSE_TOOL_NAMES = frozenset(
    {
        "propose_booking",
        "propose_reschedule",
        "propose_cancellation",
        "propose_confirmation",
        "propose_replacement",
    }
)


@dataclass(frozen=True, slots=True)
class TurnRequestContext:
    """Per-request hashed metadata forwarded from gateway HTTP layer into a turn."""

    session_id: str
    session_ref_hash: str
    client_ip_hash: str


def _format_button_outcome_message(
    action_type: PendingActionType,
    result: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Build a deterministic patient-facing message and structured outcome metadata."""
    status = str(result.get("status", "error"))
    if status == "ok":
        if action_type == PendingActionType.BOOK:
            appt = result.get("appointment") or {}
            code = str(result.get("confirmation_code") or appt.get("confirmation_code") or "")
            type_name = str(appt.get("type_name") or "Appointment")
            display_time = str(appt.get("display_time") or "")
            msg = f"Booked: {type_name}, {display_time}. Confirmation code {code}."
            return msg, {
                "status": "succeeded",
                "action_type": action_type.value,
                "confirmation_code": code,
                "appointment_id": appt.get("id"),
            }
        if action_type == PendingActionType.RESCHEDULE:
            appt = result.get("appointment") or {}
            code = str(result.get("confirmation_code") or appt.get("confirmation_code") or "")
            type_name = str(appt.get("type_name") or "Appointment")
            display_time = str(appt.get("display_time") or "")
            msg = (
                f"Rescheduled: {type_name} to {display_time}. "
                f"Your confirmation code remains {code}."
            )
            return msg, {
                "status": "succeeded",
                "action_type": action_type.value,
                "confirmation_code": code,
                "appointment_id": appt.get("id"),
            }
        if action_type == PendingActionType.CANCEL:
            appt = result.get("appointment") or {}
            type_name = str(appt.get("type_name") or "Appointment")
            display_time = str(appt.get("display_time") or "")
            msg = f"Cancelled: {type_name} on {display_time}."
            return msg, {
                "status": "succeeded",
                "action_type": action_type.value,
                "appointment_id": appt.get("id"),
            }
        if action_type == PendingActionType.CONFIRM:
            appt = result.get("appointment") or {}
            type_name = str(appt.get("type_name") or "Appointment")
            display_time = str(appt.get("display_time") or "")
            msg = f"Confirmed attendance: {type_name} on {display_time}."
            return msg, {
                "status": "succeeded",
                "action_type": action_type.value,
                "appointment_id": appt.get("id"),
            }
        # REPLACE
        new_appt = result.get("new_appointment") or {}
        code = str(result.get("confirmation_code") or new_appt.get("confirmation_code") or "")
        type_name = str(new_appt.get("type_name") or "Appointment")
        display_time = str(new_appt.get("display_time") or "")
        msg = (
            f"Replaced: cancelled your previous appointment and booked {type_name}, "
            f"{display_time}. New confirmation code {code}."
        )
        return msg, {
            "status": "succeeded",
            "action_type": action_type.value,
            "confirmation_code": code,
            "appointment_id": new_appt.get("id"),
        }

    if status == "unknown":
        msg = (
            "Your scheduling request was submitted, but its final confirmation could not be "
            "verified right away. Please wait a moment and check your appointment status, "
            "or try confirming again—we will not double-book your request."
        )
        return msg, {
            "status": "unknown",
            "action_type": action_type.value,
            "code": str(result.get("code", "outcome_unknown")),
        }

    err_code = str(result.get("code", "error"))
    if err_code == ErrorCode.VERIFICATION_EXPIRED.value:
        msg = (
            "Your appointment verification has expired after 15 minutes. "
            "Please share your confirmation code (or full name and date of birth) "
            "to verify again and complete this change."
        )
    elif err_code in (ErrorCode.SLOT_EXPIRED.value, ErrorCode.SLOT_UNAVAILABLE.value):
        msg = (
            "That time slot is no longer available or has expired. "
            "Let me know what day or time works for you so we can pick a fresh open slot."
        )
    elif err_code == ErrorCode.PRECONDITION_FAILED.value:
        msg = (
            "Your appointment was updated since this change was prepared. "
            "Please ask me to look it up again so we can prepare a fresh confirmation."
        )
    else:
        msg = str(
            result.get(
                "message",
                "We could not complete that request. Please review the details and try again.",
            )
        )
    return msg, {
        "status": "failed",
        "action_type": action_type.value,
        "code": err_code,
    }


TurnOutcomeResult = Literal["ok", "timeout", "error", "cancelled", "session_expired"]

_DETERMINISTIC_BUSINESS_ERROR_CODES: frozenset[str] = frozenset(
    {
        ErrorCode.SLOT_EXPIRED.value,
        ErrorCode.SLOT_UNAVAILABLE.value,
        ErrorCode.SLOT_SCOPE_MISMATCH.value,
        ErrorCode.SLOT_IN_PAST.value,
        ErrorCode.INSUFFICIENT_LEAD_TIME.value,
        ErrorCode.INVALID_SLOT_ID.value,
        ErrorCode.CLINIC_CLOSED.value,
        ErrorCode.PATIENT_CONFLICT.value,
        ErrorCode.OUTSIDE_OFFICE_HOURS.value,
        ErrorCode.TYPE_CHANGE_NOT_ALLOWED.value,
        ErrorCode.INVALID_STATE.value,
        ErrorCode.PRECONDITION_FAILED.value,
        ErrorCode.VERIFICATION_EXPIRED.value,
        ErrorCode.VERIFICATION_FAILED.value,
        ErrorCode.VERIFICATION_LOCKED.value,
        ErrorCode.APPOINTMENT_NOT_FOUND.value,
        ErrorCode.VALIDATION_ERROR.value,
        ErrorCode.IDEMPOTENCY_KEY_REUSED.value,
        "invalid",
        "no_pending_action",
        "pending_action_expired",
        "pending_action_mismatch",
        "confirmation_required",
        "not_confirmed",
    }
)


def classify_commit_outcome(outcome_meta: Mapping[str, Any]) -> TurnOutcomeResult:
    """Classify a formatted commit outcome dict into a turn SLO outcome result."""
    status = str(outcome_meta.get("status", "")).lower()
    if status == "succeeded":
        return "ok"
    if status == "unknown":
        return "timeout"
    if status == "failed":
        code = str(outcome_meta.get("code", "")).lower()
        if code in _DETERMINISTIC_BUSINESS_ERROR_CODES:
            return "ok"
        return "error"
    return "error"


@dataclass
class _TurnOutcomeHolder:
    """Mutable typed outcome carrier passed into button turn sub-generators."""

    result: TurnOutcomeResult = "error"


@dataclass
class _TextTurnState:
    """Mutable per-turn state shared by `stream_text_turn` and its helpers."""

    session_ref_hash: str
    started: float
    turn_mode: str = "typed_text"
    redactor: StreamingOutputRedactor = field(default_factory=StreamingOutputRedactor)
    saw_partial_text_in_step: bool = False
    first_token_logged: bool = False
    proposed_in_turn: bool = False
    held_slots_payload: dict[str, Any] | None = None
    last_commit_result: dict[str, Any] | None = None
    last_commit_telemetry_result: dict[str, Any] | None = None
    outcome_result: TurnOutcomeResult = "error"
    degraded_outcome: bool = False

    def record_first_token(self) -> None:
        """Log time-to-first-token once per turn."""
        if self.first_token_logged:
            return
        self.first_token_logged = True
        logger.info(
            "chat_turn_first_token",
            ttft_ms=round((time.perf_counter() - self.started) * 1000.0, 2),
            turn_mode=self.turn_mode,
            session_ref_hash=self.session_ref_hash,
            trace_id=current_trace_id(),
        )

    def token_frame(self, text: str) -> str:
        """Format a patient-visible token frame and record first-token latency."""
        self.record_first_token()
        return format_sse_event(ChatSseEventType.TOKEN, {"text": text})

    def flush_frames(self) -> list[str]:
        """End the current model step: flush held-back redactor text as at most one frame."""
        self.saw_partial_text_in_step = False
        flushed = self.redactor.flush()
        self.redactor.reset()
        return [self.token_frame(flushed)] if flushed else []


def _commit_outcome_message(
    result: dict[str, Any],
    state_delta: dict[str, Any] | None = None,
) -> tuple[PendingActionType, str, dict[str, Any]]:
    """Build the deterministic, redacted outcome message for a commit result."""
    action_type = _resolve_action_type(result, state_delta)
    msg, outcome_meta = _format_button_outcome_message(action_type, result)
    return action_type, redact_output(msg), outcome_meta


def _event_timestamp(raw_ts: float | None, fallback: datetime) -> datetime:
    if raw_ts is None:
        return fallback
    return datetime.fromtimestamp(raw_ts, tz=UTC)


def _collect_confirmation_codes_from_obj(obj: object, out: set[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "confirmation_code" and isinstance(value, str) and value.strip():
                out.add(value.strip())
            else:
                _collect_confirmation_codes_from_obj(value, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_confirmation_codes_from_obj(item, out)


def _outcome_custom_metadata(outcome_meta: dict[str, Any]) -> dict[str, Any] | None:
    """Attach confirmation code metadata to gateway-written outcome events for /history masking."""
    code = outcome_meta.get("confirmation_code")
    if isinstance(code, str) and code.strip():
        return {"confirmation_codes": [code.strip()]}
    return None


def _extract_session_confirmation_codes(events: list[Event]) -> set[str]:
    codes: set[str] = set()
    for event in events:
        if isinstance(event.custom_metadata, dict):
            raw_codes = event.custom_metadata.get("confirmation_codes")
            if isinstance(raw_codes, list):
                for item in raw_codes:
                    if isinstance(item, str) and item.strip():
                        codes.add(item.strip())
        if not event.content or not event.content.parts:
            continue
        for part in event.content.parts:
            if part.function_call is not None and part.function_call.args:
                _collect_confirmation_codes_from_obj(part.function_call.args, codes)
            if part.function_response is not None and part.function_response.response:
                _collect_confirmation_codes_from_obj(part.function_response.response, codes)
    return codes


def _resolve_action_type(
    result: dict[str, Any],
    state_delta: dict[str, Any] | None = None,
    fallback: PendingActionType = PendingActionType.BOOK,
) -> PendingActionType:
    valid_values = {t.value for t in PendingActionType}
    raw = result.get("action_type")
    if isinstance(raw, str) and raw in valid_values:
        return PendingActionType(raw)
    if state_delta is not None:
        last_out = state_delta.get("last_action_outcome")
        if isinstance(last_out, dict):
            raw_out = last_out.get("action_type")
            if isinstance(raw_out, str) and raw_out in valid_values:
                return PendingActionType(raw_out)
    return fallback


class ChatService:
    """Coordinates ADK Runner turns, direct zero-LLM button commits, and masked history."""

    def __init__(
        self,
        *,
        settings: GatewaySettings,
        agent: LlmAgent,
        session_service: BaseSessionService,
        lock_store: SessionLockStore,
        api_client: SchedulingApiClient,
        clock: Clock,
        sealer: PendingActionSealer,
        degraded_responder: DegradedResponder,
    ) -> None:
        self._settings = settings
        self._agent = agent
        self._session_service = session_service
        self._lock_store = lock_store
        self._clock = clock
        self._sealer = sealer
        self._degraded = degraded_responder
        self._agent_settings = settings.to_agent_settings()
        self._runner = Runner(
            agent=agent,
            app_name=settings.adk_app_name,
            session_service=session_service,
        )
        self._tool_deps = ToolDependencies(
            client=api_client,
            clock=clock,
            sealer=sealer,
            settings=self._agent_settings,
        )

    async def acquire_turn_lease(self, session_id: str) -> SessionLease:
        """Acquire the per-session row lease before streaming a typed or button turn."""
        return await self._lock_store.acquire(
            session_id,
            ttl_seconds=self._settings.session_lock_ttl_seconds,
            retry_interval_seconds=self._settings.session_lock_retry_seconds,
            wait_timeout_seconds=self._settings.session_lock_wait_timeout_seconds,
        )

    async def release_turn_lease(self, lease: SessionLease) -> None:
        """Safely release a held session lease (owner-checked, shielded from cancel)."""
        try:
            async with asyncio.timeout(3.0):
                await asyncio.shield(self._lock_store.release(lease))
        except Exception as exc:
            logger.warning("session_lease_release_failed", error_type=type(exc).__name__)

    async def ensure_adk_session(self, session_id: str) -> None:
        """Create the backing ADK session row if it does not yet exist."""
        existing = await self._session_service.get_session(
            app_name=self._settings.adk_app_name,
            user_id=session_id,
            session_id=session_id,
        )
        if existing is None:
            await self._session_service.create_session(
                app_name=self._settings.adk_app_name,
                user_id=session_id,
                session_id=session_id,
            )

    async def get_history(self, session_id: str) -> ChatHistoryResponse:
        """Return masked user/assistant messages and any unexpired PendingActionSummary."""
        session = await self._session_service.get_session(
            app_name=self._settings.adk_app_name,
            user_id=session_id,
            session_id=session_id,
        )
        if session is None:
            return ChatHistoryResponse(messages=[], pending_action=None)

        now = self._clock.now()
        known_codes = _extract_session_confirmation_codes(list(session.events))
        items: list[ChatHistoryItem] = []
        for event in session.events:
            if not event.content or not event.content.parts:
                continue
            # Omit internal tool calls / function responses from user-facing history
            texts = [
                part.text
                for part in event.content.parts
                if part.text and not getattr(part, "thought", False)
            ]
            if not texts:
                continue
            joined = "\n".join(texts).strip()
            if not joined:
                continue
            role: Literal["user", "assistant"] = (
                "user" if event.author == "user" or event.content.role == "user" else "assistant"
            )
            items.append(
                ChatHistoryItem(
                    role=role,
                    text=mask_history_text(
                        redact_output(joined).strip(),
                        role=role,
                        known_codes=known_codes,
                        now=now,
                    ),
                    timestamp=_event_timestamp(event.timestamp, now),
                )
            )

        pending = get_pending_action(session.state)
        pending_summary = (
            pending.to_summary() if pending is not None and not pending.is_expired(now) else None
        )
        return ChatHistoryResponse(messages=items, pending_action=pending_summary)

    async def _append_text_only_exchange(
        self,
        *,
        session_id: str,
        user_text: str,
        model_text: str,
        state_delta: dict[str, Any] | None = None,
        custom_metadata: dict[str, Any] | None = None,
    ) -> None:
        """Append text-only user + model events with state_delta (ZERO synthetic functionCall)."""
        session = await self._session_service.get_session(
            app_name=self._settings.adk_app_name,
            user_id=session_id,
            session_id=session_id,
        )
        if session is None:
            return
        inv_id = f"btn-{secrets.token_urlsafe(8)}"
        await self._session_service.append_event(
            session,
            Event(
                invocation_id=inv_id,
                author="user",
                content=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=user_text)],
                ),
            ),
        )
        await self._session_service.append_event(
            session,
            Event(
                invocation_id=inv_id,
                author=self._agent.name,
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=model_text)],
                ),
                actions=EventActions(state_delta=state_delta or {}),
                custom_metadata=custom_metadata,
            ),
        )

    async def stream_button_turn(
        self,
        *,
        ctx: TurnRequestContext,
        action: ChatActionEventInput,
        lease: SessionLease,
    ) -> AsyncGenerator[str]:
        """Execute a Confirm/Decline button directly with ZERO LLM calls and ZERO functionCall."""
        started = time.perf_counter()
        turn_mode = f"button_{action.event.value}"
        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("riverbend.session_ref_hash", ctx.session_ref_hash)
            span.set_attribute("riverbend.turn_mode", turn_mode)

        outcome = _TurnOutcomeHolder(result="error")

        try:
            session = await self._session_service.get_session(
                app_name=self._settings.adk_app_name,
                user_id=ctx.session_id,
                session_id=ctx.session_id,
            )
            if session is None:
                yield format_sse_event(
                    ChatSseEventType.ERROR,
                    {"code": ErrorCode.SESSION_EXPIRED.value, "message": "Session not found."},
                )
                outcome.result = "session_expired"
                yield self._format_done_event(degraded=False, pending_active=False)
                return

            now = self._clock.now()
            pending = get_pending_action(session.state)

            if action.event == ChatActionEventType.DECLINE:
                async for chunk in self._handle_button_decline(
                    ctx=ctx,
                    pending=pending,
                    pending_action_id=action.pending_action_id,
                    now=now,
                    outcome_holder=outcome,
                ):
                    yield chunk
                return

            async for chunk in self._handle_button_confirm(
                ctx=ctx,
                session_state=dict(session.state),
                pending=pending,
                pending_action_id=action.pending_action_id,
                now=now,
                outcome_holder=outcome,
            ):
                yield chunk
        except (asyncio.CancelledError, GeneratorExit):
            outcome.result = "cancelled"
            raise
        finally:
            logger.info(
                "chat_turn_outcome",
                result=outcome.result,
                turn_mode=turn_mode,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
                degraded=False,
                session_ref_hash=ctx.session_ref_hash,
                trace_id=current_trace_id(),
            )
            await self.release_turn_lease(lease)

    async def _handle_button_decline(
        self,
        *,
        ctx: TurnRequestContext,
        pending: PendingAction | None,
        pending_action_id: str,
        now: datetime,
        outcome_holder: _TurnOutcomeHolder,
    ) -> AsyncGenerator[str]:
        if pending is None or pending.pending_action_id != pending_action_id.strip():
            msg = "There is no matching pending change to cancel. How else can I help you?"
            yield format_sse_event(ChatSseEventType.TOKEN, {"text": msg})
            outcome_holder.result = "ok"
            yield self._format_done_event(
                degraded=False,
                pending_active=await self._is_pending_action_active(ctx.session_id),
                outcome={"status": "declined"},
            )
            return

        outcome = LastActionOutcome(
            action_type=pending.action_type,
            status="declined",
            summary=f"Declined {pending.action_type.value}: {pending.readback}",
            appointment_id=pending.args.appointment_id,
            occurred_at=now,
        )
        msg = "No problem—I have not made that change. Let me know what you would like to adjust."
        await self._append_text_only_exchange(
            session_id=ctx.session_id,
            user_text="[pressed Change]",
            model_text=msg,
            state_delta=build_decline_state_delta(outcome=outcome),
        )
        yield format_sse_event(ChatSseEventType.TOKEN, {"text": msg})
        outcome_holder.result = "ok"
        yield self._format_done_event(
            degraded=False,
            pending_active=await self._is_pending_action_active(ctx.session_id),
            outcome={
                "status": "declined",
                "action_type": pending.action_type.value,
            },
        )

    async def _handle_button_confirm(
        self,
        *,
        ctx: TurnRequestContext,
        session_state: dict[str, Any],
        pending: PendingAction | None,
        pending_action_id: str,
        now: datetime,
        outcome_holder: _TurnOutcomeHolder,
    ) -> AsyncGenerator[str]:
        decision = check_commit_allowed(
            session_state,
            pending_action_id=pending_action_id,
            confirmation=ConfirmationSignal.from_button(pending_action_id=pending_action_id),
            now=now,
            sealer=self._sealer,
        )
        if not decision.allowed or pending is None:
            delta = build_clear_pending_state_delta() if decision.clear_pending else {}
            msg = (
                "That confirmation card has expired or is no longer active. "
                "Please let me know if you would like to pick a fresh slot or try again."
            )
            await self._append_text_only_exchange(
                session_id=ctx.session_id,
                user_text="[pressed Confirm]",
                model_text=msg,
                state_delta=delta,
            )
            yield format_sse_event(ChatSseEventType.TOKEN, {"text": msg})
            card_outcome = {"status": "failed", "code": decision.code or "invalid"}
            outcome_holder.result = classify_commit_outcome(card_outcome)
            yield self._format_done_event(
                degraded=False,
                pending_active=await self._is_pending_action_active(ctx.session_id),
                outcome=card_outcome,
            )
            return

        working_state = dict(session_state)
        set_temp_request_context(
            working_state,
            client_ip_hash=ctx.client_ip_hash,
            session_ref_hash=ctx.session_ref_hash,
        )

        # Wrap under hard 30 s turn budget while shielding the write + 5 s grace reconciliation
        # (reraise_cancel=False ensures shielded_execute_pending_action finishes reconciling and
        # returns the accurate reconciled outcome before state_delta is persisted).
        try:
            async with asyncio.timeout(self._settings.turn_timeout_seconds):
                result = await shielded_execute_pending_action(
                    pending,
                    deps=self._tool_deps,
                    state=working_state,
                    grace_seconds=self._settings.commit_grace_timeout_seconds,
                    reconcile_poll_seconds=self._settings.commit_reconcile_poll_seconds,
                    reraise_cancel=False,
                )
        except TimeoutError:
            set_last_action_outcome(
                working_state,
                LastActionOutcome(
                    action_type=pending.action_type,
                    status="unknown",
                    summary=(
                        f"Submitted {pending.action_type.value} request; final confirmation "
                        "is still pending verification."
                    ),
                    appointment_id=pending.args.appointment_id,
                    occurred_at=self._clock.now(),
                ),
            )
            result = {
                "status": "unknown",
                "code": "outcome_unknown",
            }

        msg, outcome_meta = _format_button_outcome_message(pending.action_type, result)
        safe_msg = redact_output(msg)
        state_delta = extract_commit_state_delta(working_state)
        await self._append_text_only_exchange(
            session_id=ctx.session_id,
            user_text="[pressed Confirm]",
            model_text=safe_msg,
            state_delta=state_delta,
            custom_metadata=_outcome_custom_metadata(outcome_meta),
        )
        yield format_sse_event(ChatSseEventType.TOKEN, {"text": safe_msg})
        outcome_holder.result = classify_commit_outcome(outcome_meta)
        yield self._format_done_event(
            degraded=False,
            pending_active=await self._is_pending_action_active(ctx.session_id),
            outcome=outcome_meta,
        )

    async def stream_text_turn(  # noqa: C901
        self,
        *,
        ctx: TurnRequestContext,
        user_text: str,
        lease: SessionLease,
    ) -> AsyncGenerator[str]:
        """Stream an ADK Runner turn via SSE under a hard 30 s budget with commit shielding."""
        state = _TextTurnState(session_ref_hash=ctx.session_ref_hash, started=time.perf_counter())
        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("riverbend.session_ref_hash", ctx.session_ref_hash)
            span.set_attribute("riverbend.turn_mode", state.turn_mode)

        temp_delta = build_temp_request_context_delta(
            client_ip_hash=ctx.client_ip_hash,
            session_ref_hash=ctx.session_ref_hash,
        )
        user_content = types.Content(role="user", parts=[types.Part.from_text(text=user_text)])
        run_config = RunConfig(streaming_mode=StreamingMode.SSE)

        try:
            with capture_reconciled_commit() as captured_commits:
                try:
                    async with asyncio.timeout(self._settings.turn_timeout_seconds):
                        async for event in self._runner.run_async(
                            user_id=ctx.session_id,
                            session_id=ctx.session_id,
                            new_message=user_content,
                            state_delta=temp_delta,
                            run_config=run_config,
                        ):
                            for frame in self._frames_for_event(state, event):
                                yield frame
                        for frame in state.flush_frames():
                            yield frame
                except (TimeoutError, asyncio.CancelledError) as exc:
                    for frame in state.flush_frames():
                        yield frame
                    # A write may have completed before the interruption: show its deterministic
                    # outcome (and confirmation code) instead of a timeout error.
                    commit_outcome: AsyncGenerator[str] | None = None
                    if captured_commits:
                        commit_outcome = self._emit_reconciled_commit_outcome(
                            state, ctx, captured_commits[-1]
                        )
                    elif state.last_commit_result is not None:
                        commit_outcome = self._emit_recovered_commit_outcome(
                            state, ctx, state.last_commit_result
                        )
                    if commit_outcome is not None:
                        async with contextlib.aclosing(commit_outcome) as frames:
                            async for frame in frames:
                                yield frame
                        return

                    if isinstance(exc, asyncio.CancelledError):
                        state.outcome_result = "cancelled"
                        with contextlib.suppress(Exception, asyncio.CancelledError):
                            await asyncio.shield(
                                self._clear_stale_pending_action(
                                    ctx.session_id, include_current_turn=True
                                )
                            )
                        raise

                    async with contextlib.aclosing(self._emit_turn_timeout(state, ctx)) as frames:
                        async for frame in frames:
                            yield frame
                    return
                except Exception as exc:
                    for frame in state.flush_frames():
                        yield frame
                    async with contextlib.aclosing(
                        self._emit_degraded_turn(state, ctx, user_text, exc, span)
                    ) as frames:
                        async for frame in frames:
                            yield frame
                    return

            async with contextlib.aclosing(self._emit_turn_end(state, ctx)) as frames:
                async for frame in frames:
                    yield frame
        except (asyncio.CancelledError, GeneratorExit):
            state.outcome_result = "cancelled"
            raise
        finally:
            logger.info(
                "chat_turn_outcome",
                result=state.outcome_result,
                turn_mode=state.turn_mode,
                duration_ms=round((time.perf_counter() - state.started) * 1000.0, 2),
                degraded=state.degraded_outcome,
                session_ref_hash=ctx.session_ref_hash,
                trace_id=current_trace_id(),
            )
            with contextlib.suppress(Exception):
                await self.release_turn_lease(lease)

    # ---------- stream_text_turn helpers ----------

    def _frames_for_event(self, state: _TextTurnState, event: Event) -> list[str]:
        """Translate one ADK runner event into SSE frames (no I/O, so ordering is preserved)."""
        frames: list[str] = []
        is_partial = bool(event.partial)
        # A final (non-partial) event repeats text already streamed as partials in this step.
        event_was_streamed = (not is_partial) and state.saw_partial_text_in_step
        if event_was_streamed:
            frames.extend(state.flush_frames())

        if not event.content or not event.content.parts:
            return frames

        for part in event.content.parts:
            if part.function_call is not None:
                frames.extend(state.flush_frames())
                continue
            if part.function_response is not None:
                frames.extend(state.flush_frames())
                frames.extend(self._frames_for_function_response(state, part.function_response))
                continue
            if part.text and not getattr(part, "thought", False):
                frames.extend(
                    self._frames_for_text(
                        state,
                        part.text,
                        is_partial=is_partial,
                        event_was_streamed=event_was_streamed,
                    )
                )
        return frames

    def _frames_for_function_response(
        self, state: _TextTurnState, function_response: types.FunctionResponse
    ) -> list[str]:
        """Record tool results that shape the turn's end; emit the handoff card immediately."""
        fname = function_response.name or ""
        resp = (
            dict(function_response.response) if isinstance(function_response.response, dict) else {}
        )
        if fname == "commit_pending_action":
            commit_status = resp.get("status")
            if commit_status in ("ok", "unknown", "error"):
                state.last_commit_telemetry_result = resp
            if commit_status in ("ok", "unknown"):
                state.last_commit_result = resp

        if fname == "find_available_slots" and resp.get("status") == "ok" and resp.get("slots"):
            # Held until turn end; dropped if the same turn creates a pending action.
            # Expose the short per-session slot_ref as the widget's unique slot_id key
            # (never leaking HMAC-signed slot tokens to the browser).
            sse_slots: list[dict[str, Any]] = []
            for raw_slot in resp.get("slots", []):
                if not isinstance(raw_slot, dict):
                    continue
                slot_copy = {k: v for k, v in raw_slot.items() if k != "slot_ref"}
                slot_copy["slot_id"] = str(raw_slot.get("slot_id") or raw_slot.get("slot_ref", ""))
                sse_slots.append(slot_copy)
            state.held_slots_payload = {
                "type_id": resp.get("type_id"),
                "time_zone": resp.get("time_zone"),
                "days": resp.get("days", []),
                "slots": sse_slots,
                "next_cursor": resp.get("next_cursor"),
            }
        elif fname in _PROPOSE_TOOL_NAMES and resp.get("status") == "pending_confirmation":
            state.proposed_in_turn = True
        elif fname == "request_staff_handoff":
            return [
                format_sse_event(
                    ChatSseEventType.HANDOFF,
                    {
                        "clinic_phone": resp.get("clinic_phone", self._degraded.clinic_phone),
                        "office_hours_summary": resp.get(
                            "office_hours_summary", self._degraded.office_hours_summary
                        ),
                        "callback_available": False,
                    },
                )
            ]
        return []

    @staticmethod
    def _frames_for_text(
        state: _TextTurnState, text: str, *, is_partial: bool, event_was_streamed: bool
    ) -> list[str]:
        """Redact model text: partial chunks via the boundary-safe streaming redactor."""
        if is_partial:
            state.saw_partial_text_in_step = True
            cleaned = state.redactor.feed(text)
        elif not event_was_streamed:
            cleaned = redact_output(text)
        else:
            return []
        return [state.token_frame(cleaned)] if cleaned else []

    async def _emit_reconciled_commit_outcome(
        self,
        state: _TextTurnState,
        ctx: TurnRequestContext,
        captured: CapturedCommitOutcome,
    ) -> AsyncGenerator[str]:
        """Timeout/cancel interrupted a shielded commit that still reconciled: report it."""
        # Stream deterministic outcome immediately; persist reconciled commit state
        # best-effort so a DB error never hides the patient's confirmation code.
        _, safe_msg, outcome_meta = _commit_outcome_message(captured.result, captured.state_delta)
        yield state.token_frame(safe_msg)
        await self._persist_reconciled_commit(ctx, safe_msg, captured, outcome_meta)
        state.outcome_result = classify_commit_outcome(outcome_meta)
        yield self._format_done_event(
            degraded=False,
            pending_active=await self._is_pending_action_active(ctx.session_id),
            outcome=outcome_meta,
        )

    async def _emit_recovered_commit_outcome(
        self,
        state: _TextTurnState,
        ctx: TurnRequestContext,
        commit_result: dict[str, Any],
    ) -> AsyncGenerator[str]:
        """Timeout/cancel after commit_pending_action returned: report the write, then persist."""
        action_type, safe_msg, outcome_meta = _commit_outcome_message(commit_result)
        yield state.token_frame(safe_msg)
        await self._persist_post_commit_recovery(
            session_id=ctx.session_id,
            action_type=action_type,
            safe_msg=safe_msg,
            outcome_meta=outcome_meta,
        )
        state.outcome_result = classify_commit_outcome(outcome_meta)
        yield self._format_done_event(
            degraded=False,
            pending_active=await self._is_pending_action_active(ctx.session_id),
            outcome=outcome_meta,
        )

    async def _persist_reconciled_commit(
        self,
        ctx: TurnRequestContext,
        safe_msg: str,
        captured: CapturedCommitOutcome,
        outcome_meta: dict[str, Any],
    ) -> None:
        """Best-effort persistence of a shield-reconciled commit's message and state delta."""
        try:
            async with asyncio.timeout(5.0):
                session = await self._session_service.get_session(
                    app_name=self._settings.adk_app_name,
                    user_id=ctx.session_id,
                    session_id=ctx.session_id,
                )
                if session is not None:
                    await self._session_service.append_event(
                        session,
                        Event(
                            invocation_id=f"reconcile-{secrets.token_urlsafe(8)}",
                            author=self._agent.name,
                            content=types.Content(
                                role="model",
                                parts=[types.Part.from_text(text=safe_msg)],
                            ),
                            actions=EventActions(state_delta=captured.state_delta),
                            custom_metadata=_outcome_custom_metadata(outcome_meta),
                        ),
                    )
        except Exception as persist_exc:
            logger.warning(
                "reconcile_commit_persist_failed",
                error_type=type(persist_exc).__name__,
            )

    async def _emit_turn_timeout(
        self, state: _TextTurnState, ctx: TurnRequestContext
    ) -> AsyncGenerator[str]:
        """Hard turn budget exceeded with no completed write: clear stale state, report timeout."""
        # The readback card is only sent by _emit_turn_end, so any proposal made in this turn
        # was never shown and must not stay confirmable.
        await self._clear_stale_pending_action(ctx.session_id, include_current_turn=True)
        state.outcome_result = "timeout"
        logger.warning(
            "chat_turn_timeout",
            session_ref_hash=ctx.session_ref_hash,
            timeout_seconds=self._settings.turn_timeout_seconds,
        )
        yield format_sse_event(
            ChatSseEventType.ERROR,
            {
                "code": "turn_timeout",
                "message": (
                    "That request took longer than expected. Please try again, or "
                    f"call {self._degraded.clinic_phone} for immediate scheduling help."
                ),
            },
        )
        yield self._format_done_event(
            degraded=False,
            pending_active=await self._is_pending_action_active(ctx.session_id),
        )

    async def _emit_degraded_turn(
        self,
        state: _TextTurnState,
        ctx: TurnRequestContext,
        user_text: str,
        exc: Exception,
        span: trace.Span,
    ) -> AsyncGenerator[str]:
        """Model/upstream failure: degraded fallback, but any completed write's outcome first."""
        state.outcome_result = "error"
        state.degraded_outcome = True
        logger.error(
            "chat_turn_degraded_fallback",
            session_ref_hash=ctx.session_ref_hash,
            error_type=type(exc).__name__,
        )
        if span.is_recording():
            span.set_attribute("riverbend.degraded", True)

        if state.last_commit_result is not None:
            # A write tool already returned before the follow-up model failed:
            # stream its deterministic outcome + code BEFORE persisting or banner.
            action_type, safe_msg, outcome_meta = _commit_outcome_message(state.last_commit_result)
            yield format_sse_event(ChatSseEventType.TOKEN, {"text": safe_msg})
            await self._persist_post_commit_recovery(
                session_id=ctx.session_id,
                action_type=action_type,
                safe_msg=safe_msg,
                outcome_meta=outcome_meta,
            )
            yield format_sse_event(
                ChatSseEventType.TOKEN,
                {"text": f"\n\n{self._degraded.banner()}"},
            )
            yield self._format_done_event(
                degraded=True,
                pending_active=await self._is_pending_action_active(ctx.session_id),
                banner=self._degraded.banner(),
                outcome=outcome_meta,
            )
            return

        # No write completed and no readback card was shown: clear any proposal from this turn.
        await self._clear_stale_pending_action(ctx.session_id, include_current_turn=True)
        fallback_text = self._degraded.reply(user_text)
        yield format_sse_event(ChatSseEventType.TOKEN, {"text": fallback_text})
        yield self._format_done_event(
            degraded=True,
            pending_active=await self._is_pending_action_active(ctx.session_id),
            banner=self._degraded.banner(),
        )

    async def _emit_turn_end(
        self, state: _TextTurnState, ctx: TurnRequestContext
    ) -> AsyncGenerator[str]:
        """Normal turn end: stale cleanup, then pending card or held slots, then `done`."""
        # Safety-net stale-proposal cleanup for paths where after_agent_callback did not run
        # (e.g. before_agent_callback short-circuits). No-op when a proposal was created in
        # this turn or already cleared.
        await self._clear_stale_pending_action(ctx.session_id)

        # Emit pending_action card directly from stored PendingAction state (never prose),
        # suppressing any intermediate availability lookup slots from the same turn.
        emitted_pending_action = False
        if state.proposed_in_turn:
            latest = await self._session_service.get_session(
                app_name=self._settings.adk_app_name,
                user_id=ctx.session_id,
                session_id=ctx.session_id,
            )
            if latest is not None:
                pending = get_pending_action(latest.state)
                if pending is not None and not pending.is_expired(self._clock.now()):
                    yield format_sse_event(
                        ChatSseEventType.PENDING_ACTION,
                        pending.to_summary().model_dump(mode="json"),
                    )
                    emitted_pending_action = True

        if not emitted_pending_action and state.held_slots_payload is not None:
            yield format_sse_event(ChatSseEventType.SLOTS, state.held_slots_payload)

        done_outcome: dict[str, Any] | None = None
        if state.last_commit_telemetry_result is not None:
            _, _, outcome_meta = _commit_outcome_message(state.last_commit_telemetry_result)
            if state.last_commit_result is not None:
                done_outcome = outcome_meta
            state.outcome_result = classify_commit_outcome(outcome_meta)
        else:
            state.outcome_result = "ok"

        yield self._format_done_event(
            degraded=False,
            pending_active=await self._is_pending_action_active(ctx.session_id),
            outcome=done_outcome,
        )

    @staticmethod
    def _format_done_event(
        *,
        degraded: bool,
        pending_active: bool,
        banner: str | None = None,
        outcome: dict[str, Any] | None = None,
    ) -> str:
        payload = ChatDoneSsePayload(
            degraded=degraded,
            pending_active=pending_active,
            banner=banner,
            outcome=outcome,
        )
        return format_sse_event(
            ChatSseEventType.DONE,
            payload.model_dump(mode="json", exclude_none=True),
        )

    async def _is_pending_action_active(self, session_id: str) -> bool:
        """Return whether the persisted session holds an unexpired pending action."""
        try:
            async with asyncio.timeout(5.0):
                session = await self._session_service.get_session(
                    app_name=self._settings.adk_app_name,
                    user_id=session_id,
                    session_id=session_id,
                )
        except Exception as exc:
            logger.warning(
                "pending_active_check_failed",
                error_type=type(exc).__name__,
            )
            return False
        if session is None:
            return False
        pending = get_pending_action(session.state)
        return pending is not None and not pending.is_expired(self._clock.now())

    async def _clear_stale_pending_action(
        self, session_id: str, *, include_current_turn: bool = False
    ) -> None:
        """Best-effort clear of any pending action left over from an earlier typed turn.

        ``include_current_turn=True`` also clears a proposal created in this turn; failed turns
        use it because their readback card was never shown (F-01).
        """
        try:
            async with asyncio.timeout(5.0):
                session = await self._session_service.get_session(
                    app_name=self._settings.adk_app_name,
                    user_id=session_id,
                    session_id=session_id,
                )
                if session is None or not should_clear_stale_pending_action(
                    session.state,
                    now=self._clock.now(),
                    include_current_turn=include_current_turn,
                ):
                    return
                await self._session_service.append_event(
                    session,
                    Event(
                        invocation_id=f"clear-stale-{secrets.token_urlsafe(8)}",
                        author=self._agent.name,
                        actions=EventActions(state_delta=build_clear_pending_state_delta()),
                    ),
                )
        except Exception as exc:
            logger.warning(
                "stale_pending_clear_failed",
                error_type=type(exc).__name__,
            )

    async def _persist_post_commit_recovery(
        self,
        *,
        session_id: str,
        action_type: PendingActionType,
        safe_msg: str,
        outcome_meta: dict[str, Any],
    ) -> None:
        """Best-effort persistence of a deterministic post-commit confirmation message."""
        try:
            async with asyncio.timeout(5.0):
                session = await self._session_service.get_session(
                    app_name=self._settings.adk_app_name,
                    user_id=session_id,
                    session_id=session_id,
                )
                if session is None:
                    return
                existing_outcome = get_last_action_outcome(session.state)
                state_delta: dict[str, Any] = {}
                if existing_outcome is None:
                    code_val = outcome_meta.get("confirmation_code")
                    code_last4 = (
                        str(code_val)[-4:]
                        if isinstance(code_val, str) and len(code_val) >= 4
                        else None
                    )
                    outcome_status: Literal["succeeded", "unknown"] = (
                        "succeeded" if outcome_meta.get("status") == "succeeded" else "unknown"
                    )
                    temp_state: dict[str, Any] = {}
                    set_last_action_outcome(
                        temp_state,
                        LastActionOutcome(
                            action_type=action_type,
                            status=outcome_status,
                            summary=safe_msg[:200],
                            code_last4=code_last4,
                            occurred_at=self._clock.now(),
                        ),
                    )
                    state_delta = extract_commit_state_delta(temp_state)
                await self._session_service.append_event(
                    session,
                    Event(
                        invocation_id=f"post-commit-{secrets.token_urlsafe(8)}",
                        author=self._agent.name,
                        content=types.Content(
                            role="model",
                            parts=[types.Part.from_text(text=safe_msg)],
                        ),
                        actions=EventActions(state_delta=state_delta),
                        custom_metadata=_outcome_custom_metadata(outcome_meta),
                    ),
                )
        except Exception as exc:
            logger.warning(
                "post_commit_recovery_persist_failed",
                error_type=type(exc).__name__,
            )
