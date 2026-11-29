"""Patient identity verification tool (verify_patient)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from google.adk.tools.tool_context import ToolContext
from pydantic import ValidationError

from riverbend_agent.state import (
    get_temp_request_context,
    increment_failed_verifications,
    reset_failed_verifications,
    store_verification_token,
)
from riverbend_agent.tools._common import (
    ToolDependencies,
    format_appointment_for_model,
    map_api_error,
    parse_iso_date,
)
from riverbend_contracts import (
    ErrorCode,
    SearchAppointmentsRequest,
    is_valid_confirmation_code,
    normalize_confirmation_code,
)

ToolFunc = Callable[..., Awaitable[dict[str, Any]]]


def build_verification_tools(deps: ToolDependencies) -> list[ToolFunc]:
    """Create the verify_patient tool."""

    def _not_found(tool_context: ToolContext, *, malformed_code: bool) -> dict[str, Any]:
        failed = increment_failed_verifications(tool_context.state)
        handoff_recommended = failed >= deps.settings.max_verification_failures_before_handoff
        if handoff_recommended:
            message = (
                "No matching appointment was found after multiple attempts. "
                "Offer to hand off to clinic staff."
            )
        elif malformed_code:
            message = (
                "That is not a valid confirmation code: codes have 8 letters and digits "
                "(for example 7KQ4-M2XD). Ask the patient to check it, or to verify with "
                "their full name and date of birth instead."
            )
        else:
            message = (
                "No matching appointment was found. Please double-check the "
                "confirmation code or patient name and date of birth."
            )
        return {
            "status": "not_found",
            "failed_attempts": failed,
            "handoff_recommended": handoff_recommended,
            "message": message,
        }

    async def verify_patient(
        tool_context: ToolContext,
        confirmation_code: str | None = None,
        patient_name: str | None = None,
        patient_dob: str | None = None,
        include_recent: bool = False,
    ) -> dict[str, Any]:
        """Verify a patient and look up matching appointments by confirmation code or name + DOB.

        Stores only opaque appointment-scoped verification tokens in session state
        (never raw patient name or date of birth).

        Args:
            confirmation_code: Optional 8-character confirmation code (hyphens/spaces allowed).
            patient_name: Optional patient full name (must be paired with patient_dob).
            patient_dob: Optional patient date of birth in YYYY-MM-DD format (paired with name).
            include_recent: If True on name+DOB lookup, also include recent past/cancelled visits.
        """
        cleaned_code = confirmation_code.strip() if confirmation_code else None
        cleaned_name = patient_name.strip() if patient_name else None
        cleaned_dob_str = patient_dob.strip() if patient_dob else None

        parsed_dob = None
        if cleaned_dob_str is not None:
            parsed_dob = parse_iso_date(cleaned_dob_str)
            if parsed_dob is None:
                return {
                    "status": "error",
                    "code": ErrorCode.VALIDATION_ERROR.value,
                    "retryable": False,
                    "message": "patient_dob must be a valid date in YYYY-MM-DD format.",
                }

        # A code-only attempt that is still malformed after normalization is a failed
        # verification attempt like any wrong code, so it counts toward the handoff (F-09).
        # The API is not called: there is nothing it could match.
        code_only = cleaned_code is not None and cleaned_name is None and parsed_dob is None
        if (
            code_only
            and cleaned_code is not None
            and not is_valid_confirmation_code(normalize_confirmation_code(cleaned_code))
        ):
            return _not_found(tool_context, malformed_code=True)

        try:
            search_req = SearchAppointmentsRequest(
                code=cleaned_code,
                name=cleaned_name,
                dob=parsed_dob,
                include_recent=include_recent,
            )
        except ValidationError:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": (
                    "Provide either a valid 8-character confirmation_code OR both "
                    "patient_name and patient_dob (YYYY-MM-DD), not both."
                ),
            }

        req_ctx = get_temp_request_context(tool_context.state)
        try:
            response = await deps.client.search_appointments(
                search_req,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc)

        if not response.results:
            return _not_found(tool_context, malformed_code=False)

        reset_failed_verifications(tool_context.state)
        appointments_out: list[dict[str, Any]] = []
        for item in response.results:
            store_verification_token(
                tool_context.state,
                item.appointment.id,
                item.verification_token,
                item.verification_token_expires_at,
                starts_at=item.appointment.starts_at,
            )
            appointments_out.append(
                format_appointment_for_model(item.appointment, tz=deps.time_zone)
            )

        return {
            "status": "ok",
            "appointments": appointments_out,
        }

    return [verify_patient]
