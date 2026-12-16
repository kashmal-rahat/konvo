"""Deterministic offline StubChatLlm for explicit local mode (APP_ENV=local, LLM_MODE=stub).

NEVER enabled automatically or outside local; calls real riverbend_agent tools against
scheduling-api so developers and Playwright E2E tests exercise the complete stack offline.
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
_SLOT_ID_RE = re.compile(r"(slot:v\d+:[A-Za-z0-9_.\-+/=]+)")
_NAME_PREFIX_RE = re.compile(
    r"\b(?:for|name is|i am|i'm|patient(?: is|:)?)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b"
)
_BARE_NAME_RE = re.compile(r"^\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b")


def _latest_user_text(llm_request: LlmRequest) -> str:
    for content in reversed(llm_request.contents):
        if content.role == "user" and content.parts:
            texts = [p.text for p in content.parts if p.text]
            if texts:
                return " ".join(texts).strip()
    return ""


def _recent_user_texts(llm_request: LlmRequest) -> list[str]:
    """Return user text messages across the session in reverse chronological order."""
    out: list[str] = []
    for content in reversed(llm_request.contents):
        if content.role == "user" and content.parts:
            texts = [p.text for p in content.parts if p.text]
            if texts:
                out.append(" ".join(texts).strip())
    return out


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


def _latest_offered_slots_context(
    llm_request: LlmRequest,
) -> tuple[list[dict[str, Any]], str | None]:
    """Return the most recent offered slots list and optional for_appointment_id."""
    call_for_appt: dict[str, str | None] = {}
    latest_slots: list[dict[str, Any]] = []
    latest_for_appt: str | None = None

    for content in llm_request.contents:
        if not content.parts:
            continue
        for part in content.parts:
            if part.function_call is not None and part.function_call.name == "find_available_slots":
                args = dict(part.function_call.args or {})
                call_id = part.function_call.id or ""
                raw_for = args.get("for_appointment_id")
                call_for_appt[call_id] = str(raw_for) if raw_for else None
            elif (
                part.function_response is not None
                and part.function_response.name == "find_available_slots"
            ):
                resp = part.function_response.response
                if isinstance(resp, dict) and resp.get("status") == "ok":
                    slots = resp.get("slots")
                    if isinstance(slots, list):
                        latest_slots = [s for s in slots if isinstance(s, dict)]
                        call_id = part.function_response.id or ""
                        latest_for_appt = call_for_appt.get(call_id)
    return latest_slots, latest_for_appt


def _latest_availability_page(llm_request: LlmRequest) -> dict[str, Any] | None:
    """Return the args of the last successful find_available_slots call plus its next_cursor.

    The cursor is signed over the query fields, so paging must repeat the same arguments.
    Returns None when there is no earlier search or it had no further page.
    """
    call_args: dict[str, dict[str, Any]] = {}
    latest: dict[str, Any] | None = None
    for content in llm_request.contents:
        for part in content.parts or []:
            if part.function_call is not None and part.function_call.name == "find_available_slots":
                call_args[part.function_call.id or ""] = dict(part.function_call.args or {})
            elif (
                part.function_response is not None
                and part.function_response.name == "find_available_slots"
            ):
                resp = part.function_response.response
                if isinstance(resp, dict) and resp.get("status") == "ok":
                    args = call_args.get(part.function_response.id or "")
                    cursor = resp.get("next_cursor")
                    latest = (
                        {**args, "cursor": cursor}
                        if args is not None and isinstance(cursor, str) and cursor
                        else None
                    )
    return latest


def _latest_verified_appointment(llm_request: LlmRequest) -> dict[str, Any] | None:
    """Return the most recent non-cancelled appointment returned by verify_patient."""
    latest: dict[str, Any] | None = None
    for content in llm_request.contents:
        if not content.parts:
            continue
        for part in content.parts:
            if (
                part.function_response is not None
                and part.function_response.name == "verify_patient"
            ):
                resp = part.function_response.response
                if isinstance(resp, dict) and resp.get("status") == "ok":
                    appts = resp.get("appointments")
                    if isinstance(appts, list) and appts:
                        first = appts[0]
                        if isinstance(first, dict) and (
                            first.get("appointment_id") or first.get("id")
                        ):
                            latest = first
    return latest


def _latest_pending_action_id(llm_request: LlmRequest) -> str | None:
    """Return the active pending_action_id from the most recent propose_* tool response."""
    active_id: str | None = None
    for content in llm_request.contents:
        if not content.parts:
            continue
        for part in content.parts:
            if part.function_response is None:
                continue
            fname = part.function_response.name or ""
            resp = part.function_response.response
            if not isinstance(resp, dict):
                continue
            if fname.startswith("propose_") and resp.get("status") == "pending_confirmation":
                raw_id = resp.get("pending_action_id")
                active_id = str(raw_id) if raw_id else None
            elif fname == "commit_pending_action" and resp.get("status") in ("ok", "blocked"):
                active_id = None
        if content.role == "user" and content.parts:
            user_txt = " ".join(p.text for p in content.parts if p.text).strip()
            if user_txt in ("[pressed Confirm]", "[pressed Change]"):
                active_id = None
    return active_id


_AFFIRM_PREFIX_RE = re.compile(
    r"^\s*(?:yes|yeah|yep|sure|ok|okay|confirm|go ahead|"
    r"book it|cancel it|reschedule it|replace it)\b",
    re.IGNORECASE,
)


def _match_offered_slot(
    text: str,
    offered_slots: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Match an explicit slot_id/slot_ref or a human-readable display_label from offered slots."""
    slot_id_match = _SLOT_ID_RE.search(text)
    if slot_id_match:
        target_id = slot_id_match.group(1)
        for slot in offered_slots:
            if slot.get("slot_id") == target_id or slot.get("slot_ref") == target_id:
                return slot
        return None

    lower = text.lower()
    for slot in offered_slots:
        label = str(slot.get("display_label", "")).strip()
        if label and label.lower() in lower:
            return slot
    if offered_slots and "the first one" in lower:
        return offered_slots[0]
    return None


def _extract_name_and_dob(text: str) -> tuple[str | None, str | None]:
    dob_match = _DATE_RE.search(text)
    if not dob_match:
        return None, None
    dob = dob_match.group(1)
    name_match = _NAME_PREFIX_RE.search(text) or _BARE_NAME_RE.search(text)
    if not name_match:
        return None, dob
    return name_match.group(1).strip(), dob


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


def _split_streaming_chunks(text: str) -> list[str]:
    """Split text into realistic partial chunks with spaces and newlines at chunk edges."""
    parts = re.findall(r"\S+\s*|\s+", text) or [text]
    chunks: list[str] = []
    idx = 0
    while idx < len(parts):
        # Group 2-3 segments so boundaries land on spaces and newlines like live Gemini SSE
        step = 2 if idx % 3 == 0 else 3
        chunks.append("".join(parts[idx : idx + step]))
        idx += step
    return chunks


def _stream_text_responses(
    text: str,
    *,
    stream_chunks: bool,
    explicit_chunks: list[str] | None = None,
) -> list[LlmResponse]:
    """Build partial=True chunk responses followed by final partial=False when streaming."""
    if explicit_chunks is not None:
        chunks = explicit_chunks
        full_text = "".join(explicit_chunks)
    elif stream_chunks:
        chunks = _split_streaming_chunks(text)
        full_text = text
    else:
        return [_text_response(text)]
    responses = [
        LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text=chunk)]),
            partial=True,
            turn_complete=False,
        )
        for chunk in chunks
    ]
    responses.append(_text_response(full_text))
    return responses


class StubChatLlm(BaseLlm):
    """Deterministic local-only LLM driving real scheduling tools for offline E2E & smoke runs."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    model: str = "riverbend-local-stub"
    _clock: Clock = PrivateAttr(default_factory=SystemClock)
    _stream_chunks: bool = PrivateAttr(default=False)
    _scripted_chunk_replies: dict[str, list[str]] = PrivateAttr(default_factory=dict)

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        model: str = "riverbend-local-stub",
        stream_chunks: bool = False,
        scripted_chunk_replies: dict[str, list[str]] | None = None,
    ) -> None:
        super().__init__(model=model)
        if clock is not None:
            self._clock = clock
        self._stream_chunks = stream_chunks
        if scripted_chunk_replies:
            self._scripted_chunk_replies = {
                k.strip().lower(): list(v) for k, v in scripted_chunk_replies.items()
            }

    def _emit_text(
        self,
        text: str,
        *,
        stream: bool,
        explicit_chunks: list[str] | None = None,
    ) -> list[LlmResponse]:
        return _stream_text_responses(
            text,
            stream_chunks=self._stream_chunks and stream,
            explicit_chunks=explicit_chunks,
        )

    async def generate_content_async(  # noqa: C901, PLR0915
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse]:
        """Emit deterministic tool calls and grounded responses without network calls."""
        user_text = _latest_user_text(llm_request)
        lower = user_text.lower()
        tool_responses = _latest_turn_tool_responses(llm_request)

        if tool_responses:
            last_name, last_resp = tool_responses[-1]
            chained = self._maybe_chain_after_verify(last_name, last_resp, lower)
            if chained is not None:
                yield chained
                return
            reply = self._render_after_tool(last_name, last_resp, user_text)
            reply_text = (
                reply.content.parts[0].text
                if reply.content and reply.content.parts and reply.content.parts[0].text
                else ""
            )
            for item in self._emit_text(reply_text, stream=stream):
                yield item
            return

        if lower in self._scripted_chunk_replies:
            for item in self._emit_text(
                "",
                stream=stream,
                explicit_chunks=self._scripted_chunk_replies[lower],
            ):
                yield item
            return

        # 0. Typed affirmation when a pending proposal exists -> route through real commit guard
        pending_id = _latest_pending_action_id(llm_request)
        if pending_id is not None and _AFFIRM_PREFIX_RE.search(user_text):
            yield _tool_call_response(
                "commit_pending_action",
                {"pending_action_id": pending_id},
                "stub-commit-1",
            )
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

        # 5. Slot selection (by explicit slot_id or display_label) or booking details after pick
        offered_slots, slots_for_appt_id = _latest_offered_slots_context(llm_request)
        matched_slot = _match_offered_slot(user_text, offered_slots)
        patient_name, patient_dob = _extract_name_and_dob(user_text)

        if matched_slot is not None:
            slot_ref = str(matched_slot.get("slot_ref") or matched_slot["slot_id"])
            if slots_for_appt_id:
                yield _tool_call_response(
                    "propose_reschedule",
                    {"appointment_id": slots_for_appt_id, "slot_ref": slot_ref},
                    "stub-propose-resched-1",
                )
                return
            if patient_name and patient_dob:
                yield _tool_call_response(
                    "propose_booking",
                    {
                        "slot_ref": slot_ref,
                        "patient_name": patient_name,
                        "patient_dob": patient_dob,
                    },
                    "stub-propose-book-1",
                )
                return
            label = str(matched_slot.get("display_label", "that time"))
            yield _text_response(
                f"Great choice! To prepare your booking for {label}, please share the "
                "patient's full name and date of birth (YYYY-MM-DD)."
            )
            return

        if patient_name and patient_dob and offered_slots and not slots_for_appt_id:
            prior_slot: dict[str, Any] | None = None
            for past_msg in _recent_user_texts(llm_request)[1:4]:
                prior_slot = _match_offered_slot(past_msg, offered_slots)
                if prior_slot is not None:
                    break
            if prior_slot is not None:
                yield _tool_call_response(
                    "propose_booking",
                    {
                        "slot_ref": str(prior_slot.get("slot_ref") or prior_slot["slot_id"]),
                        "patient_name": patient_name,
                        "patient_dob": patient_dob,
                    },
                    "stub-propose-book-2",
                )
                return

        # 6. Cancel / Reschedule / Confirm attendance (requires verified appointment)
        if any(k in lower for k in ("cancel", "reschedule", "confirm")):
            verified = _latest_verified_appointment(llm_request)
            if verified is None:
                yield _text_response(
                    "Before I can look up or change an appointment, please verify with your "
                    "8-character confirmation code (or your full name and date of birth)."
                )
                return
            appt_id = str(verified.get("appointment_id") or verified.get("id") or "")
            if "cancel" in lower:
                yield _tool_call_response(
                    "propose_cancellation",
                    {"appointment_id": appt_id},
                    "stub-propose-cancel-2",
                )
                return
            if "reschedule" in lower:
                today = self._clock.now().date()
                yield _tool_call_response(
                    "find_available_slots",
                    {
                        "type_id": str(verified.get("type_id", AppointmentTypeId.FOLLOW_UP.value)),
                        "date_from": today.isoformat(),
                        "date_to": (today + timedelta(days=7)).isoformat(),
                        "for_appointment_id": appt_id,
                    },
                    "stub-resched-avail-2",
                )
                return
            yield _tool_call_response(
                "propose_confirmation",
                {"appointment_id": appt_id},
                "stub-propose-confirm-2",
            )
            return

        # 6b. "More times" (the widget's pagination button): page the previous search.
        if "more times" in lower:
            page = _latest_availability_page(llm_request)
            if page is not None:
                yield _tool_call_response("find_available_slots", page, "stub-avail-more")
                return

        # 7. Availability search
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

        # Markdown-rich on purpose: lets local UI review exercise bold, lists and paragraphs.
        yield _text_response(
            "Hello! I am the **Riverbend General Hospital** scheduling assistant.\n\n"
            "I can help you with:\n"
            "- **Booking** a new appointment\n"
            "- **Rescheduling**, cancelling, or confirming an existing visit\n"
            "- Checking **accepted insurance** plans\n"
            "- Clinic hours, parking, and directions\n\n"
            "What would you like to do today?"
        )

    def _maybe_chain_after_verify(
        self,
        tool_name: str,
        resp: dict[str, Any],
        lower_user_text: str,
    ) -> LlmResponse | None:
        if tool_name != "verify_patient" or resp.get("status") != "ok":
            return None
        appts = resp.get("appointments") or []
        if not appts or not isinstance(appts[0], dict):
            return None
        first = appts[0]
        appt_id = str(first.get("appointment_id") or first.get("id") or "")
        if not appt_id or first.get("status") == "cancelled" or first.get("is_past"):
            return None
        if "cancel" in lower_user_text:
            return _tool_call_response(
                "propose_cancellation",
                {"appointment_id": appt_id},
                "stub-propose-cancel-1",
            )
        if "reschedule" in lower_user_text:
            today = self._clock.now().date()
            return _tool_call_response(
                "find_available_slots",
                {
                    "type_id": str(first.get("type_id", AppointmentTypeId.FOLLOW_UP.value)),
                    "date_from": today.isoformat(),
                    "date_to": (today + timedelta(days=7)).isoformat(),
                    "for_appointment_id": appt_id,
                },
                "stub-resched-avail-1",
            )
        if "confirm" in lower_user_text and "verify" not in lower_user_text:
            return _tool_call_response(
                "propose_confirmation",
                {"appointment_id": appt_id},
                "stub-propose-confirm-1",
            )
        return None

    def _render_after_tool(  # noqa: C901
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
                "Select a slot card below to continue."
            )

        if tool_name in (
            "propose_booking",
            "propose_reschedule",
            "propose_cancellation",
            "propose_confirmation",
            "propose_replacement",
        ):
            readback = str(resp.get("readback", "Please confirm your appointment change."))
            patient_rb = resp.get("patient_readback")
            advisory = resp.get("advisory_note")
            extra = f" Patient: {patient_rb}." if patient_rb else ""
            adv = f" Note: {advisory}" if advisory else ""
            return _text_response(
                f"Please review and confirm: {readback}{extra}{adv} Select Confirm or Change below."
            )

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

        if tool_name == "commit_pending_action":
            if resp.get("status") == "blocked":
                default_blocked = (
                    "Please confirm explicitly with a plain yes before I complete this change."
                )
                return _text_response(str(resp.get("message", default_blocked)))
            if resp.get("status") == "ok":
                code = resp.get("confirmation_code")
                if code:
                    return _text_response(
                        f"All set! Your confirmation code is {code}. "
                        "Please save or copy it before ending chat."
                    )
                return _text_response("All set! Your appointment change has been completed.")
            return _text_response(str(resp.get("message", "Your request is being verified.")))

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
