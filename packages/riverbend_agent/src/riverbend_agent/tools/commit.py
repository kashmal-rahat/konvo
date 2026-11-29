"""Two-phase commit write execution tool (commit_pending_action)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import structlog
from google.adk.tools.tool_context import ToolContext

from riverbend_agent.client import (
    SchedulingApiError,
    SchedulingApiTransportError,
)
from riverbend_agent.pending import PendingAction, PendingActionIntegrityError, booking_aad
from riverbend_agent.resilience import shielded_commit
from riverbend_agent.state import (
    LastActionOutcome,
    TempRequestContext,
    WritableState,
    get_pending_action,
    get_temp_request_context,
    set_last_action_outcome,
    set_pending_action,
    store_verification_token,
)
from riverbend_agent.tools._common import (
    AgentToolCode,
    ToolDependencies,
    format_appointment_for_model,
    format_clinic_datetime,
    map_api_error,
    resolve_verification_token,
)
from riverbend_contracts import (
    AppointmentSummary,
    BookAppointmentRequest,
    ErrorCode,
    PatientInput,
    PendingActionType,
    ReplaceAppointmentRequest,
    RescheduleAppointmentRequest,
)

logger = structlog.get_logger(__name__)
ToolFunc = Callable[..., Awaitable[dict[str, Any]]]

_TERMINAL_COMMIT_ERROR_CODES = frozenset(
    {
        ErrorCode.SLOT_UNAVAILABLE,
        ErrorCode.SLOT_EXPIRED,
        ErrorCode.INVALID_SLOT_ID,
        ErrorCode.SLOT_SCOPE_MISMATCH,
        ErrorCode.TYPE_CHANGE_NOT_ALLOWED,
        ErrorCode.PATIENT_CONFLICT,
        ErrorCode.INVALID_STATE,
        ErrorCode.PRECONDITION_FAILED,
        ErrorCode.APPOINTMENT_NOT_FOUND,
        ErrorCode.SLOT_IN_PAST,
        ErrorCode.INSUFFICIENT_LEAD_TIME,
        ErrorCode.OUTSIDE_OFFICE_HOURS,
        ErrorCode.CLINIC_CLOSED,
        ErrorCode.IDEMPOTENCY_KEY_REUSED,
    }
)


def _unknown_outcome_response(action_type: PendingActionType) -> dict[str, Any]:
    return {
        "status": "unknown",
        "action_type": action_type.value,
        "code": AgentToolCode.OUTCOME_UNKNOWN.value,
        "retryable": True,
        "message": (
            "The scheduling request was sent, but its outcome could not be confirmed yet. "
            "Do not tell the patient it failed; retry or re-check their appointment."
        ),
    }


@dataclass
class _CommitRun:
    """Shared context for one execution of a PendingAction against scheduling-api."""

    pending: PendingAction
    deps: ToolDependencies
    state: WritableState
    now: datetime
    req_ctx: TempRequestContext
    # Tokens resolved by an earlier attempt of the same commit (see execute_pending_action).
    token_cache: dict[UUID, str] | None = None
    # Set immediately before each API call: any later unexpected error is an unknown outcome.
    request_sent: bool = False

    def invalid_pending(self, message: str) -> dict[str, Any]:
        """Drop a malformed pending action and tell the model to propose again."""
        set_pending_action(self.state, None)
        return {
            "status": "error",
            "code": AgentToolCode.PENDING_ACTION_INVALID.value,
            "retryable": False,
            "message": message,
        }

    def record_success(
        self, action_type: PendingActionType, summary: str, appt: AppointmentSummary
    ) -> None:
        """Clear the pending action and record the deterministic outcome in session state."""
        set_pending_action(self.state, None)
        set_last_action_outcome(
            self.state,
            LastActionOutcome(
                action_type=action_type,
                status="succeeded",
                summary=summary,
                appointment_id=appt.id,
                code_last4=appt.confirmation_code[-4:],
                occurred_at=self.now,
            ),
        )

    def display_time(self, appt: AppointmentSummary) -> str:
        return format_clinic_datetime(appt.starts_at, self.deps.time_zone)


async def execute_pending_action(
    pending: PendingAction,
    *,
    deps: ToolDependencies,
    state: WritableState | None = None,
    tool_context: ToolContext | None = None,
    token_cache: dict[UUID, str] | None = None,
) -> dict[str, Any]:
    """Execute a validated PendingAction against scheduling-api and update session state.

    Shared by commit_pending_action and (in M7) direct gateway button commits.

    Pass the same ``token_cache`` to every attempt of one commit (the first try and its
    reconciliation retries). The verification token is then resolved once, on the first
    attempt, and reused even if it expires before a retry, so scheduling-api can replay a
    write that already completed instead of the retry stopping at verification_expired (F-03).
    A new commit always starts with an empty cache and a fresh token check.
    """
    target_state: WritableState
    if state is not None:
        target_state = state
    elif tool_context is not None:
        target_state = tool_context.state
    else:
        msg = "execute_pending_action requires either state or tool_context."
        raise ValueError(msg)

    run = _CommitRun(
        pending=pending,
        deps=deps,
        state=target_state,
        now=deps.clock.now(),
        req_ctx=get_temp_request_context(target_state),
        token_cache=token_cache,
    )
    appt_id = pending.args.appointment_id

    try:
        if pending.action_type == PendingActionType.BOOK:
            return await _execute_book(run)
        return await _execute_appointment_change(run)
    except SchedulingApiError as exc:
        if exc.code == ErrorCode.IDEMPOTENCY_IN_PROGRESS:
            return {
                "status": "unknown",
                "action_type": pending.action_type.value,
                "code": ErrorCode.IDEMPOTENCY_IN_PROGRESS.value,
                "retryable": True,
                "message": (
                    "This scheduling request is still being processed. "
                    "Do not tell the patient it failed; wait briefly and retry."
                ),
            }
        if exc.code in _TERMINAL_COMMIT_ERROR_CODES:
            set_pending_action(target_state, None)
        return map_api_error(exc, state=target_state, appointment_id=appt_id)
    except SchedulingApiTransportError:
        # Never claim a write failed when timeout/transport/malformed-2xx leaves outcome unknown;
        # keep pending_action intact so reconciliation reuses the exact same Idempotency-Key.
        return _unknown_outcome_response(pending.action_type)
    except Exception as exc:
        if run.request_sent:
            logger.error("commit_post_send_unexpected_error", error_type=type(exc).__name__)
            return _unknown_outcome_response(pending.action_type)
        return map_api_error(exc, state=target_state, appointment_id=appt_id)


async def _execute_book(run: _CommitRun) -> dict[str, Any]:
    """Unseal the patient payload and book the offered slot."""
    pending, deps = run.pending, run.deps
    if pending.args.slot_id is None or pending.args.sealed_patient_payload is None:
        return run.invalid_pending("Pending booking is missing required slot or patient data.")
    aad = booking_aad(pending_action_id=pending.pending_action_id, slot_id=pending.args.slot_id)
    try:
        patient_name, patient_dob = deps.sealer.unseal_patient(
            pending.args.sealed_patient_payload,
            aad=aad,
        )
    except PendingActionIntegrityError:
        return run.invalid_pending(
            "Pending booking failed integrity validation. Please propose again."
        )

    book_req = BookAppointmentRequest(
        slot_id=pending.args.slot_id,
        patient=PatientInput(name=patient_name, dob=patient_dob),
    )
    run.request_sent = True
    booked = await deps.client.book_appointment(
        book_req,
        idempotency_key=pending.idempotency_key,
        client_ip_hash=run.req_ctx.client_ip_hash,
        session_ref_hash=run.req_ctx.session_ref_hash,
    )
    appt = booked.appointment
    store_verification_token(
        run.state,
        appt.id,
        booked.verification_token,
        booked.verification_token_expires_at,
        starts_at=appt.starts_at,
    )
    run.record_success(
        PendingActionType.BOOK, f"Booked {appt.type_name} on {run.display_time(appt)}", appt
    )
    return {
        "status": "ok",
        "action_type": PendingActionType.BOOK.value,
        "confirmation_code": appt.confirmation_code,
        "appointment": format_appointment_for_model(
            appt, tz=deps.time_zone, include_full_code=True
        ),
    }


async def _execute_appointment_change(run: _CommitRun) -> dict[str, Any]:
    """Reschedule, cancel, confirm or replace an existing, verified appointment."""
    pending = run.pending
    appt_id = pending.args.appointment_id
    expected_version = pending.args.expected_version
    # All non-book mutations require appointment_id, expected_version, and a valid token.
    if appt_id is None or expected_version is None:
        return run.invalid_pending(
            "Pending action is missing appointment metadata. Please propose again."
        )

    cached = run.token_cache.get(appt_id) if run.token_cache is not None else None
    if cached is not None:
        token = cached
    else:
        token_or_err = resolve_verification_token(run.state, appt_id, now=run.now)
        if isinstance(token_or_err, dict):
            return token_or_err
        token = token_or_err
        if run.token_cache is not None:
            run.token_cache[appt_id] = token

    if pending.action_type == PendingActionType.RESCHEDULE:
        return await _execute_reschedule(run, appt_id, expected_version, token)
    if pending.action_type == PendingActionType.CANCEL:
        return await _execute_cancel(run, appt_id, expected_version, token)
    if pending.action_type == PendingActionType.CONFIRM:
        return await _execute_confirm(run, appt_id, expected_version, token)
    return await _execute_replace(run, appt_id, expected_version, token)


async def _execute_reschedule(
    run: _CommitRun, appt_id: UUID, expected_version: int, token: str
) -> dict[str, Any]:
    pending, deps = run.pending, run.deps
    if pending.args.slot_id is None:
        return run.invalid_pending("Pending reschedule is missing slot_id.")
    reschedule_req = RescheduleAppointmentRequest(slot_id=pending.args.slot_id)
    run.request_sent = True
    rescheduled = await deps.client.reschedule_appointment(
        appt_id,
        reschedule_req,
        verification_token=token,
        expected_version=expected_version,
        idempotency_key=pending.idempotency_key,
        client_ip_hash=run.req_ctx.client_ip_hash,
        session_ref_hash=run.req_ctx.session_ref_hash,
    )
    appt = rescheduled.appointment
    run.record_success(
        PendingActionType.RESCHEDULE,
        f"Rescheduled {appt.type_name} to {run.display_time(appt)}",
        appt,
    )
    return {
        "status": "ok",
        "action_type": PendingActionType.RESCHEDULE.value,
        "confirmation_code": appt.confirmation_code,
        "appointment": format_appointment_for_model(
            appt, tz=deps.time_zone, include_full_code=True
        ),
    }


async def _execute_cancel(
    run: _CommitRun, appt_id: UUID, expected_version: int, token: str
) -> dict[str, Any]:
    pending, deps = run.pending, run.deps
    run.request_sent = True
    cancelled = await deps.client.cancel_appointment(
        appt_id,
        verification_token=token,
        expected_version=expected_version,
        idempotency_key=pending.idempotency_key,
        client_ip_hash=run.req_ctx.client_ip_hash,
        session_ref_hash=run.req_ctx.session_ref_hash,
    )
    appt = cancelled.appointment
    run.record_success(
        PendingActionType.CANCEL,
        f"Cancelled {appt.type_name} on {run.display_time(appt)}",
        appt,
    )
    return {
        "status": "ok",
        "action_type": PendingActionType.CANCEL.value,
        "appointment": format_appointment_for_model(appt, tz=deps.time_zone),
    }


async def _execute_confirm(
    run: _CommitRun, appt_id: UUID, expected_version: int, token: str
) -> dict[str, Any]:
    pending, deps = run.pending, run.deps
    run.request_sent = True
    confirmed = await deps.client.confirm_appointment(
        appt_id,
        verification_token=token,
        expected_version=expected_version,
        idempotency_key=pending.idempotency_key,
        client_ip_hash=run.req_ctx.client_ip_hash,
        session_ref_hash=run.req_ctx.session_ref_hash,
    )
    appt = confirmed.appointment
    run.record_success(
        PendingActionType.CONFIRM,
        f"Confirmed attendance for {appt.type_name} on {run.display_time(appt)}",
        appt,
    )
    return {
        "status": "ok",
        "action_type": PendingActionType.CONFIRM.value,
        "appointment": format_appointment_for_model(appt, tz=deps.time_zone),
    }


async def _execute_replace(
    run: _CommitRun, appt_id: UUID, expected_version: int, token: str
) -> dict[str, Any]:
    """Atomic type change: cancel the original and book the new slot in one API call."""
    pending, deps = run.pending, run.deps
    if pending.args.slot_id is None:
        return run.invalid_pending("Pending replacement is missing slot_id.")
    replace_req = ReplaceAppointmentRequest(slot_id=pending.args.slot_id)
    run.request_sent = True
    replaced = await deps.client.replace_appointment(
        appt_id,
        replace_req,
        verification_token=token,
        expected_version=expected_version,
        idempotency_key=pending.idempotency_key,
        client_ip_hash=run.req_ctx.client_ip_hash,
        session_ref_hash=run.req_ctx.session_ref_hash,
    )
    new_appt = replaced.new_appointment
    store_verification_token(
        run.state,
        new_appt.id,
        replaced.verification_token,
        replaced.verification_token_expires_at,
        starts_at=new_appt.starts_at,
    )
    run.record_success(
        PendingActionType.REPLACE,
        f"Replaced appointment with {new_appt.type_name} on {run.display_time(new_appt)}",
        new_appt,
    )
    return {
        "status": "ok",
        "action_type": PendingActionType.REPLACE.value,
        "confirmation_code": new_appt.confirmation_code,
        "cancelled_appointment": format_appointment_for_model(
            replaced.cancelled_appointment, tz=deps.time_zone
        ),
        "new_appointment": format_appointment_for_model(
            new_appt, tz=deps.time_zone, include_full_code=True
        ),
    }


def build_commit_tools(deps: ToolDependencies) -> list[ToolFunc]:
    """Create the commit_pending_action write tool."""

    async def commit_pending_action(
        pending_action_id: str,
        tool_context: ToolContext,
    ) -> dict[str, Any]:
        """Execute the currently stored PendingAction after explicit patient confirmation.

        Args:
            pending_action_id: Exact pending_action_id returned by a propose_* tool.
        """
        pending = get_pending_action(tool_context.state)
        if pending is None or pending.pending_action_id != pending_action_id.strip():
            return {
                "status": "error",
                "code": AgentToolCode.NO_PENDING_ACTION.value,
                "retryable": False,
                "message": (
                    "No matching pending action exists. Call the appropriate propose_* tool "
                    "and read the details back to the patient first."
                ),
            }

        now = deps.clock.now()
        if pending.is_expired(now):
            set_pending_action(tool_context.state, None)
            return {
                "status": "error",
                "code": AgentToolCode.PENDING_ACTION_EXPIRED.value,
                "retryable": False,
                "message": (
                    "The pending proposal has expired (over 10 minutes old). "
                    "Please propose the action again and confirm fresh details."
                ),
            }

        if not pending.verify_integrity(deps.sealer):
            set_pending_action(tool_context.state, None)
            return {
                "status": "error",
                "code": AgentToolCode.PENDING_ACTION_INVALID.value,
                "retryable": False,
                "message": (
                    "The pending proposal failed integrity verification. "
                    "Please propose the action again."
                ),
            }

        token_cache: dict[UUID, str] = {}
        return await shielded_commit(
            lambda: execute_pending_action(
                pending, deps=deps, state=tool_context.state, token_cache=token_cache
            ),
            pending=pending,
            clock=deps.clock,
            state=tool_context.state,
            grace_seconds=deps.settings.commit_grace_timeout_seconds,
            reconcile_poll_seconds=deps.settings.commit_reconcile_poll_seconds,
        )

    return [commit_pending_action]
