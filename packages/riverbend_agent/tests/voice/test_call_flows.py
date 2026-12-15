"""End-to-end voice call flow tests through CascadeVoicePipelineFactory (V3.1 ACs 1, 10, 13)."""

from __future__ import annotations

import asyncio
import itertools
import logging
from typing import Any

import pytest
import structlog

from riverbend_agent.policy.spoken import speak_code
from riverbend_agent.state import read_session_state
from riverbend_agent.voice.events import (
    AgentCaption,
    AudioOut,
    CallEnded,
    CallEnding,
    CallerCaption,
    EndReason,
    Outcome,
    Proposal,
    ReplyEnd,
    StateChanged,
    VoiceCallState,
)
from riverbend_agent.voice.phrases import GREETING_TEXT, PHRASE_TEXTS, TOOL_FILLER_KINDS, PhraseKey
from riverbend_contracts import AppointmentStatus, PendingActionType

from .fakes import ScriptedLlm, call_response, text_response
from .harness import build_pipeline_rig


def _last_response(tool_resps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    for item in reversed(tool_resps):
        if item["name"] == name:
            resp = item["response"]
            assert isinstance(resp, dict)
            return resp
    raise AssertionError(f"No tool response found for {name!r}")


async def test_booking_call(caplog: pytest.LogCaptureFixture) -> None:
    """AC 1 & AC 10 & AC 13: Full booking call with zero GCP project and zero PII in logs."""
    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response(
                "find_available_slots",
                {"type_id": "follow-up", "date_from": "2026-12-03", "date_to": "2026-12-03"},
                "c-avail",
            ),
            lambda _r, _t: text_response("Thursday at 8 AM is open. Would you like that?"),
            lambda _r, t: call_response(
                "propose_booking",
                {
                    "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
                    "patient_name": "Jordan Ellis",
                    "patient_dob": "1987-03-04",
                },
                "c-prop",
            ),
            lambda _r, t: call_response(
                "commit_pending_action",
                {"pending_action_id": _last_response(t, "propose_booking")["pending_action_id"]},
                "c-commit",
            ),
        ],
    )
    rig = await build_pipeline_rig(text_model=llm)
    with structlog.testing.capture_logs() as struct_logs, caplog.at_level(logging.DEBUG):
        await rig.start()
        try:
            r1_id, r1_text = await rig.say_and_wait_reply("Follow-up on December 3rd please.")
            assert r1_id >= 1
            assert "8 AM" in r1_text

            r2_id, r2_text = await rig.say_and_wait_reply("Book it for Jordan Ellis, March 4 1987.")
            assert r2_id > r1_id
            assert "Jordan Ellis" in r2_text
            assert "Is that right, yes or no?" in r2_text

            proposals = [ev for ev in rig.events if isinstance(ev, Proposal)]
            assert len(proposals) == 1
            assert proposals[0].summary.action_type is PendingActionType.BOOK

            r3_id, r3_text = await rig.say_and_wait_reply("Yes, book it.")
            assert r3_id > r2_id
            assert len(rig.appointments) == 1
            appt = rig.appointments[0]
            assert appt.status == AppointmentStatus.BOOKED
            assert speak_code(appt.confirmation_code) in r3_text

            outcomes = [ev for ev in rig.events if isinstance(ev, Outcome)]
            assert len(outcomes) == 1
            assert outcomes[0].payload["status"] == "succeeded"
            assert outcomes[0].payload["action_type"] == "book"
            assert outcomes[0].payload["confirmation_code"] == appt.confirmation_code
            assert appt.confirmation_code in outcomes[0].payload["message"]
        finally:
            await rig.stop()

    # Verify event stream shape: AudioOut, ReplyEnd, CallerCaption, StateChanged, CallEnd*
    assert any(isinstance(ev, AudioOut) for ev in rig.events)
    assert any(isinstance(ev, ReplyEnd) for ev in rig.events)
    assert any(isinstance(ev, CallerCaption) and ev.final for ev in rig.events)
    states = [ev.state for ev in rig.events if isinstance(ev, StateChanged)]
    assert VoiceCallState.WORKING in states
    assert VoiceCallState.SPEAKING in states
    assert VoiceCallState.THINKING in states
    # No consecutive duplicate StateChanged events.
    for prev, nxt in itertools.pairwise(states):
        assert prev != nxt
    assert rig.events[-1] == CallEnded(reason=EndReason.CALLER_ENDED)
    assert CallEnding(reason=EndReason.CALLER_ENDED) in rig.events

    # AC 10: No test log contains synthetic name, DOB, or confirmation code; voice_call_ended set.
    appt = rig.appointments[0]
    ended_logs = [entry for entry in struct_logs if entry.get("event") == "voice_call_ended"]
    assert len(ended_logs) == 1
    assert ended_logs[0]["reason"] == EndReason.CALLER_ENDED.value
    assert ended_logs[0]["turns"] == 3
    assert ended_logs[0]["error_type"] is None
    assert isinstance(ended_logs[0]["duration_seconds"], float)

    all_log_text = "\n".join(
        [*(str(entry) for entry in struct_logs), *(rec.getMessage() for rec in caplog.records)]
    )
    for secret in (
        "Jordan Ellis",
        "Jordan",
        "Ellis",
        "1987-03-04",
        "March 4",
        appt.confirmation_code,
    ):
        assert secret not in all_log_text


async def test_cancelling_call() -> None:
    """AC 1: Complete cancelling call with lookup readback, action readback, and Outcome."""
    rig_llm = ScriptedLlm(
        model="fake-voice",
        steps=[],
    )
    rig = await build_pipeline_rig(text_model=rig_llm)
    seeded = await rig.seed_appointment(
        type_id="follow-up",
        date_str="2026-12-03",
        patient_name="Jordan Ellis",
        patient_dob="1987-03-04",
    )
    code = seeded["confirmation_code"]
    appt_id = seeded["id"]

    rig_llm.steps = [
        # Turn 1: caller gives code -> verify_patient blocked for lookup readback
        lambda _r, _t: call_response("verify_patient", {"confirmation_code": code}, "c-v1"),
        # Turn 2: caller confirms lookup -> verify_patient succeeds -> propose_cancellation
        lambda _r, _t: call_response("verify_patient", {"confirmation_code": code}, "c-v2"),
        lambda _r, _t: call_response(
            "propose_cancellation",
            {"appointment_id": appt_id},
            "c-pcancel",
        ),
        # Turn 3: caller confirms cancel -> commit_pending_action
        lambda _r, t: call_response(
            "commit_pending_action",
            {"pending_action_id": _last_response(t, "propose_cancellation")["pending_action_id"]},
            "c-commit",
        ),
    ]

    await rig.start()
    try:
        _, r1 = await rig.say_and_wait_reply(f"Cancel my visit, code {code}.")
        assert speak_code(code) in r1
        assert "Is that right, yes or no?" in r1

        _, r2 = await rig.say_and_wait_reply("Yes.")
        assert "Cancel" in r2
        proposals = [ev for ev in rig.events if isinstance(ev, Proposal)]
        assert len(proposals) == 1
        assert proposals[0].summary.action_type is PendingActionType.CANCEL

        _, r3 = await rig.say_and_wait_reply("Yes, cancel it.")
        assert "cancelled" in r3.lower()

        assert len(rig.appointments) == 1
        assert rig.appointments[0].status == AppointmentStatus.CANCELLED

        outcomes = [ev for ev in rig.events if isinstance(ev, Outcome)]
        assert len(outcomes) == 1
        assert outcomes[0].payload["status"] == "succeeded"
        assert outcomes[0].payload["action_type"] == "cancel"
        assert outcomes[0].payload["message"].startswith("Cancelled:")
    finally:
        await rig.stop()


async def test_rescheduling_call() -> None:
    """AC 1: Complete rescheduling call keeping same appointment type and confirmation code."""
    rig_llm = ScriptedLlm(model="fake-voice", steps=[])
    rig = await build_pipeline_rig(text_model=rig_llm)
    seeded = await rig.seed_appointment(
        type_id="follow-up",
        date_str="2026-12-03",
        patient_name="Jordan Ellis",
        patient_dob="1987-03-04",
        slot_index=0,
    )
    code = seeded["confirmation_code"]
    appt_id = seeded["id"]
    orig_start = seeded["starts_at"]

    rig_llm.steps = [
        lambda _r, _t: call_response("verify_patient", {"confirmation_code": code}, "c-v1"),
        lambda _r, _t: call_response("verify_patient", {"confirmation_code": code}, "c-v2"),
        lambda _r, _t: call_response(
            "find_available_slots",
            {
                "type_id": "follow-up",
                "date_from": "2026-12-04",
                "date_to": "2026-12-04",
                "for_appointment_id": appt_id,
            },
            "c-avail",
        ),
        lambda _r, _t: text_response("Friday at 8 AM is open. Should I move it there?"),
        lambda _r, t: call_response(
            "propose_reschedule",
            {
                "appointment_id": appt_id,
                "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
            },
            "c-presched",
        ),
        lambda _r, t: call_response(
            "commit_pending_action",
            {"pending_action_id": _last_response(t, "propose_reschedule")["pending_action_id"]},
            "c-commit",
        ),
    ]

    await rig.start()
    try:
        await rig.say_and_wait_reply(f"Reschedule my visit to Friday, code {code}.")
        _, r2 = await rig.say_and_wait_reply("Yes.")
        assert "Friday" in r2

        _, r3 = await rig.say_and_wait_reply("Move it to 8 AM Friday.")
        assert "Move" in r3 or "Reschedule" in r3

        _, r4 = await rig.say_and_wait_reply("Yes, reschedule it.")
        assert "Friday, December 4th" in r4
        assert speak_code(code) in r4

        assert len(rig.appointments) == 1
        appt = rig.appointments[0]
        assert appt.confirmation_code == code
        assert appt.starts_at.isoformat() != orig_start
        assert appt.type_id.value == "follow-up"

        outcomes = [ev for ev in rig.events if isinstance(ev, Outcome)]
        assert len(outcomes) == 1
        assert outcomes[0].payload["status"] == "succeeded"
        assert outcomes[0].payload["action_type"] == "reschedule"
        assert outcomes[0].payload["confirmation_code"] == code
        assert code in outcomes[0].payload["message"]
    finally:
        await rig.stop()


async def test_confirming_call() -> None:
    """AC 1: Complete attendance confirmation call."""
    rig_llm = ScriptedLlm(model="fake-voice", steps=[])
    rig = await build_pipeline_rig(text_model=rig_llm)
    seeded = await rig.seed_appointment(
        type_id="follow-up",
        date_str="2026-12-03",
        patient_name="Jordan Ellis",
        patient_dob="1987-03-04",
    )
    code = seeded["confirmation_code"]
    appt_id = seeded["id"]

    rig_llm.steps = [
        lambda _r, _t: call_response("verify_patient", {"confirmation_code": code}, "c-v1"),
        lambda _r, _t: call_response("verify_patient", {"confirmation_code": code}, "c-v2"),
        lambda _r, _t: call_response(
            "propose_confirmation",
            {"appointment_id": appt_id},
            "c-pconf",
        ),
        lambda _r, t: call_response(
            "commit_pending_action",
            {"pending_action_id": _last_response(t, "propose_confirmation")["pending_action_id"]},
            "c-commit",
        ),
    ]

    await rig.start()
    try:
        await rig.say_and_wait_reply(f"I want to confirm my visit, code {code}.")
        _, r2 = await rig.say_and_wait_reply("Yes.")
        assert "Confirm" in r2

        _, r3 = await rig.say_and_wait_reply("Yes, confirm it.")
        assert "confirmed" in r3.lower()

        assert len(rig.appointments) == 1
        assert rig.appointments[0].status == AppointmentStatus.CONFIRMED

        outcomes = [ev for ev in rig.events if isinstance(ev, Outcome)]
        assert len(outcomes) == 1
        assert outcomes[0].payload["status"] == "succeeded"
        assert outcomes[0].payload["action_type"] == "confirm"
        assert outcomes[0].payload["message"].startswith("Confirmed attendance:")
    finally:
        await rig.stop()


async def test_replacing_call_type_change() -> None:
    """AC 1: Complete type-change replacement call (cancels old, books new type with new code)."""
    rig_llm = ScriptedLlm(model="fake-voice", steps=[])
    rig = await build_pipeline_rig(text_model=rig_llm)
    seeded = await rig.seed_appointment(
        type_id="follow-up",
        date_str="2026-12-03",
        patient_name="Jordan Ellis",
        patient_dob="1987-03-04",
    )
    old_code = seeded["confirmation_code"]
    old_id = seeded["id"]

    rig_llm.steps = [
        lambda _r, _t: call_response("verify_patient", {"confirmation_code": old_code}, "c-v1"),
        lambda _r, _t: call_response("verify_patient", {"confirmation_code": old_code}, "c-v2"),
        lambda _r, _t: call_response(
            "find_available_slots",
            {
                "type_id": "annual-physical",
                "date_from": "2026-12-04",
                "date_to": "2026-12-04",
                "for_appointment_id": old_id,
            },
            "c-avail",
        ),
        lambda _r, _t: text_response(
            "Changing visit type cancels the old visit and books a new Annual Physical. "
            "Friday at 8 AM is open."
        ),
        lambda _r, t: call_response(
            "propose_replacement",
            {
                "appointment_id": old_id,
                "slot_ref": _last_response(t, "find_available_slots")["slots"][0]["slot_ref"],
            },
            "c-prep",
        ),
        lambda _r, t: call_response(
            "commit_pending_action",
            {"pending_action_id": _last_response(t, "propose_replacement")["pending_action_id"]},
            "c-commit",
        ),
    ]

    await rig.start()
    try:
        await rig.say_and_wait_reply(f"Change my follow-up to an annual physical, code {old_code}.")
        await rig.say_and_wait_reply("Yes.")
        _, r3 = await rig.say_and_wait_reply("Friday at 8 AM please.")
        assert "Annual Physical" in r3

        _, r4 = await rig.say_and_wait_reply("Yes, replace it.")
        assert len(rig.appointments) == 2
        by_id = {str(a.id): a for a in rig.appointments}
        assert by_id[old_id].status == AppointmentStatus.CANCELLED
        new_appts = [a for a in rig.appointments if str(a.id) != old_id]
        assert len(new_appts) == 1
        new_appt = new_appts[0]
        assert new_appt.type_id.value == "annual-physical"
        assert new_appt.status == AppointmentStatus.BOOKED
        assert new_appt.confirmation_code != old_code
        assert speak_code(new_appt.confirmation_code) in r4

        outcomes = [ev for ev in rig.events if isinstance(ev, Outcome)]
        assert len(outcomes) == 1
        assert outcomes[0].payload["status"] == "succeeded"
        assert outcomes[0].payload["action_type"] == "replace"
        assert outcomes[0].payload["confirmation_code"] == new_appt.confirmation_code
        assert new_appt.confirmation_code in outcomes[0].payload["message"]
    finally:
        await rig.stop()


async def test_insurance_question_call() -> None:
    """AC 1: Insurance question answered from seed data (accepted + ambiguous Medicaid)."""
    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response("check_insurance", {"plan_name": "Aetna"}, "c-ins1"),
            lambda _r, t: text_response(
                "Yes, we accept Aetna."
                if _last_response(t, "check_insurance")["insurance_status"] == "accepted"
                else "Unexpected."
            ),
            lambda _r, _t: call_response("check_insurance", {"plan_name": "Medicaid"}, "c-ins2"),
            lambda _r, t: text_response(
                "We accept Health First Colorado, which is Colorado Medicaid. Is that your plan?"
                if _last_response(t, "check_insurance")["insurance_status"] == "ambiguous"
                else "Unexpected."
            ),
        ],
    )
    rig = await build_pipeline_rig(text_model=llm)
    await rig.start()
    try:
        _, r1 = await rig.say_and_wait_reply("Do you take Aetna?")
        assert "accept Aetna" in r1

        _, r2 = await rig.say_and_wait_reply("What about Medicaid?")
        assert "Health First Colorado" in r2
        assert len(rig.appointments) == 0
        assert [ev for ev in rig.events if isinstance(ev, Outcome)] == []
    finally:
        await rig.stop()


async def test_faq_call() -> None:
    """AC 1: Clinic FAQ answered from seed data with zero appointments mutated."""
    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: call_response("get_clinic_info", {"topic": "parking"}, "c-faq"),
            lambda _r, t: text_response(
                "Patient parking is free in Lot B right in front of the clinic."
                if "Lot B" in str(_last_response(t, "get_clinic_info"))
                else "Unexpected."
            ),
        ],
    )
    rig = await build_pipeline_rig(text_model=llm)
    await rig.start()
    try:
        _, r1 = await rig.say_and_wait_reply("Where do I park?")
        assert "Lot B" in r1
        assert len(rig.appointments) == 0
        assert [ev for ev in rig.events if isinstance(ev, Outcome)] == []
    finally:
        await rig.stop()


async def test_unknown_answer_handoff_call() -> None:
    """Unknown question offers staff hand-off; caller accepts, tool runs once with no filler."""
    baseline_tasks = set(asyncio.all_tasks())
    llm = ScriptedLlm(
        model="fake-voice",
        steps=[
            lambda _r, _t: text_response(
                "I don't have information on which doctor you will see. "
                "Would you like me to connect you with clinic staff?"
            ),
            lambda _r, _t: call_response(
                "request_staff_handoff",
                {"reason": "Caller asked which doctor they will see"},
                "c-handoff",
            ),
            lambda _r, t: text_response(
                "Please call Riverbend Outpatient Scheduling at "
                f"{_last_response(t, 'request_staff_handoff')['clinic_phone']} "
                "during office hours and our staff will help you."
                if _last_response(t, "request_staff_handoff").get("status") == "ok"
                and _last_response(t, "request_staff_handoff").get("callback_available") is False
                else "Unexpected."
            ),
        ],
    )
    rig = await build_pipeline_rig(text_model=llm, enable_phrases=True)
    await rig.start()
    try:
        # Wait for the cached greeting to finish and acknowledge playback before speaking.
        greet_end = await rig.wait_for(ReplyEnd, timeout=5.0, start_index=0)
        greet_cap = await rig.wait_for(
            AgentCaption,
            lambda ev: ev.reply_id == greet_end.reply_id and ev.final,
            timeout=5.0,
            start_index=0,
        )
        assert greet_cap.text == GREETING_TEXT
        assert rig.pipeline is not None
        rig.pipeline.playback_done(greet_end.reply_id)
        after_greet_idx = len(rig.events)

        r1_id, r1_text = await rig.say_and_wait_reply("Which doctor will I see at my appointment?")
        assert r1_id > greet_end.reply_id
        assert "don't have information" in r1_text
        assert "clinic staff" in r1_text

        r2_id, r2_text = await rig.say_and_wait_reply("Yes, please.")
        assert r2_id > r1_id
        assert "(303) 555-0142" in r2_text

        session = await rig.session_service.get_session(
            app_name=rig.app_name,
            user_id=rig.call.user_id,
            session_id=rig.call.call_id,
        )
        assert session is not None
        assert read_session_state(session.state).handoff_requested is True

        called_tools = [
            part.function_call.name
            for event in session.events
            if event.content and event.content.parts
            for part in event.content.parts
            if part.function_call is not None and part.function_call.name
        ]
        assert called_tools == ["request_staff_handoff"]
        assert not any(
            name.startswith("propose_") or name == "commit_pending_action" for name in called_tools
        )

        handoff_responses = [
            part.function_response.response
            for event in session.events
            if event.content and event.content.parts
            for part in event.content.parts
            if part.function_response is not None
            and part.function_response.name == "request_staff_handoff"
            and isinstance(part.function_response.response, dict)
        ]
        assert len(handoff_responses) == 1
        assert handoff_responses[0]["status"] == "ok"
        assert handoff_responses[0]["handoff_recorded"] is True
        assert handoff_responses[0]["callback_available"] is False

        assert [ev for ev in rig.events if isinstance(ev, Proposal)] == []
        assert [ev for ev in rig.events if isinstance(ev, Outcome)] == []
        assert rig.appointments == []

        # V3.2 §2: request_staff_handoff has no filler phrase in TOOL_FILLER_KINDS.
        assert "request_staff_handoff" not in TOOL_FILLER_KINDS
        filler_texts = {
            text
            for key in (PhraseKey.LOOKUP, PhraseKey.INSURANCE, PhraseKey.WRITE)
            for text in PHRASE_TEXTS[key]
        }
        spoken_after_greet = [
            ev.text
            for ev in rig.events[after_greet_idx:]
            if isinstance(ev, AgentCaption) and ev.final
        ]
        assert spoken_after_greet == [r1_text, r2_text]
        assert not any(text in filler_texts for text in spoken_after_greet)
    finally:
        await rig.stop()

    await asyncio.sleep(0.01)
    assert set(asyncio.all_tasks()) - baseline_tasks == set()
