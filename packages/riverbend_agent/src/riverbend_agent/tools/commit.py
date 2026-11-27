"""Two-phase commit write execution tool (commit_pending_action)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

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


async def execute_pending_action(
    pending: PendingAction,
    *,
    deps: ToolDependencies,
    state: WritableState | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Execute a validated PendingAction against scheduling-api and update session state.

    Shared by commit_pending_action and (in M7) direct gateway button commits.
    """
    target_state: WritableState
    if state is not None:
        target_state = state
    elif tool_context is not None:
        target_state = tool_context.state
    else:
        msg = "execute_pending_action requires either state or tool_context."
        raise ValueError(msg)

    now = deps.clock.now()
    req_ctx = get_temp_request_context(target_state)
    appt_id = pending.args.appointment_id
    request_sent = False

    try:
        if pending.action_type == PendingActionType.BOOK:
            if pending.args.slot_id is None or pending.args.sealed_patient_payload is None:
                set_pending_action(target_state, None)
                return {
                    "status": "error",
                    "code": AgentToolCode.PENDING_ACTION_INVALID.value,
                    "retryable": False,
                    "message": "Pending booking is missing required slot or patient data.",
                }
            aad = booking_aad(
                pending_action_id=pending.pending_action_id,
                slot_id=pending.args.slot_id,
            )
            try:
                patient_name, patient_dob = deps.sealer.unseal_patient(
                    pending.args.sealed_patient_payload,
                    aad=aad,
                )
            except PendingActionIntegrityError:
                set_pending_action(target_state, None)
                return {
                    "status": "error",
                    "code": AgentToolCode.PENDING_ACTION_INVALID.value,
                    "retryable": False,
                    "message": "Pending booking failed integrity validation. Please propose again.",
                }

            book_req = BookAppointmentRequest(
                slot_id=pending.args.slot_id,
                patient=PatientInput(name=patient_name, dob=patient_dob),
            )
            request_sent = True
            booked = await deps.client.book_appointment(
                book_req,
                idempotency_key=pending.idempotency_key,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
            store_verification_token(
                target_state,
                booked.appointment.id,
                booked.verification_token,
                booked.verification_token_expires_at,
                starts_at=booked.appointment.starts_at,
            )
            display_time = format_clinic_datetime(booked.appointment.starts_at, deps.time_zone)
            set_pending_action(target_state, None)
            set_last_action_outcome(
                target_state,
                LastActionOutcome(
                    action_type=PendingActionType.BOOK,
                    status="succeeded",
                    summary=f"Booked {booked.appointment.type_name} on {display_time}",
                    appointment_id=booked.appointment.id,
                    code_last4=booked.appointment.confirmation_code[-4:],
                    occurred_at=now,
                ),
            )
            return {
                "status": "ok",
                "action_type": PendingActionType.BOOK.value,
                "confirmation_code": booked.appointment.confirmation_code,
                "appointment": format_appointment_for_model(
                    booked.appointment, tz=deps.time_zone, include_full_code=True
                ),
            }

        # All other mutations require appointment_id, expected_version, and a valid token.
        if appt_id is None or pending.args.expected_version is None:
            set_pending_action(target_state, None)
            return {
                "status": "error",
                "code": AgentToolCode.PENDING_ACTION_INVALID.value,
                "retryable": False,
                "message": "Pending action is missing appointment metadata. Please propose again.",
            }

        token_or_err = resolve_verification_token(target_state, appt_id, now=now)
        if isinstance(token_or_err, dict):
            return token_or_err
        token = token_or_err

        if pending.action_type == PendingActionType.RESCHEDULE:
            if pending.args.slot_id is None:
                set_pending_action(target_state, None)
                return {
                    "status": "error",
                    "code": AgentToolCode.PENDING_ACTION_INVALID.value,
                    "retryable": False,
                    "message": "Pending reschedule is missing slot_id.",
                }
            reschedule_req = RescheduleAppointmentRequest(slot_id=pending.args.slot_id)
            request_sent = True
            rescheduled = await deps.client.reschedule_appointment(
                appt_id,
                reschedule_req,
                verification_token=token,
                expected_version=pending.args.expected_version,
                idempotency_key=pending.idempotency_key,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
            appt = rescheduled.appointment
            display_time = format_clinic_datetime(appt.starts_at, deps.time_zone)
            set_pending_action(target_state, None)
            set_last_action_outcome(
                target_state,
                LastActionOutcome(
                    action_type=PendingActionType.RESCHEDULE,
                    status="succeeded",
                    summary=f"Rescheduled {appt.type_name} to {display_time}",
                    appointment_id=appt.id,
                    code_last4=appt.confirmation_code[-4:],
                    occurred_at=now,
                ),
            )
            return {
                "status": "ok",
                "action_type": PendingActionType.RESCHEDULE.value,
                "confirmation_code": appt.confirmation_code,
                "appointment": format_appointment_for_model(
                    appt, tz=deps.time_zone, include_full_code=True
                ),
            }

        if pending.action_type == PendingActionType.CANCEL:
            request_sent = True
            cancelled = await deps.client.cancel_appointment(
                appt_id,
                verification_token=token,
                expected_version=pending.args.expected_version,
                idempotency_key=pending.idempotency_key,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
            appt = cancelled.appointment
            display_time = format_clinic_datetime(appt.starts_at, deps.time_zone)
            set_pending_action(target_state, None)
            set_last_action_outcome(
                target_state,
                LastActionOutcome(
                    action_type=PendingActionType.CANCEL,
                    status="succeeded",
                    summary=f"Cancelled {appt.type_name} on {display_time}",
                    appointment_id=appt.id,
                    code_last4=appt.confirmation_code[-4:],
                    occurred_at=now,
                ),
            )
            return {
                "status": "ok",
                "action_type": PendingActionType.CANCEL.value,
                "appointment": format_appointment_for_model(appt, tz=deps.time_zone),
            }

        if pending.action_type == PendingActionType.CONFIRM:
            request_sent = True
            confirmed = await deps.client.confirm_appointment(
                appt_id,
                verification_token=token,
                expected_version=pending.args.expected_version,
                idempotency_key=pending.idempotency_key,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
            appt = confirmed.appointment
            display_time = format_clinic_datetime(appt.starts_at, deps.time_zone)
            set_pending_action(target_state, None)
            set_last_action_outcome(
                target_state,
                LastActionOutcome(
                    action_type=PendingActionType.CONFIRM,
                    status="succeeded",
                    summary=f"Confirmed attendance for {appt.type_name} on {display_time}",
                    appointment_id=appt.id,
                    code_last4=appt.confirmation_code[-4:],
                    occurred_at=now,
                ),
            )
            return {
                "status": "ok",
                "action_type": PendingActionType.CONFIRM.value,
                "appointment": format_appointment_for_model(appt, tz=deps.time_zone),
            }

        if pending.args.slot_id is None:
            set_pending_action(target_state, None)
            return {
                "status": "error",
                "code": AgentToolCode.PENDING_ACTION_INVALID.value,
                "retryable": False,
                "message": "Pending replacement is missing slot_id.",
            }
        replace_req = ReplaceAppointmentRequest(slot_id=pending.args.slot_id)
        request_sent = True
        replaced = await deps.client.replace_appointment(
            appt_id,
            replace_req,
            verification_token=token,
            expected_version=pending.args.expected_version,
            idempotency_key=pending.idempotency_key,
            client_ip_hash=req_ctx.client_ip_hash,
            session_ref_hash=req_ctx.session_ref_hash,
        )
        new_appt = replaced.new_appointment
        store_verification_token(
            target_state,
            new_appt.id,
            replaced.verification_token,
            replaced.verification_token_expires_at,
            starts_at=new_appt.starts_at,
        )
        display_time = format_clinic_datetime(new_appt.starts_at, deps.time_zone)
        set_pending_action(target_state, None)
        set_last_action_outcome(
            target_state,
            LastActionOutcome(
                action_type=PendingActionType.REPLACE,
                status="succeeded",
                summary=f"Replaced appointment with {new_appt.type_name} on {display_time}",
                appointment_id=new_appt.id,
                code_last4=new_appt.confirmation_code[-4:],
                occurred_at=now,
            ),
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
        if request_sent:
            logger.error("commit_post_send_unexpected_error", error_type=type(exc).__name__)
            return _unknown_outcome_response(pending.action_type)
        return map_api_error(exc, state=target_state, appointment_id=appt_id)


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

        return await shielded_commit(
            lambda: execute_pending_action(pending, deps=deps, state=tool_context.state),
            pending=pending,
            clock=deps.clock,
            state=tool_context.state,
            grace_seconds=deps.settings.commit_grace_timeout_seconds,
            reconcile_poll_seconds=deps.settings.commit_reconcile_poll_seconds,
        )

    return [commit_pending_action]
