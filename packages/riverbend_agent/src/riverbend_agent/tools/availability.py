"""Availability search tool (find_available_slots)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import time
from typing import Any
from uuid import UUID

from google.adk.tools.tool_context import ToolContext

from riverbend_agent.state import (
    get_temp_request_context,
    record_offered_slots,
    set_temp_last_slots,
)
from riverbend_agent.tools._common import (
    ToolDependencies,
    map_api_error,
    parse_iso_date,
    parse_local_time,
    parse_uuid,
    resolve_verification_token,
)
from riverbend_contracts import AppointmentTypeId, ErrorCode

ToolFunc = Callable[..., Awaitable[dict[str, Any]]]


def build_availability_tools(deps: ToolDependencies) -> list[ToolFunc]:
    """Create the find_available_slots tool."""

    async def find_available_slots(
        type_id: str,
        date_from: str,
        date_to: str,
        tool_context: ToolContext,
        time_from: str | None = None,
        time_to: str | None = None,
        preferred_time: str | None = None,
        limit: int = 6,
        cursor: str | None = None,
        for_appointment_id: str | None = None,
    ) -> dict[str, Any]:
        """Search open appointment slots and per-day summaries in America/Denver time.

        Args:
            type_id: Canonical appointment type id (new-patient, follow-up, annual-physical,
                or lab-work).
            date_from: Inclusive start date in YYYY-MM-DD format (America/Denver).
            date_to: Inclusive end date in YYYY-MM-DD format (America/Denver).
            time_from: Optional inclusive earliest local start time (HH:MM).
            time_to: Optional inclusive latest local start time (HH:MM).
            preferred_time: Optional target local time (HH:MM) to rank closest slots first.
            limit: Maximum number of slots to return (1 to 20, default 6).
            cursor: Optional pagination cursor returned by a previous availability response.
            for_appointment_id: Optional UUID of a verified appointment being rescheduled or
                replaced so its current slot counts as available.
        """
        try:
            parsed_type = AppointmentTypeId(type_id.strip().lower())
        except ValueError:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "allowed_types": [member.value for member in AppointmentTypeId],
                "message": "Invalid appointment type_id.",
            }

        parsed_from = parse_iso_date(date_from)
        parsed_to = parse_iso_date(date_to)
        if parsed_from is None or parsed_to is None:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "Dates date_from and date_to must use YYYY-MM-DD format.",
            }
        if parsed_from > parsed_to:
            return {
                "status": "error",
                "code": ErrorCode.INVALID_DATE_RANGE.value,
                "retryable": False,
                "message": "date_from must be on or before date_to.",
            }

        parsed_time_from: time | None = None
        if time_from is not None:
            parsed_time_from = parse_local_time(time_from)
            if parsed_time_from is None:
                return {
                    "status": "error",
                    "code": ErrorCode.VALIDATION_ERROR.value,
                    "retryable": False,
                    "message": "time_from must use HH:MM local wall-clock format.",
                }

        parsed_time_to: time | None = None
        if time_to is not None:
            parsed_time_to = parse_local_time(time_to)
            if parsed_time_to is None:
                return {
                    "status": "error",
                    "code": ErrorCode.VALIDATION_ERROR.value,
                    "retryable": False,
                    "message": "time_to must use HH:MM local wall-clock format.",
                }
        if (
            parsed_time_from is not None
            and parsed_time_to is not None
            and parsed_time_from > parsed_time_to
        ):
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "time_from must be on or before time_to.",
            }

        parsed_preferred: time | None = None
        if preferred_time is not None:
            parsed_preferred = parse_local_time(preferred_time)
            if parsed_preferred is None:
                return {
                    "status": "error",
                    "code": ErrorCode.VALIDATION_ERROR.value,
                    "retryable": False,
                    "message": "preferred_time must use HH:MM local wall-clock format.",
                }

        if limit < 1 or limit > 20:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "limit must be between 1 and 20.",
            }

        appt_uuid: UUID | None = None
        verification_token: str | None = None
        if for_appointment_id is not None and for_appointment_id.strip():
            appt_uuid = parse_uuid(for_appointment_id)
            if appt_uuid is None:
                return {
                    "status": "error",
                    "code": ErrorCode.VALIDATION_ERROR.value,
                    "retryable": False,
                    "message": "for_appointment_id must be a valid appointment UUID.",
                }
            token_or_err = resolve_verification_token(
                tool_context.state,
                appt_uuid,
                now=deps.clock.now(),
            )
            if isinstance(token_or_err, dict):
                return token_or_err
            verification_token = token_or_err

        req_ctx = get_temp_request_context(tool_context.state)
        try:
            response = await deps.client.find_availability(
                type_id=parsed_type,
                date_from=parsed_from,
                date_to=parsed_to,
                time_from=parsed_time_from,
                time_to=parsed_time_to,
                preferred_time=parsed_preferred,
                limit=limit,
                cursor=cursor.strip() if cursor and cursor.strip() else None,
                for_appointment_id=appt_uuid,
                verification_token=verification_token,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc, state=tool_context.state, appointment_id=appt_uuid)

        record_offered_slots(
            tool_context.state,
            response.slots,
            for_appointment_id=appt_uuid,
        )
        serialized_slots = [slot.model_dump(mode="json") for slot in response.slots]
        set_temp_last_slots(tool_context.state, serialized_slots)

        return {
            "status": "ok",
            "type_id": response.type_id.value,
            "time_zone": response.time_zone,
            "days": [day.model_dump(mode="json") for day in response.days],
            "slots": serialized_slots,
            "next_cursor": response.next_cursor,
        }

    return [find_available_slots]
