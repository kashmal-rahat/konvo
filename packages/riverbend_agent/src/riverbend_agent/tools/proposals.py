"""Two-phase commit proposal tools (book, reschedule, cancel, confirm, replace)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from google.adk.tools.tool_context import ToolContext
from pydantic import ValidationError

from riverbend_agent.pending import (
    create_book_pending_action,
    create_cancel_pending_action,
    create_confirm_pending_action,
    create_replace_pending_action,
    create_reschedule_pending_action,
)
from riverbend_agent.state import (
    get_offered_slot,
    get_temp_request_context,
    get_turn_count,
    set_pending_action,
)
from riverbend_agent.tools._common import (
    APPOINTMENT_TYPE_NAMES,
    TWENTY_FOUR_HOUR_ADVISORY,
    ToolDependencies,
    format_clinic_datetime,
    map_api_error,
    parse_iso_date,
    parse_uuid,
    resolve_verification_token,
)
from riverbend_contracts import AppointmentStatus, ErrorCode, PatientInput

ToolFunc = Callable[..., Awaitable[dict[str, Any]]]


def build_proposal_tools(deps: ToolDependencies) -> list[ToolFunc]:
    """Create all five propose_* tools for two-phase commit readbacks."""

    async def propose_booking(
        slot_id: str,
        patient_name: str,
        patient_dob: str,
        tool_context: ToolContext,
    ) -> dict[str, Any]:
        """Prepare a new appointment booking for explicit patient confirmation.

        Seals patient name and date of birth in memory/ciphertext so raw PII is
        never persisted in session state.

        Args:
            slot_id: Exact signed slot_id returned by find_available_slots.
            patient_name: Patient's full name.
            patient_dob: Patient's date of birth in YYYY-MM-DD format.
        """
        now = deps.clock.now()
        cleaned_slot_id = slot_id.strip()
        parsed_dob = parse_iso_date(patient_dob)
        if parsed_dob is None:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "patient_dob must be a valid date in YYYY-MM-DD format.",
            }
        if parsed_dob > now.astimezone(deps.time_zone).date():
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "patient_dob cannot be in the future.",
            }
        try:
            validated_patient = PatientInput(name=patient_name, dob=parsed_dob)
        except ValidationError:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "Provide a valid patient_name and patient_dob (YYYY-MM-DD).",
            }

        offered = get_offered_slot(tool_context.state, cleaned_slot_id)
        if offered is None:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_SLOT_ID.value,
                "retryable": False,
                "message": (
                    "That slot_id was not returned by find_available_slots in this session. "
                    "Search availability first and use an offered slot_id."
                ),
            }
        if offered.for_appointment_id is not None:
            return {
                "status": "error",
                "code": ErrorCode.SLOT_SCOPE_MISMATCH.value,
                "retryable": False,
                "message": (
                    "That slot is scoped to modifying an existing appointment and cannot be "
                    "used for a new booking. Call find_available_slots without for_appointment_id."
                ),
            }

        type_name = APPOINTMENT_TYPE_NAMES[offered.type_id]
        display_time = format_clinic_datetime(offered.starts_at, deps.time_zone)
        pending = create_book_pending_action(
            slot_id=offered.slot_id,
            type_id=offered.type_id,
            type_name=type_name,
            starts_at=offered.starts_at,
            ends_at=offered.ends_at,
            display_time=display_time,
            patient_name=validated_patient.name,
            patient_dob=validated_patient.dob,
            sealer=deps.sealer,
            now=now,
            proposed_at_turn=get_turn_count(tool_context.state),
            ttl_minutes=deps.settings.pending_action_ttl_minutes,
        )
        set_pending_action(tool_context.state, pending)
        dob = validated_patient.dob
        patient_readback = (
            f"{validated_patient.name}, born {dob.strftime('%B')} {dob.day}, {dob.year}"
        )
        return {
            "status": "pending_confirmation",
            "pending_action_id": pending.pending_action_id,
            "action_type": pending.action_type.value,
            "readback": pending.readback,
            "patient_readback": patient_readback,
            "advisory_note": pending.advisory_note,
            "expires_at": pending.expires_at.isoformat(),
        }

    async def propose_reschedule(
        appointment_id: str,
        slot_id: str,
        tool_context: ToolContext,
    ) -> dict[str, Any]:
        """Prepare a same-type appointment reschedule for explicit patient confirmation.

        Rejects appointment type changes locally before calling the server mutation.

        Args:
            appointment_id: UUID of the verified appointment to reschedule.
            slot_id: Signed slot_id returned by find_available_slots (same appointment type).
        """
        appt_uuid = parse_uuid(appointment_id)
        if appt_uuid is None:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "appointment_id must be a valid UUID.",
            }

        now = deps.clock.now()
        token_or_err = resolve_verification_token(tool_context.state, appt_uuid, now=now)
        if isinstance(token_or_err, dict):
            return token_or_err
        token = token_or_err

        offered = get_offered_slot(tool_context.state, slot_id.strip())
        if offered is None:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_SLOT_ID.value,
                "retryable": False,
                "message": (
                    "That slot_id was not returned by find_available_slots in this session. "
                    "Search availability first."
                ),
            }
        if offered.for_appointment_id is not None and offered.for_appointment_id != appt_uuid:
            return {
                "status": "error",
                "code": ErrorCode.SLOT_SCOPE_MISMATCH.value,
                "retryable": False,
                "message": "That slot is scoped to a different appointment.",
            }

        req_ctx = get_temp_request_context(tool_context.state)
        try:
            current_resp = await deps.client.get_appointment(
                appt_uuid,
                verification_token=token,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc, state=tool_context.state, appointment_id=appt_uuid)

        current = current_resp.appointment
        if current.status == AppointmentStatus.CANCELLED:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_STATE.value,
                "retryable": False,
                "message": "That appointment is already cancelled and cannot be rescheduled.",
            }
        if current.is_past or current.starts_at <= now:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_STATE.value,
                "retryable": False,
                "message": "Past appointments cannot be rescheduled.",
            }
        if offered.type_id != current.type_id:
            return {
                "status": "error",
                "code": ErrorCode.TYPE_CHANGE_NOT_ALLOWED.value,
                "retryable": False,
                "message": (
                    "Rescheduling must keep the same appointment type "
                    f"({current.type_name}). Changing to {APPOINTMENT_TYPE_NAMES[offered.type_id]} "
                    "requires cancelling this appointment and booking a new one with a new "
                    "confirmation code; explain this and use propose_replacement."
                ),
            }

        advisory_parts: list[str] = []
        if (current.starts_at - now) < timedelta(hours=24):
            advisory_parts.append(TWENTY_FOUR_HOUR_ADVISORY)
        if current.status == AppointmentStatus.CONFIRMED:
            advisory_parts.append(
                "Rescheduling resets your attendance confirmation status to booked."
            )
        advisory = " ".join(advisory_parts) if advisory_parts else None
        pending = create_reschedule_pending_action(
            appointment_id=current.id,
            expected_version=current.version,
            slot_id=offered.slot_id,
            type_id=current.type_id,
            type_name=current.type_name,
            original_starts_at=current.starts_at,
            original_display_time=format_clinic_datetime(current.starts_at, deps.time_zone),
            new_starts_at=offered.starts_at,
            new_ends_at=offered.ends_at,
            new_display_time=format_clinic_datetime(offered.starts_at, deps.time_zone),
            advisory_note=advisory,
            now=now,
            proposed_at_turn=get_turn_count(tool_context.state),
            ttl_minutes=deps.settings.pending_action_ttl_minutes,
        )
        set_pending_action(tool_context.state, pending)
        return {
            "status": "pending_confirmation",
            "pending_action_id": pending.pending_action_id,
            "action_type": pending.action_type.value,
            "readback": pending.readback,
            "advisory_note": pending.advisory_note,
            "expires_at": pending.expires_at.isoformat(),
        }

    async def propose_cancellation(
        appointment_id: str,
        tool_context: ToolContext,
    ) -> dict[str, Any]:
        """Prepare an appointment cancellation for explicit patient confirmation.

        Includes the 24-hour advisory policy note when the appointment is within 24 hours.

        Args:
            appointment_id: UUID of the verified appointment to cancel.
        """
        appt_uuid = parse_uuid(appointment_id)
        if appt_uuid is None:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "appointment_id must be a valid UUID.",
            }

        now = deps.clock.now()
        token_or_err = resolve_verification_token(tool_context.state, appt_uuid, now=now)
        if isinstance(token_or_err, dict):
            return token_or_err
        token = token_or_err

        req_ctx = get_temp_request_context(tool_context.state)
        try:
            current_resp = await deps.client.get_appointment(
                appt_uuid,
                verification_token=token,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc, state=tool_context.state, appointment_id=appt_uuid)

        current = current_resp.appointment
        if current.status == AppointmentStatus.CANCELLED:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_STATE.value,
                "retryable": False,
                "message": "That appointment is already cancelled.",
            }
        if current.is_past or current.starts_at <= now:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_STATE.value,
                "retryable": False,
                "message": "Past appointments cannot be cancelled.",
            }

        advisory = (
            TWENTY_FOUR_HOUR_ADVISORY if (current.starts_at - now) < timedelta(hours=24) else None
        )
        pending = create_cancel_pending_action(
            appointment_id=current.id,
            expected_version=current.version,
            type_id=current.type_id,
            type_name=current.type_name,
            starts_at=current.starts_at,
            display_time=format_clinic_datetime(current.starts_at, deps.time_zone),
            advisory_note=advisory,
            now=now,
            proposed_at_turn=get_turn_count(tool_context.state),
            ttl_minutes=deps.settings.pending_action_ttl_minutes,
        )
        set_pending_action(tool_context.state, pending)
        return {
            "status": "pending_confirmation",
            "pending_action_id": pending.pending_action_id,
            "action_type": pending.action_type.value,
            "readback": pending.readback,
            "advisory_note": pending.advisory_note,
            "expires_at": pending.expires_at.isoformat(),
        }

    async def propose_confirmation(
        appointment_id: str,
        tool_context: ToolContext,
    ) -> dict[str, Any]:
        """Prepare an attendance confirmation for an upcoming booked appointment.

        Args:
            appointment_id: UUID of the verified appointment to confirm.
        """
        appt_uuid = parse_uuid(appointment_id)
        if appt_uuid is None:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "appointment_id must be a valid UUID.",
            }

        now = deps.clock.now()
        token_or_err = resolve_verification_token(tool_context.state, appt_uuid, now=now)
        if isinstance(token_or_err, dict):
            return token_or_err
        token = token_or_err

        req_ctx = get_temp_request_context(tool_context.state)
        try:
            current_resp = await deps.client.get_appointment(
                appt_uuid,
                verification_token=token,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc, state=tool_context.state, appointment_id=appt_uuid)

        current = current_resp.appointment
        if current.status == AppointmentStatus.CONFIRMED:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_STATE.value,
                "retryable": False,
                "message": "That appointment is already confirmed.",
            }
        if current.status == AppointmentStatus.CANCELLED:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_STATE.value,
                "retryable": False,
                "message": "That appointment is cancelled and cannot be confirmed.",
            }
        if current.is_past or current.starts_at <= now:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_STATE.value,
                "retryable": False,
                "message": "Past appointments cannot be confirmed.",
            }

        pending = create_confirm_pending_action(
            appointment_id=current.id,
            expected_version=current.version,
            type_id=current.type_id,
            type_name=current.type_name,
            starts_at=current.starts_at,
            display_time=format_clinic_datetime(current.starts_at, deps.time_zone),
            now=now,
            proposed_at_turn=get_turn_count(tool_context.state),
            ttl_minutes=deps.settings.pending_action_ttl_minutes,
        )
        set_pending_action(tool_context.state, pending)
        return {
            "status": "pending_confirmation",
            "pending_action_id": pending.pending_action_id,
            "action_type": pending.action_type.value,
            "readback": pending.readback,
            "advisory_note": pending.advisory_note,
            "expires_at": pending.expires_at.isoformat(),
        }

    async def propose_replacement(
        appointment_id: str,
        slot_id: str,
        tool_context: ToolContext,
    ) -> dict[str, Any]:
        """Prepare an atomic cancel + rebook replacement (for changing appointment type).

        The readback states plainly that this cancels the existing appointment and
        books a new appointment with a new confirmation code.

        Args:
            appointment_id: UUID of the verified appointment to cancel and replace.
            slot_id: Signed slot_id returned by find_available_slots for the new appointment type.
        """
        appt_uuid = parse_uuid(appointment_id)
        if appt_uuid is None:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "appointment_id must be a valid UUID.",
            }

        now = deps.clock.now()
        token_or_err = resolve_verification_token(tool_context.state, appt_uuid, now=now)
        if isinstance(token_or_err, dict):
            return token_or_err
        token = token_or_err

        offered = get_offered_slot(tool_context.state, slot_id.strip())
        if offered is None:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_SLOT_ID.value,
                "retryable": False,
                "message": (
                    "That slot_id was not returned by find_available_slots in this session. "
                    "Search availability first."
                ),
            }
        if offered.for_appointment_id is not None and offered.for_appointment_id != appt_uuid:
            return {
                "status": "error",
                "code": ErrorCode.SLOT_SCOPE_MISMATCH.value,
                "retryable": False,
                "message": "That slot is scoped to a different appointment.",
            }

        req_ctx = get_temp_request_context(tool_context.state)
        try:
            current_resp = await deps.client.get_appointment(
                appt_uuid,
                verification_token=token,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc, state=tool_context.state, appointment_id=appt_uuid)

        current = current_resp.appointment
        if current.status == AppointmentStatus.CANCELLED:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_STATE.value,
                "retryable": False,
                "message": "That appointment is already cancelled and cannot be replaced.",
            }
        if current.is_past or current.starts_at <= now:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_STATE.value,
                "retryable": False,
                "message": "Past appointments cannot be replaced.",
            }

        advisory = (
            TWENTY_FOUR_HOUR_ADVISORY if (current.starts_at - now) < timedelta(hours=24) else None
        )
        new_type_name = APPOINTMENT_TYPE_NAMES[offered.type_id]
        pending = create_replace_pending_action(
            appointment_id=current.id,
            expected_version=current.version,
            slot_id=offered.slot_id,
            original_type_id=current.type_id,
            original_type_name=current.type_name,
            original_starts_at=current.starts_at,
            original_display_time=format_clinic_datetime(current.starts_at, deps.time_zone),
            new_type_id=offered.type_id,
            new_type_name=new_type_name,
            new_starts_at=offered.starts_at,
            new_ends_at=offered.ends_at,
            new_display_time=format_clinic_datetime(offered.starts_at, deps.time_zone),
            advisory_note=advisory,
            now=now,
            proposed_at_turn=get_turn_count(tool_context.state),
            ttl_minutes=deps.settings.pending_action_ttl_minutes,
        )
        set_pending_action(tool_context.state, pending)
        return {
            "status": "pending_confirmation",
            "pending_action_id": pending.pending_action_id,
            "action_type": pending.action_type.value,
            "readback": pending.readback,
            "advisory_note": pending.advisory_note,
            "expires_at": pending.expires_at.isoformat(),
        }

    return [
        propose_booking,
        propose_reschedule,
        propose_cancellation,
        propose_confirmation,
        propose_replacement,
    ]
