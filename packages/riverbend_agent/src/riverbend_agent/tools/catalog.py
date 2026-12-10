"""Catalog, insurance, clinic FAQ, and staff handoff tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from google.adk.tools.tool_context import ToolContext
from pydantic import ValidationError

from riverbend_agent.policy.redaction import redact_pii_for_logs
from riverbend_agent.state import (
    get_clinic_contact,
    get_temp_request_context,
    mark_handoff_requested,
    set_clinic_contact,
)
from riverbend_agent.tools._common import (
    ToolDependencies,
    format_office_hours_summary,
    map_api_error,
)
from riverbend_contracts import ClinicInfoTopic, CreateHandoffRequest, ErrorCode

ToolFunc = Callable[..., Awaitable[dict[str, Any]]]


def build_catalog_tools(deps: ToolDependencies) -> list[ToolFunc]:  # noqa: C901, PLR0915
    """Create list_appointment_types, check_insurance, get_clinic_info, request_staff_handoff."""

    async def list_appointment_types(tool_context: ToolContext) -> dict[str, Any]:
        """List the canonical outpatient appointment types and their durations."""
        req_ctx = get_temp_request_context(tool_context.state)
        try:
            types = await deps.client.list_appointment_types(
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc)

        return {
            "status": "ok",
            "appointment_types": [item.model_dump(mode="json") for item in types],
        }

    async def check_insurance(plan_name: str, tool_context: ToolContext) -> dict[str, Any]:
        """Check whether an insurance plan is accepted, ambiguous, or not accepted.

        Args:
            plan_name: Insurance carrier or plan name stated by the patient.
        """
        cleaned = plan_name.strip()
        if not cleaned or len(cleaned) > 200:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "Provide a non-empty insurance plan name (up to 200 characters).",
            }

        req_ctx = get_temp_request_context(tool_context.state)
        try:
            result = await deps.client.check_insurance(
                cleaned,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc)

        return {
            "status": "ok",
            "insurance_status": result.status.value,
            "query": result.query,
            "matched_plan": result.matched_plan,
            "candidates": list(result.candidates),
            "notes": result.notes,
        }

    async def get_clinic_info(topic: str, tool_context: ToolContext) -> dict[str, Any]:
        """Fetch grounded clinic information and FAQs by topic.

        Args:
            topic: One of hours, address, directions, parking, transit, phone, faq, or all.
        """
        normalized_topic = topic.strip().lower()
        try:
            parsed_topic = ClinicInfoTopic(normalized_topic)
        except ValueError:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "allowed_topics": [member.value for member in ClinicInfoTopic],
                "message": "Invalid clinic info topic.",
            }

        req_ctx = get_temp_request_context(tool_context.state)
        try:
            info = await deps.client.get_clinic_info(
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            return map_api_error(exc)

        set_clinic_contact(
            tool_context.state,
            clinic_phone=info.hospital.phone,
            office_hours_summary=format_office_hours_summary(info.office_hours),
        )

        base: dict[str, Any] = {
            "status": "ok",
            "topic": parsed_topic.value,
            "hospital_name": info.hospital.name,
            "department": info.hospital.department,
            "time_zone": info.hospital.time_zone,
        }
        if parsed_topic == ClinicInfoTopic.HOURS:
            base["office_hours"] = info.office_hours.model_dump(mode="json")
        elif parsed_topic == ClinicInfoTopic.ADDRESS:
            base["address"] = info.hospital.address.model_dump(mode="json")
        elif parsed_topic == ClinicInfoTopic.DIRECTIONS:
            base["address"] = info.hospital.address.model_dump(mode="json")
            base["directions"] = info.hospital.directions
        elif parsed_topic == ClinicInfoTopic.PARKING:
            base["parking"] = info.hospital.parking
        elif parsed_topic == ClinicInfoTopic.TRANSIT:
            base["public_transit"] = info.hospital.public_transit
        elif parsed_topic == ClinicInfoTopic.PHONE:
            base["phone"] = info.hospital.phone
        elif parsed_topic == ClinicInfoTopic.FAQ:
            base["faq"] = [item.model_dump(mode="json") for item in info.faq]
        else:
            base["hospital"] = info.hospital.model_dump(mode="json")
            base["office_hours"] = info.office_hours.model_dump(mode="json")
            base["faq"] = [item.model_dump(mode="json") for item in info.faq]
        return base

    async def request_staff_handoff(reason: str, tool_context: ToolContext) -> dict[str, Any]:
        """Record a staff handoff request and return the clinic phone number and office hours.

        Regex redaction scrubs DOBs, confirmation codes, emails, SSNs, and internal tokens
        from ``reason`` before forwarding, but cannot reliably detect arbitrary free-text
        patient names — always omit patient names from ``reason``.

        Args:
            reason: Concise non-PII reason the patient needs staff assistance (no patient name).
        """
        req_ctx = get_temp_request_context(tool_context.state)
        redacted_reason = redact_pii_for_logs(reason.strip())
        try:
            payload = CreateHandoffRequest(
                reason=redacted_reason,
                conversation_ref=req_ctx.session_ref_hash,
            )
        except ValidationError:
            return {
                "status": "error",
                "code": ErrorCode.VALIDATION_ERROR.value,
                "retryable": False,
                "message": "Provide a non-empty handoff reason (up to 500 characters).",
            }

        try:
            response = await deps.client.create_handoff(
                payload,
                client_ip_hash=req_ctx.client_ip_hash,
                session_ref_hash=req_ctx.session_ref_hash,
            )
        except Exception as exc:
            err = map_api_error(exc)
            err["handoff_recorded"] = False
            cached = get_clinic_contact(tool_context.state)
            if cached is not None:
                err["clinic_phone"] = cached.clinic_phone
                err["office_hours_summary"] = cached.office_hours_summary
            return err

        mark_handoff_requested(tool_context.state)
        return {
            "status": "ok",
            "handoff_recorded": True,
            "handoff_id": str(response.id),
            "handoff_status": response.status.value,
            "clinic_phone": response.clinic_phone,
            "office_hours_summary": response.office_hours_summary,
            "callback_available": False,
            "message": (
                f"Please ask the patient to call Riverbend Outpatient Scheduling at "
                f"{response.clinic_phone} during office hours ({response.office_hours_summary}). "
                "Do not promise a staff callback."
            ),
        }

    return [
        list_appointment_types,
        check_insurance,
        get_clinic_info,
        request_staff_handoff,
    ]
