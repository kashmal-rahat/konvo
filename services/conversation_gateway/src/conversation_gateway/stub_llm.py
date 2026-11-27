"""Deterministic offline StubChatLlm for explicit local mode (APP_ENV=local, LLM_MODE=stub).

NEVER enabled automatically or outside local; calls real riverbend_agent tools against
scheduling-api so reviewers and Playwright E2E tests exercise the complete stack offline.
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from datetime import timedelta
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import ConfigDict, PrivateAttr

from riverbend_agent.clock import Clock, SystemClock
from riverbend_contracts import AppointmentTypeId, ClinicInfoTopic

_DATE_RE = re.compile(r"\b((?:19|20)\d{2}-\d{2}-\d{2})\b")
_CODE_RE = re.compile(r"\b([0-9A-HJKMNP-TV-Z]{4}-?[0-9A-HJKMNP-TV-Z]{4})\b", re.IGNORECASE)
_NAME_RE = re.compile(r"\b(?:for|name is|i am|i'm)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b")


def _latest_user_text(llm_request: LlmRequest) -> str:
    for content in reversed(llm_request.contents):
        if content.role == "user" and content.parts:
            texts = [p.text for p in content.parts if p.text]
            if texts:
                return " ".join(texts).strip()
    return ""


def _latest_turn_tool_responses(llm_request: LlmRequest) -> list[tuple[str, dict[str, Any]]]:
    """Return function_response payloads belonging to the current user turn."""
    responses: list[tuple[str, dict[str, Any]]] = []
    for content in reversed(llm_request.contents):
        if content.role == "user" and content.parts:
            if any(p.text for p in content.parts) and not any(
                p.function_response for p in content.parts
            ):
                break
            for part in content.parts:
                if part.function_response is not None:
                    resp = part.function_response.response
                    responses.append(
                        (
                            part.function_response.name or "",
                            dict(resp) if isinstance(resp, dict) else {},
                        )
                    )
    responses.reverse()
    return responses


def _detect_type_id(text: str) -> str:
    lower = text.lower()
    if "new patient" in lower:
        return AppointmentTypeId.NEW_PATIENT.value
    if "physical" in lower or "annual" in lower:
        return AppointmentTypeId.ANNUAL_PHYSICAL.value
    if "lab" in lower:
        return AppointmentTypeId.LAB_WORK.value
    return AppointmentTypeId.FOLLOW_UP.value


def _tool_call_response(name: str, args: dict[str, Any], call_id: str) -> LlmResponse:
    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(id=call_id, name=name, args=args))],
        ),
        partial=False,
        turn_complete=True,
    )


def _text_response(text: str) -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part.from_text(text=text)]),
        partial=False,
        turn_complete=True,
    )


class StubChatLlm(BaseLlm):
    """Deterministic local-only LLM driving real scheduling tools for offline E2E & smoke runs."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    model: str = "riverbend-local-stub"
    _clock: Clock = PrivateAttr(default_factory=SystemClock)

    def __init__(self, *, clock: Clock | None = None, model: str = "riverbend-local-stub") -> None:
        super().__init__(model=model)
        if clock is not None:
            self._clock = clock

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        """Emit deterministic tool calls and grounded responses without network calls."""
        del stream
        user_text = _latest_user_text(llm_request)
        lower = user_text.lower()
        tool_responses = _latest_turn_tool_responses(llm_request)

        if tool_responses:
            last_name, last_resp = tool_responses[-1]
            yield self._render_after_tool(last_name, last_resp, user_text)
            return

        # 1. Clinic info / FAQ
        if any(
            k in lower
            for k in (
                "hour",
                "parking",
                "address",
                "direction",
                "bus",
                "transit",
                "phone",
                "bring",
                "early",
                "policy",
            )
        ):
            topic = ClinicInfoTopic.ALL.value
            if "park" in lower:
                topic = ClinicInfoTopic.PARKING.value
            elif "hour" in lower:
                topic = ClinicInfoTopic.HOURS.value
            elif "address" in lower:
                topic = ClinicInfoTopic.ADDRESS.value
            elif "direction" in lower:
                topic = ClinicInfoTopic.DIRECTIONS.value
            elif "phone" in lower:
                topic = ClinicInfoTopic.PHONE.value
            elif "transit" in lower or "bus" in lower:
                topic = ClinicInfoTopic.TRANSIT.value
            elif "bring" in lower or "early" in lower or "policy" in lower:
                topic = ClinicInfoTopic.FAQ.value
            yield _tool_call_response("get_clinic_info", {"topic": topic}, "stub-clinic-1")
            return

        # 2. Insurance check
        if any(
            k in lower
            for k in (
                "insurance",
                "aetna",
                "cigna",
                "humana",
                "medicare",
                "medicaid",
                "bcbs",
                "blue cross",
                "anthem",
                "kaiser",
                "united",
                "uhc",
            )
        ):
            plan = user_text
            for candidate in (
                "Anthem Blue Cross Blue Shield",
                "Anthem",
                "Colorado Medicaid",
                "Health First Colorado",
                "UnitedHealthcare",
                "Medicare Advantage",
                "Medicare",
                "Medicaid",
                "Blue Cross",
                "BCBS",
                "Aetna",
                "Cigna",
                "Humana",
                "Kaiser",
                "Tricare",
            ):
                if candidate.lower() in lower:
                    plan = candidate
                    break
            yield _tool_call_response("check_insurance", {"plan_name": plan}, "stub-ins-1")
            return

        # 3. Verify patient by confirmation code
        code_match = _CODE_RE.search(user_text)
        if code_match and any(
            k in lower for k in ("verify", "code", "cancel", "reschedule", "confirm", "lookup")
        ):
            yield _tool_call_response(
                "verify_patient",
                {"confirmation_code": code_match.group(1).upper()},
                "stub-verify-1",
            )
            return

        # 4. Handoff / human / staff
        if any(k in lower for k in ("staff", "human", "representative", "handoff")):
            yield _tool_call_response(
                "request_staff_handoff",
                {"reason": "Patient requested to speak with scheduling staff."},
                "stub-handoff-1",
            )
            return

        # 5. Propose booking directly if a slot_id was selected from slot card
        slot_id_match = re.search(r"(slot:v\d+:[A-Za-z0-9_.\-+/=]+)", user_text)
        if slot_id_match:
            dob_match = _DATE_RE.search(user_text)
            name_match = _NAME_RE.search(user_text)
            if dob_match and name_match:
                yield _tool_call_response(
                    "propose_booking",
                    {
                        "slot_id": slot_id_match.group(1),
                        "patient_name": name_match.group(1),
                        "patient_dob": dob_match.group(1),
                    },
                    "stub-propose-book-1",
                )
                return

        # 6. Availability search
        if any(
            k in lower
            for k in (
                "available",
                "availability",
                "slot",
                "book",
                "schedule",
                "appointment",
                "follow-up",
                "physical",
                "lab",
                "new patient",
            )
        ):
            today = self._clock.now().date()
            yield _tool_call_response(
                "find_available_slots",
                {
                    "type_id": _detect_type_id(user_text),
                    "date_from": today.isoformat(),
                    "date_to": (today + timedelta(days=7)).isoformat(),
                },
                "stub-avail-1",
            )
            return

        yield _text_response(
            "Hello! I am the Riverbend General Hospital scheduling assistant. "
            "I can help you book, reschedule, cancel, or confirm an appointment, "
            "check accepted insurance plans, or answer clinic questions."
        )

    def _render_after_tool(
        self,
        tool_name: str,
        resp: dict[str, Any],
        _user_text: str,
    ) -> LlmResponse:
        if resp.get("status") == "error":
            return _text_response(str(resp.get("message", "I could not complete that request.")))

        if tool_name == "find_available_slots":
            slots = resp.get("slots") or []
            if not slots:
                return _text_response("No open slots were found in that date range.")
            labels = ", ".join(str(s.get("display_label", "")) for s in slots[:4])
            return _text_response(
                f"Here are upcoming available times in America/Denver: {labels}. "
                "Select a slot card or let me know your preferred time, full name, and DOB."
            )

        if tool_name == "propose_booking":
            readback = str(resp.get("readback", "Please confirm your booking."))
            patient_rb = resp.get("patient_readback")
            if patient_rb:
                return _text_response(
                    f"Please confirm: {readback} Patient: {patient_rb}. "
                    "Click Confirm or reply yes to book."
                )
            return _text_response(f"Please confirm: {readback}")

        if tool_name == "check_insurance":
            ins_status = resp.get("insurance_status") or resp.get("status")
            if ins_status == "accepted":
                return _text_response(
                    f"Yes, Riverbend General Hospital accepts {resp.get('matched_plan')}."
                )
            if ins_status == "ambiguous":
                cands = ", ".join(str(c) for c in (resp.get("candidates") or []))
                return _text_response(f"Could you clarify your exact plan? We accept: {cands}.")
            return _text_response(
                "That plan is not on our accepted insurance list. "
                "Please contact our scheduling desk if you would like to speak with billing staff."
            )

        if tool_name == "get_clinic_info":
            return _text_response(
                f"Riverbend General Hospital Outpatient Scheduling: phone "
                f"{resp.get('phone', '(303) 555-0142')}. "
                f"{resp.get('parking', '')} {resp.get('office_hours_summary', '')}".strip()
            )

        if tool_name == "request_staff_handoff":
            return _text_response(
                f"I have recorded a staff handoff request. Please call "
                f"{resp.get('clinic_phone', '(303) 555-0142')} during office hours "
                f"({resp.get('office_hours_summary', '')})."
            )

        if tool_name == "verify_patient":
            appts = resp.get("appointments") or []
            if not appts:
                return _text_response("I could not find a matching appointment.")
            first = appts[0]
            return _text_response(
                f"Verified your {first.get('type_name')} on {first.get('display_time')} "
                f"(status: {first.get('status')}). How would you like to proceed?"
            )

        return _text_response(str(resp.get("message", "Done.")))
