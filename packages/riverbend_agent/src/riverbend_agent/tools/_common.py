"""Shared helpers, validation, and RFC 9457 error mapping for riverbend_agent tools."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import StrEnum
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import structlog

from riverbend_agent.client import (
    SchedulingApiClient,
    SchedulingApiError,
    SchedulingApiResponseError,
    SchedulingApiTimeoutError,
    SchedulingApiTransportError,
)
from riverbend_agent.clock import Clock
from riverbend_agent.config import AgentSettings
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.state import WritableState, clear_verification_token, get_verification_token
from riverbend_contracts import AppointmentSummary, AppointmentTypeId, ErrorCode, OfficeHours

logger = structlog.get_logger(__name__)

TWENTY_FOUR_HOUR_ADVISORY = "Please cancel or reschedule at least 24 hours before your appointment."


class AgentToolCode(StrEnum):
    """Typed agent-internal tool error/outcome codes (outside scheduling-api ErrorCode)."""

    NO_PENDING_ACTION = "no_pending_action"
    PENDING_ACTION_EXPIRED = "pending_action_expired"
    PENDING_ACTION_INVALID = "pending_action_invalid"
    OUTCOME_UNKNOWN = "outcome_unknown"


APPOINTMENT_TYPE_NAMES: dict[AppointmentTypeId, str] = {
    AppointmentTypeId.NEW_PATIENT: "New Patient Visit",
    AppointmentTypeId.FOLLOW_UP: "Follow-up Visit",
    AppointmentTypeId.ANNUAL_PHYSICAL: "Annual Physical",
    AppointmentTypeId.LAB_WORK: "Lab Work",
}


@dataclass(frozen=True, slots=True)
class ToolDependencies:
    """Injected runtime dependencies shared across all agent tools."""

    client: SchedulingApiClient
    clock: Clock
    sealer: PendingActionSealer
    settings: AgentSettings
    time_zone: ZoneInfo = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "time_zone", ZoneInfo(self.settings.clinic_time_zone))


def format_clinic_datetime(moment: datetime, tz: ZoneInfo) -> str:
    """Format a timezone-aware datetime like 'Thu Dec 3, 2026, 10:00 AM MST' cross-platform."""
    local_dt = moment.astimezone(tz)
    weekday = local_dt.strftime("%a")
    month = local_dt.strftime("%b")
    hour_12 = local_dt.hour % 12 or 12
    meridiem = "AM" if local_dt.hour < 12 else "PM"
    tz_abbr = local_dt.tzname() or ""
    return (
        f"{weekday} {month} {local_dt.day}, {local_dt.year}, "
        f"{hour_12}:{local_dt.minute:02d} {meridiem} {tz_abbr}"
    ).strip()


def parse_uuid(raw: str) -> UUID | None:
    """Parse a UUID string safely, returning None on invalid input."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return UUID(cleaned)
    except ValueError:
        return None


def parse_iso_date(raw: str) -> date | None:
    """Parse a strict YYYY-MM-DD ISO date string safely, returning None on invalid input."""
    cleaned = raw.strip()
    if len(cleaned) != 10:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def parse_local_time(raw: str) -> time | None:
    """Parse an HH:MM or HH:MM:SS local wall-clock time safely, returning None on invalid input."""
    cleaned = raw.strip()
    if len(cleaned) not in {5, 8}:
        return None
    try:
        parsed = time.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return None
    return parsed


def format_appointment_for_model(
    appt: AppointmentSummary,
    *,
    tz: ZoneInfo,
    include_full_code: bool = False,
) -> dict[str, Any]:
    """Serialize an AppointmentSummary for model consumption with Denver display time."""
    payload: dict[str, Any] = {
        "appointment_id": str(appt.id),
        "type_id": appt.type_id.value,
        "type_name": appt.type_name,
        "duration_minutes": appt.duration_minutes,
        "starts_at": appt.starts_at.isoformat(),
        "ends_at": appt.ends_at.isoformat(),
        "display_time": format_clinic_datetime(appt.starts_at, tz),
        "status": appt.status.value,
        "is_past": appt.is_past,
        "version": appt.version,
        "confirmation_code_last4": appt.confirmation_code[-4:],
    }
    if include_full_code:
        payload["confirmation_code"] = appt.confirmation_code
    return payload


def format_office_hours_summary(hours: OfficeHours) -> str:
    """Format grounded OfficeHours into a concise summary string."""
    days = [
        ("Mon", hours.monday),
        ("Tue", hours.tuesday),
        ("Wed", hours.wednesday),
        ("Thu", hours.thursday),
        ("Fri", hours.friday),
        ("Sat", hours.saturday),
        ("Sun", hours.sunday),
    ]
    parts = [
        f"{label} {day.open.strftime('%H:%M')}-{day.close.strftime('%H:%M')}"
        if day is not None
        else f"{label} Closed"
        for label, day in days
    ]
    return "; ".join(parts)


def resolve_verification_token(
    state: WritableState,
    appointment_id: UUID,
    *,
    now: datetime,
) -> str | dict[str, Any]:
    """Return the token string if valid, or a structured error dict (clearing expired tokens)."""
    entry = get_verification_token(state, appointment_id)
    if entry is None:
        return {
            "status": "error",
            "code": ErrorCode.VERIFICATION_FAILED.value,
            "retryable": False,
            "requires_verification": True,
            "message": (
                "Patient verification is required for this appointment. "
                "Call verify_patient with a confirmation code or full name and date of birth."
            ),
        }
    if entry.is_expired(now):
        clear_verification_token(state, appointment_id)
        return {
            "status": "error",
            "code": ErrorCode.VERIFICATION_EXPIRED.value,
            "retryable": False,
            "requires_reverification": True,
            "message": (
                "Verification for this appointment has expired. Please ask the patient "
                "to re-verify with their confirmation code or name and date of birth."
            ),
        }
    return entry.token


def map_api_error(  # noqa: C901
    exc: Exception,
    *,
    state: WritableState | None = None,
    appointment_id: UUID | None = None,
) -> dict[str, Any]:
    """Translate client exceptions into structured, PII-free, model-readable error dicts."""
    if isinstance(exc, SchedulingApiError):
        if exc.code == ErrorCode.VERIFICATION_EXPIRED:
            if state is not None and appointment_id is not None:
                clear_verification_token(state, appointment_id)
            return {
                "status": "error",
                "code": ErrorCode.VERIFICATION_EXPIRED.value,
                "retryable": False,
                "requires_reverification": True,
                "message": (
                    "Verification for this appointment has expired. Please ask the patient "
                    "to re-verify with their confirmation code or name and date of birth."
                ),
            }
        if exc.code == ErrorCode.VERIFICATION_FAILED:
            if state is not None and appointment_id is not None:
                clear_verification_token(state, appointment_id)
            return {
                "status": "error",
                "code": ErrorCode.VERIFICATION_FAILED.value,
                "retryable": False,
                "requires_verification": True,
                "message": (
                    "Verification for this appointment failed. Please verify the patient "
                    "with their confirmation code or name and date of birth."
                ),
            }
        if exc.code == ErrorCode.UNAUTHENTICATED:
            # Service-to-service auth failure must never be conflated with patient verification.
            return {
                "status": "error",
                "code": ErrorCode.UNAUTHENTICATED.value,
                "retryable": False,
                "message": (
                    "The scheduling service could not authenticate this request. "
                    "Please try again shortly or offer a staff handoff."
                ),
            }
        if exc.code == ErrorCode.VERIFICATION_LOCKED:
            result: dict[str, Any] = {
                "status": "error",
                "code": ErrorCode.VERIFICATION_LOCKED.value,
                "retryable": False,
                "handoff_recommended": True,
                "message": exc.detail,
            }
            if exc.retry_after_seconds is not None:
                result["retry_after_seconds"] = exc.retry_after_seconds
            return result

        payload: dict[str, Any] = {
            "status": "error",
            "code": exc.code.value,
            "retryable": exc.is_retryable_read,
            "message": exc.detail,
        }
        if exc.retry_after_seconds is not None:
            payload["retry_after_seconds"] = exc.retry_after_seconds
        return payload

    if isinstance(exc, SchedulingApiTimeoutError):
        return {
            "status": "error",
            "code": ErrorCode.SERVICE_UNAVAILABLE.value,
            "retryable": True,
            "message": "The scheduling service timed out. Please try again shortly.",
        }

    if isinstance(exc, SchedulingApiResponseError):
        return {
            "status": "error",
            "code": ErrorCode.SERVICE_UNAVAILABLE.value,
            "retryable": True,
            "message": (
                "The scheduling service returned an unexpected response. Please try again shortly."
            ),
        }

    if isinstance(exc, SchedulingApiTransportError):
        return {
            "status": "error",
            "code": ErrorCode.SERVICE_UNAVAILABLE.value,
            "retryable": True,
            "message": (
                "Unable to reach the scheduling service right now. Please try again shortly."
            ),
        }

    logger.error("tool_unexpected_error", error_type=type(exc).__name__)
    return {
        "status": "error",
        "code": ErrorCode.INTERNAL_ERROR.value,
        "retryable": False,
        "message": "An unexpected error occurred while processing the scheduling request.",
    }
