"""Pure deterministic commit outcome formatting shared by web gateway and voice pipeline."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from riverbend_agent.policy.redaction import redact_output
from riverbend_contracts import ErrorCode, PendingActionType

_VALID_ACTION_TYPES: frozenset[str] = frozenset(t.value for t in PendingActionType)


def _format_ok_outcome(
    action_type: PendingActionType,
    result: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    if action_type == PendingActionType.REPLACE:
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

    appt = result.get("appointment") or {}
    type_name = str(appt.get("type_name") or "Appointment")
    display_time = str(appt.get("display_time") or "")
    if action_type == PendingActionType.BOOK:
        code = str(result.get("confirmation_code") or appt.get("confirmation_code") or "")
        msg = f"Booked: {type_name}, {display_time}. Confirmation code {code}."
        return msg, {
            "status": "succeeded",
            "action_type": action_type.value,
            "confirmation_code": code,
            "appointment_id": appt.get("id"),
        }
    if action_type == PendingActionType.RESCHEDULE:
        code = str(result.get("confirmation_code") or appt.get("confirmation_code") or "")
        msg = f"Rescheduled: {type_name} to {display_time}. Your confirmation code remains {code}."
        return msg, {
            "status": "succeeded",
            "action_type": action_type.value,
            "confirmation_code": code,
            "appointment_id": appt.get("id"),
        }
    if action_type == PendingActionType.CANCEL:
        msg = f"Cancelled: {type_name} on {display_time}."
        return msg, {
            "status": "succeeded",
            "action_type": action_type.value,
            "appointment_id": appt.get("id"),
        }
    # CONFIRM
    msg = f"Confirmed attendance: {type_name} on {display_time}."
    return msg, {
        "status": "succeeded",
        "action_type": action_type.value,
        "appointment_id": appt.get("id"),
    }


def _format_error_outcome(
    action_type: PendingActionType,
    result: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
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


def format_commit_outcome(
    action_type: PendingActionType,
    result: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Build a deterministic patient-facing message and structured outcome metadata."""
    status = str(result.get("status", "error"))
    if status == "ok":
        return _format_ok_outcome(action_type, result)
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
    return _format_error_outcome(action_type, result)


def resolve_commit_action_type(
    result: Mapping[str, Any],
    state_delta: Mapping[str, Any] | None = None,
    fallback: PendingActionType = PendingActionType.BOOK,
) -> PendingActionType:
    """Resolve the PendingActionType from a commit tool result or captured state_delta."""
    raw = result.get("action_type")
    if isinstance(raw, str) and raw in _VALID_ACTION_TYPES:
        return PendingActionType(raw)
    if state_delta is not None:
        last_out = state_delta.get("last_action_outcome")
        if isinstance(last_out, Mapping):
            raw_out = last_out.get("action_type")
            if isinstance(raw_out, str) and raw_out in _VALID_ACTION_TYPES:
                return PendingActionType(raw_out)
    return fallback


def build_outcome_payload(
    result: Mapping[str, Any],
    *,
    state_delta: Mapping[str, Any] | None = None,
    fallback_action_type: PendingActionType = PendingActionType.BOOK,
) -> dict[str, Any]:
    """Build the redacted VoiceEvent Outcome payload (SSE done outcome shape + message)."""
    action_type = resolve_commit_action_type(result, state_delta, fallback=fallback_action_type)
    msg, meta = format_commit_outcome(action_type, result)
    return {**meta, "message": redact_output(msg)}
