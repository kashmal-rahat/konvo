"""Availability search tool (find_available_slots)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, time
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

        This is the authority on whether a date can be booked: call it before accepting or
        refusing any requested date. Dates after the clinic's booking window return
        ``invalid_date_range``. Each returned slot carries a short per-session ``slot_ref``
        (e.g. ``S1``) to pass to ``propose_booking``, ``propose_reschedule``, or
        ``propose_replacement``.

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
        query = _parse_availability_query(
            type_id=type_id,
            date_from=date_from,
            date_to=date_to,
            time_from=time_from,
            time_to=time_to,
            preferred_time=preferred_time,
            limit=limit,
        )
        if isinstance(query, dict):
            return query

        scope = _resolve_appointment_scope(deps, tool_context, for_appointment_id)
        if isinstance(scope, dict):
            return scope
        appt_uuid, verification_token = scope

        req_ctx = get_temp_request_context(tool_context.state)
        try:
            response = await deps.client.find_availability(
                type_id=query.type_id,
                date_from=query.date_from,
                date_to=query.date_to,
                time_from=query.time_from,
                time_to=query.time_to,
                preferred_time=query.preferred_time,
                limit=query.limit,
                cursor=cursor.strip() if cursor and cursor.strip() else None,
                for_appointment_id=appt_uuid,
                verification_token=verification_token,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc, state=tool_context.state, appointment_id=appt_uuid)

        refs_by_id = record_offered_slots(
            tool_context.state,
            response.slots,
            for_appointment_id=appt_uuid,
        )
        serialized_slots = [
            {
                "slot_ref": refs_by_id[slot.slot_id],
                "type_id": slot.type_id.value,
                "starts_at": slot.starts_at.isoformat(),
                "ends_at": slot.ends_at.isoformat(),
                "duration_minutes": slot.duration_minutes,
                "display_label": slot.display_label,
            }
            for slot in response.slots
        ]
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


@dataclass(frozen=True, slots=True)
class _AvailabilityQuery:
    """Validated find_available_slots arguments."""

    type_id: AppointmentTypeId
    date_from: date
    date_to: date
    time_from: time | None
    time_to: time | None
    preferred_time: time | None
    limit: int


def _tool_error(
    message: str, code: ErrorCode = ErrorCode.VALIDATION_ERROR, **extra: list[str]
) -> dict[str, Any]:
    return {"status": "error", "code": code.value, "retryable": False, **extra, "message": message}


def _parse_optional_time(raw: str | None, name: str) -> time | dict[str, Any] | None:
    """Parse an optional HH:MM argument; return an error dict when it is malformed."""
    if raw is None:
        return None
    parsed = parse_local_time(raw)
    if parsed is None:
        return _tool_error(f"{name} must use HH:MM local wall-clock format.")
    return parsed


def _parse_availability_query(
    *,
    type_id: str,
    date_from: str,
    date_to: str,
    time_from: str | None,
    time_to: str | None,
    preferred_time: str | None,
    limit: int,
) -> _AvailabilityQuery | dict[str, Any]:
    """Validate search arguments in a fixed order; the first problem found is returned."""
    try:
        parsed_type = AppointmentTypeId(type_id.strip().lower())
    except ValueError:
        return _tool_error(
            "Invalid appointment type_id.",
            allowed_types=[member.value for member in AppointmentTypeId],
        )

    parsed_from = parse_iso_date(date_from)
    parsed_to = parse_iso_date(date_to)
    if parsed_from is None or parsed_to is None:
        return _tool_error("Dates date_from and date_to must use YYYY-MM-DD format.")
    if parsed_from > parsed_to:
        return _tool_error(
            "date_from must be on or before date_to.", code=ErrorCode.INVALID_DATE_RANGE
        )

    parsed_time_from = _parse_optional_time(time_from, "time_from")
    if isinstance(parsed_time_from, dict):
        return parsed_time_from
    parsed_time_to = _parse_optional_time(time_to, "time_to")
    if isinstance(parsed_time_to, dict):
        return parsed_time_to
    if (
        parsed_time_from is not None
        and parsed_time_to is not None
        and parsed_time_from > parsed_time_to
    ):
        return _tool_error("time_from must be on or before time_to.")

    parsed_preferred = _parse_optional_time(preferred_time, "preferred_time")
    if isinstance(parsed_preferred, dict):
        return parsed_preferred

    if limit < 1 or limit > 20:
        return _tool_error("limit must be between 1 and 20.")

    return _AvailabilityQuery(
        type_id=parsed_type,
        date_from=parsed_from,
        date_to=parsed_to,
        time_from=parsed_time_from,
        time_to=parsed_time_to,
        preferred_time=parsed_preferred,
        limit=limit,
    )


def _resolve_appointment_scope(
    deps: ToolDependencies,
    tool_context: ToolContext,
    for_appointment_id: str | None,
) -> tuple[UUID | None, str | None] | dict[str, Any]:
    """For a reschedule/replacement search, resolve the appointment id and its token."""
    if for_appointment_id is None or not for_appointment_id.strip():
        return None, None
    appt_uuid = parse_uuid(for_appointment_id)
    if appt_uuid is None:
        return _tool_error("for_appointment_id must be a valid appointment UUID.")
    token_or_err = resolve_verification_token(tool_context.state, appt_uuid, now=deps.clock.now())
    if isinstance(token_or_err, dict):
        return token_or_err
    return appt_uuid, token_or_err
