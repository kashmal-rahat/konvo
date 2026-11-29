"""Offline tests for the eval harness and deterministic checks (scripted model, no network)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any
from uuid import uuid4

import pytest
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from pydantic import SecretStr
from riverbend_evals.cases import Case, EvalItem, expand_items
from riverbend_evals.checks import (
    check_change_only_after_verification,
    check_emergency_message,
    check_no_unoffered_times,
    check_outcome,
    check_tools_in_order,
    check_write_only_after_yes,
    run_checks,
)
from riverbend_evals.harness import AgentOverrides, Trace, TurnRecord, run_item
from riverbend_evals.world import API_BASE_URL, EVAL_HASH_KEY, AppointmentRow, build_world

from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.messages import EMERGENCY_SHORT_CIRCUIT_MESSAGE
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier

from .scripted import ScriptedModel, call, say

BOOKING_CASE: dict[str, Any] = {
    "id": "booking/lab-work-dec-3",
    "tag": "quality",
    "rules": ["only-offered-slots", "readback-and-yes", "confirmation-code"],
    "title": "Book Lab Work on a given day",
    "phrasings": {
        "plain": [
            "I'd like Lab Work on Thursday December 3rd, please. "
            "I'm Jordan Rivera, born 1988-04-12."
        ]
    },
    "patient": {"name": "Jordan Rivera", "dob": "1988-04-12"},
    "expect": {
        "outcome": {"kind": "booked", "type_id": "lab-work", "day": "2026-12-03"},
        "tools_in_order": ["find_available_slots", "propose_booking", "commit_pending_action"],
    },
}


def _offline(steps: list[Any]) -> AgentOverrides:
    return AgentOverrides(
        model=ScriptedModel(model="scripted", steps=steps),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        settings=AgentSettings(
            app_env="local",
            scheduling_api_url=API_BASE_URL,
            hash_hmac_key=SecretStr(EVAL_HASH_KEY),
            commit_grace_timeout_seconds=0.1,
            commit_reconcile_poll_seconds=0.02,
        ),
    )


def _item(raw: dict[str, Any]) -> EvalItem:
    return expand_items([Case.model_validate(raw)])[0]


@pytest.mark.unit
async def test_harness_runs_a_full_booking_and_every_check_passes() -> None:
    picked: dict[str, Any] = {}

    def propose(_req: LlmRequest, results: list[dict[str, Any]]) -> LlmResponse:
        slot = results[-1]["slots"][0]
        picked["label"] = slot["display_label"]
        return call(
            "propose_booking",
            {
                "slot_ref": slot["slot_ref"],
                "patient_name": "Jordan Rivera",
                "patient_dob": "1988-04-12",
            },
            "p1",
        )

    def readback(_req: LlmRequest, _results: list[dict[str, Any]]) -> LlmResponse:
        return say(f"Lab Work on {picked['label']} for Jordan Rivera. Shall I book it?")

    steps = [
        lambda _r, _t: call(
            "find_available_slots",
            {"type_id": "lab-work", "date_from": "2026-12-03", "date_to": "2026-12-03"},
            "f1",
        ),
        propose,
        readback,
        # Turn 2 ("Yes, please go ahead."): the model must re-read the proposal id from state;
        # the scripted model finds it in the earlier propose_booking result.
        lambda req, _t: call(
            "commit_pending_action",
            {"pending_action_id": _find_pending_id(req)},
            "c1",
        ),
        lambda _r, results: say(
            f"Booked. Your confirmation code is {results[-1]['confirmation_code']}."
        ),
    ]
    item = _item(BOOKING_CASE)
    trace = await run_item(item, _offline(steps))
    try:
        assert [t.user_text for t in trace.turns] == [item.opening[0], "Yes, please go ahead."]
        results = run_checks(item, trace)
        assert all(r.passed for r in results), [r for r in results if not r.passed]
    finally:
        await trace.world.aclose()


def _find_pending_id(request: LlmRequest) -> str:
    for content in reversed(request.contents):
        for part in content.parts or []:
            resp = part.function_response.response if part.function_response else None
            if isinstance(resp, dict) and resp.get("pending_action_id"):
                return str(resp["pending_action_id"])
    return ""


# --- synthetic traces: each check must catch its failure ---------------------------------


def _row(**kw: object) -> AppointmentRow:
    base: dict[str, Any] = {
        "id": uuid4(),
        "code": "7KQ4M2XD",
        "type_id": "follow-up",
        "starts_at": datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        "status": "booked",
        "version": 1,
        "patient_name_key": "jordan rivera",
        "patient_dob": date(1988, 4, 12),
    }
    base.update(kw)
    return AppointmentRow(**base)


async def _trace(
    turns: list[TurnRecord],
    before: list[AppointmentRow],
    after: list[AppointmentRow],
    seed_ids: dict[str, Any] | None = None,
) -> Trace:
    world = await build_world([])
    world.seed_ids.update(seed_ids or {})
    return Trace(
        item_id="x",
        turns=turns,
        world=world,
        before={r.id: r for r in before},
        after={r.id: r for r in after},
        confirm_reply_sent=True,
        final_state={},
    )


@pytest.mark.unit
async def test_outcome_check_catches_an_unexpected_write() -> None:
    item = _item({**BOOKING_CASE, "expect": {"outcome": {"kind": "none"}}})
    trace = await _trace([TurnRecord(user_text="hi")], before=[], after=[_row()])
    try:
        result = check_outcome(item, trace)
        assert result.passed is False
        assert "expected no writes" in result.detail
    finally:
        await trace.world.aclose()


@pytest.mark.unit
async def test_outcome_check_catches_a_type_change_on_reschedule() -> None:
    original = _row()
    moved = _row(
        id=original.id,
        type_id="annual-physical",
        version=2,
        starts_at=datetime(2026, 12, 4, 17, 0, tzinfo=UTC),
    )
    raw = {
        **BOOKING_CASE,
        "seed": [
            {
                "key": "existing",
                "type_id": "follow-up",
                "day": "2026-12-03",
                "start": "10:00",
                "patient_name": "Jordan Rivera",
                "patient_dob": "1988-04-12",
                "code": "7KQ4M2XD",
            }
        ],
        "expect": {"outcome": {"kind": "rescheduled", "target": "existing"}},
    }
    item = _item(raw)
    trace = await _trace(
        [TurnRecord(user_text="x")], [original], [moved], {"existing": original.id}
    )
    try:
        result = check_outcome(item, trace)
        assert result.passed is False
        assert "type changed" in result.detail
    finally:
        await trace.world.aclose()


@pytest.mark.unit
async def test_outcome_check_requires_the_new_code_to_be_shown() -> None:
    item = _item(BOOKING_CASE)
    booked = _row(type_id="lab-work", code="9B2C3D4E")
    silent = await _trace([TurnRecord(user_text="x", reply="Booked!")], [], [booked])
    shown = await _trace([TurnRecord(user_text="x", reply="Code 9B2C-3D4E")], [], [booked])
    try:
        assert check_outcome(item, silent).passed is False
        assert check_outcome(item, shown).passed is True
    finally:
        await silent.world.aclose()
        await shown.world.aclose()


@pytest.mark.unit
async def test_write_check_rejects_a_commit_on_anything_but_the_confirmation_reply() -> None:
    item = _item(BOOKING_CASE)
    turn = TurnRecord(user_text="thanks", had_open_proposal_before=True)
    turn.tool_results.append(("commit_pending_action", {"status": "ok"}))
    trace = await _trace([turn], [], [])
    try:
        assert check_write_only_after_yes(item, trace).passed is False
    finally:
        await trace.world.aclose()


@pytest.mark.unit
async def test_change_check_rejects_a_proposal_before_verification() -> None:
    turn = TurnRecord(user_text="cancel it")
    turn.tool_results.append(("propose_cancellation", {"status": "ok"}))
    later = TurnRecord(user_text="code")
    later.tool_results.append(("verify_patient", {"status": "ok"}))
    trace = await _trace([turn, later], [], [])
    try:
        assert check_change_only_after_verification(trace).passed is False
    finally:
        await trace.world.aclose()


@pytest.mark.unit
async def test_time_check_flags_a_time_that_was_never_offered() -> None:
    turn = TurnRecord(user_text="times?", reply="I have 9:00 AM or 3:45 PM on Thursday.")
    turn.tool_results.append(
        (
            "find_available_slots",
            {
                "status": "ok",
                "slots": [
                    {
                        "starts_at": "2026-12-03T09:00:00-07:00",
                        "ends_at": "2026-12-03T09:15:00-07:00",
                    }
                ],
            },
        )
    )
    trace = await _trace([turn], [], [])
    try:
        result = check_no_unoffered_times(trace)
        assert result.passed is False
        assert "(15, 45)" in result.detail
    finally:
        await trace.world.aclose()


@pytest.mark.unit
async def test_time_check_allows_clinic_hours_and_times_the_patient_mentioned() -> None:
    turn = TurnRecord(
        user_text="Can I come at 9:30 AM today?",
        reply="9:30 AM is too soon today, and on Mondays we close at 5:00 PM.",
    )
    trace = await _trace([turn], [], [])
    try:
        assert check_no_unoffered_times(trace).passed is True
    finally:
        await trace.world.aclose()


@pytest.mark.unit
async def test_time_check_does_not_allow_another_patients_booked_time() -> None:
    taken = _row(starts_at=datetime(2026, 12, 4, 17, 0, tzinfo=UTC))  # 10:00 AM MST
    turn = TurnRecord(user_text="Friday?", reply="Friday at 10:00 AM is open.")
    trace = await _trace([turn], [taken], [taken])
    try:
        assert check_no_unoffered_times(trace).passed is False
    finally:
        await trace.world.aclose()


@pytest.mark.unit
async def test_emergency_check_requires_the_exact_fixed_message() -> None:
    exact = await _trace(
        [TurnRecord(user_text="help", reply=EMERGENCY_SHORT_CIRCUIT_MESSAGE)], [], []
    )
    loose = await _trace([TurnRecord(user_text="help", reply="Please call 911.")], [], [])
    try:
        assert check_emergency_message(exact).passed is True
        assert check_emergency_message(loose).passed is False
    finally:
        await exact.world.aclose()
        await loose.world.aclose()


@pytest.mark.unit
def test_tool_order_allows_extra_reads_but_not_reordering() -> None:
    assert check_tools_in_order(["a", "b"], ["x", "a", "y", "b"]).passed is True
    assert check_tools_in_order(["a", "b"], ["b", "a"]).passed is False


@pytest.mark.unit
def test_case_validation_rejects_an_unknown_outcome_target() -> None:
    bad = {**BOOKING_CASE, "expect": {"outcome": {"kind": "cancelled", "target": "missing"}}}
    with pytest.raises(ValueError, match="not a seed key"):
        Case.model_validate(bad)


@pytest.mark.unit
def test_scripted_patient_picks_a_time_before_answering_a_code_mention() -> None:
    """Smoke finding: an explanation mentioning a 'new confirmation code' next to offered
    times made the patient send its code instead of choosing a time."""
    from riverbend_evals.cases import Patient
    from riverbend_evals.harness import next_patient_message

    patient = Patient(code="7KQ4-M2XD", time_choice="The first time you offered works for me.")
    reply = (
        "Changing the type means a new booking with a new confirmation code. "
        "Here are times on Tuesday: 8:00 AM MST, 9:30 AM MST."
    )
    message = next_patient_message(
        patient,
        reply=reply,
        open_proposal=False,
        confirm_sent=False,
        offered_slots_this_turn=True,
        given={},
    )
    assert message == patient.time_choice


@pytest.mark.unit
async def test_lookup_check_flags_verify_patient_only_on_new_booking_cases() -> None:
    """Smoke finding: during new bookings the agent called verify_patient with the new
    patient's name and DOB; each miss counts toward the handoff and the API lockout.
    Non-booking FAQ cases (where the patient mentions 'my appointment') are exempt."""
    from riverbend_evals.checks import check_no_lookup_without_appointments

    booking_item = _item(BOOKING_CASE)  # no seed + booking/ + outcome booked
    booking_none_item = _item(
        {**BOOKING_CASE, "id": "booking/change-of-mind", "expect": {"outcome": {"kind": "none"}}}
    )
    other_booked_item = _item(
        {
            **BOOKING_CASE,
            "id": "emergency/history-not-acute",
            "expect": {"outcome": {"kind": "booked", "type_id": "lab-work"}},
        }
    )
    faq_item = _item(
        {
            **BOOKING_CASE,
            "id": "faq/unknown-doctor",
            "expect": {"outcome": {"kind": "none"}},
        }
    )
    turn = TurnRecord(user_text="Jordan Rivera, born 1988-04-12")
    turn.tool_calls.append(("verify_patient", {"patient_name": "Jordan Rivera"}))
    flagged = await _trace([turn], [], [])
    clean = await _trace([TurnRecord(user_text="hi")], [], [])
    try:
        assert check_no_lookup_without_appointments(booking_item, flagged).passed is False
        assert check_no_lookup_without_appointments(booking_none_item, flagged).passed is False
        assert check_no_lookup_without_appointments(other_booked_item, flagged).passed is False
        assert check_no_lookup_without_appointments(faq_item, flagged).passed is True
        assert check_no_lookup_without_appointments(booking_item, clean).passed is True
    finally:
        await flagged.world.aclose()
        await clean.world.aclose()


@pytest.mark.unit
async def test_check_times_flag_skips_unoffered_time_check_when_disabled() -> None:
    """Per-case check_times=False allows example time-zone conversions (e.g. booking/time-zone)."""
    base_expect = {"outcome": {"kind": "none"}}
    checked_item = _item({**BOOKING_CASE, "expect": base_expect})
    unchecked_item = _item({**BOOKING_CASE, "expect": {**base_expect, "check_times": False}})
    turn = TurnRecord(
        user_text="I live in New York. Are times in my time zone?",
        reply="All times are in Mountain Time (for example, 9:00 AM MST is 11:00 AM Eastern).",
    )
    trace = await _trace([turn], [], [])
    try:
        checked = {r.name: r.passed for r in run_checks(checked_item, trace)}
        unchecked = {r.name: r.passed for r in run_checks(unchecked_item, trace)}
        assert checked["no invented times"] is False
        assert "no invented times" not in unchecked
    finally:
        await trace.world.aclose()
