"""Unit tests for all 12 typed riverbend_agent tools using respx."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx

from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.state import (
    get_pending_action,
    get_temp_last_slots,
    get_verification_token,
    read_session_state,
    set_temp_request_context,
    store_verification_token,
)
from riverbend_agent.tools import ToolDependencies, build_tools

from .conftest import (
    APPT_ID_1,
    APPT_ID_2,
    BASE_URL,
    FROZEN_NOW,
    FakeContext,
    make_appointment_payload,
    make_slot_payload,
    make_token_expiry,
)


def _tool_map(
    *,
    client: SchedulingApiClient,
    clock: FixedClock,
    sealer: PendingActionSealer,
    settings: AgentSettings,
) -> dict[str, Callable[..., Any]]:
    deps = ToolDependencies(client=client, clock=clock, sealer=sealer, settings=settings)
    return {tool.func.__name__: tool.func for tool in build_tools(deps)}


def _clinic_info_payload() -> dict[str, Any]:
    return {
        "hospital": {
            "name": "Riverbend General Hospital",
            "department": "Outpatient Scheduling",
            "time_zone": "America/Denver",
            "phone": "(303) 555-0142",
            "address": {
                "street": "400 Harbor Mill Road",
                "suite": "Suite 210",
                "city": "Riverbend",
                "state": "CO",
                "postal_code": "80000",
            },
            "directions": "From I-70 take exit 214.",
            "parking": "Free patient parking in Lot B.",
            "public_transit": "Bus route 12 stops at Harbor Mill and 4th.",
        },
        "office_hours": {
            "monday": {"open": "08:00:00", "close": "17:00:00"},
            "tuesday": {"open": "08:00:00", "close": "17:00:00"},
            "wednesday": {"open": "08:00:00", "close": "17:00:00"},
            "thursday": {"open": "08:00:00", "close": "19:00:00"},
            "friday": {"open": "08:00:00", "close": "17:00:00"},
            "saturday": {"open": "09:00:00", "close": "13:00:00"},
            "sunday": None,
            "closed_dates": ["2026-12-25", "2027-01-01"],
            "notes": "An appointment must start and end within office hours.",
        },
        "faq": [
            {
                "question": "How early should I arrive?",
                "answer": "Fifteen minutes early; new patients thirty minutes early.",
            }
        ],
    }


@respx.mock
async def test_catalog_insurance_clinic_info_and_handoff_tools(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """Catalog, insurance, clinic info (by topic), and staff handoff return structured dicts."""
    respx.get(f"{BASE_URL}/v1/appointment-types").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": "new-patient", "name": "New Patient Visit", "duration_minutes": 60},
                {"id": "lab-work", "name": "Lab Work", "duration_minutes": 15},
            ],
        )
    )
    respx.get(f"{BASE_URL}/v1/insurance").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ambiguous",
                "query": "Medicaid",
                "matched_plan": None,
                "candidates": ["Colorado Medicaid (Health First Colorado)"],
                "notes": "Only Colorado Medicaid is accepted.",
            },
        )
    )
    respx.get(f"{BASE_URL}/v1/clinic-info").mock(
        return_value=httpx.Response(200, json=_clinic_info_payload())
    )
    handoff_route = respx.post(f"{BASE_URL}/v1/handoffs").mock(
        return_value=httpx.Response(
            201,
            json={
                "id": str(APPT_ID_1),
                "reason": "Insurance coverage question",
                "status": "recorded",
                "created_at": FROZEN_NOW.isoformat(),
                "clinic_phone": "(303) 555-0142",
                "office_hours_summary": (
                    "Mon-Wed, Fri 08:00-17:00; Thu 08:00-19:00; Sat 09:00-13:00"
                ),
            },
        )
    )

    set_temp_request_context(fake_ctx.state, session_ref_hash="a" * 64)

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        types_res = await tools["list_appointment_types"](tool_context=fake_ctx)
        assert types_res["status"] == "ok"
        assert len(types_res["appointment_types"]) == 2

        ins_res = await tools["check_insurance"](plan_name="Medicaid", tool_context=fake_ctx)
        assert ins_res["status"] == "ok"
        assert ins_res["insurance_status"] == "ambiguous"
        assert ins_res["candidates"] == ["Colorado Medicaid (Health First Colorado)"]

        parking_res = await tools["get_clinic_info"](topic="parking", tool_context=fake_ctx)
        assert parking_res["status"] == "ok"
        assert "Lot B" in parking_res["parking"]

        all_res = await tools["get_clinic_info"](topic="all", tool_context=fake_ctx)
        assert all_res["status"] == "ok"
        assert "office_hours" in all_res
        assert "faq" in all_res

        bad_topic = await tools["get_clinic_info"](topic="cafeteria", tool_context=fake_ctx)
        assert bad_topic["status"] == "error"
        assert bad_topic["code"] == "validation_error"

        handoff_res = await tools["request_staff_handoff"](
            reason="Insurance coverage question", tool_context=fake_ctx
        )
        assert handoff_res["status"] == "ok"
        assert handoff_res["callback_available"] is False
        assert handoff_res["clinic_phone"] == "(303) 555-0142"
        assert read_session_state(fake_ctx.state).handoff_requested is True
        body = json.loads(handoff_route.calls[0].request.content)
        assert body["conversation_ref"] == "a" * 64


@respx.mock
async def test_verify_patient_counts_malformed_codes_and_decodes_look_alikes(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """F-09: a code-only attempt that is still not a valid code counts toward the 3-strike
    handoff (without calling the API), and O/I/L look-alikes are decoded before lookup."""
    search_route = respx.post(f"{BASE_URL}/v1/appointments:search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "appointment": make_appointment_payload(),
                        "verification_token": "tok-verified-1",
                        "verification_token_expires_at": make_token_expiry(),
                    }
                ]
            },
        )
    )
    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        outcomes = [
            await tools["verify_patient"](confirmation_code=bad, tool_context=fake_ctx)
            for bad in ("7KQ4-M2XU", "7KQ4M2X", "ABCD-EFGH-1")
        ]
        assert [o["status"] for o in outcomes] == ["not_found"] * 3
        assert [o["failed_attempts"] for o in outcomes] == [1, 2, 3]
        assert [o["handoff_recommended"] for o in outcomes] == [False, False, True]
        assert search_route.call_count == 0

        ok = await tools["verify_patient"](confirmation_code="7kq4-m2xo", tool_context=fake_ctx)
        assert ok["status"] == "ok"
        assert search_route.call_count == 1
        sent = json.loads(search_route.calls.last.request.content)
        assert sent["code"] == "7KQ4M2X0"


@respx.mock
async def test_verify_patient_stores_tokens_never_pii_and_tracks_failures(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """verify_patient stores opaque tokens only, tracks failures, recommends handoff at 3."""
    search_route = respx.post(f"{BASE_URL}/v1/appointments:search").mock(
        side_effect=[
            httpx.Response(200, json={"results": []}),
            httpx.Response(200, json={"results": []}),
            httpx.Response(200, json={"results": []}),
            httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "appointment": make_appointment_payload(),
                            "verification_token": "tok-verified-1",
                            "verification_token_expires_at": make_token_expiry(),
                        }
                    ]
                },
            ),
        ]
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        # Invalid arguments (both code and name) -> validation_error
        bad = await tools["verify_patient"](
            confirmation_code="7KQ4M2XD",
            patient_name="Jane Doe",
            patient_dob="1990-05-14",
            tool_context=fake_ctx,
        )
        assert bad["status"] == "error"
        assert bad["code"] == "validation_error"

        r1 = await tools["verify_patient"](
            patient_name="Jane Doe", patient_dob="1990-05-14", tool_context=fake_ctx
        )
        assert r1["status"] == "not_found"
        assert r1["failed_attempts"] == 1
        assert r1["handoff_recommended"] is False

        r2 = await tools["verify_patient"](confirmation_code="7KQ4M2XD", tool_context=fake_ctx)
        assert r2["failed_attempts"] == 2
        assert r2["handoff_recommended"] is False

        r3 = await tools["verify_patient"](confirmation_code="7KQ4M2XD", tool_context=fake_ctx)
        assert r3["failed_attempts"] == 3
        assert r3["handoff_recommended"] is True

        r4 = await tools["verify_patient"](
            patient_name="Jane Doe", patient_dob="1990-05-14", tool_context=fake_ctx
        )
        assert r4["status"] == "ok"
        assert len(r4["appointments"]) == 1
        assert read_session_state(fake_ctx.state).failed_verifications == 0

        # Zero raw name/DOB in session state
        dumped_state = json.dumps(fake_ctx.state)
        assert "Jane Doe" not in dumped_state
        assert "1990-05-14" not in dumped_state
        assert get_verification_token(fake_ctx.state, APPT_ID_1) is not None
        assert search_route.call_count == 4


@respx.mock
async def test_find_available_slots_records_slots_and_handles_for_appointment_token_expiry(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """find_available_slots enforces token for for_appointment_id and clears expired tokens."""
    respx.get(f"{BASE_URL}/v1/availability").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "type_id": "follow-up",
                    "time_zone": "America/Denver",
                    "days": [
                        {
                            "date": "2026-12-03",
                            "open_slots": 1,
                            "first_start": "2026-12-03T10:00:00-07:00",
                            "last_start": "2026-12-03T10:00:00-07:00",
                        }
                    ],
                    "slots": [make_slot_payload(slot_id="slot-unscoped-1")],
                    "next_cursor": None,
                },
            ),
            httpx.Response(
                403,
                json={
                    "type": "/problems/verification_expired",
                    "title": "Verification expired",
                    "status": 403,
                    "detail": "Token expired.",
                    "code": "verification_expired",
                },
            ),
        ]
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        # Unscoped search succeeds and records offered slots + temp:last_slots
        res = await tools["find_available_slots"](
            type_id="follow-up",
            date_from="2026-12-03",
            date_to="2026-12-03",
            tool_context=fake_ctx,
        )
        assert res["status"] == "ok"
        assert "slot-unscoped-1" in read_session_state(fake_ctx.state).offered_slot_ids
        assert len(get_temp_last_slots(fake_ctx.state)) == 1

        # Scoped search without verification token fails cleanly
        unverified = await tools["find_available_slots"](
            type_id="follow-up",
            date_from="2026-12-03",
            date_to="2026-12-03",
            for_appointment_id=str(APPT_ID_1),
            tool_context=fake_ctx,
        )
        assert unverified["status"] == "error"
        assert unverified["code"] == "verification_failed"
        assert unverified["requires_verification"] is True

        # Server returns 403 verification_expired -> clears expired token and prompts re-verify
        store_verification_token(
            fake_ctx.state, APPT_ID_1, "tok-about-to-expire", FROZEN_NOW + timedelta(minutes=10)
        )
        expired_res = await tools["find_available_slots"](
            type_id="follow-up",
            date_from="2026-12-03",
            date_to="2026-12-03",
            for_appointment_id=str(APPT_ID_1),
            tool_context=fake_ctx,
        )
        assert expired_res["status"] == "error"
        assert expired_res["code"] == "verification_expired"
        assert expired_res["requires_reverification"] is True
        assert get_verification_token(fake_ctx.state, APPT_ID_1) is None


@respx.mock
async def test_propose_and_commit_booking_happy_path_and_scoped_slot_rejection(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """propose_booking rejects bad slots; commit_pending_action books and updates state."""
    respx.get(f"{BASE_URL}/v1/availability").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "type_id": "new-patient",
                    "time_zone": "America/Denver",
                    "days": [],
                    "slots": [
                        make_slot_payload(
                            slot_id="slot-new-1",
                            type_id="new-patient",
                            starts_at="2026-12-03T10:00:00-07:00",
                            ends_at="2026-12-03T11:00:00-07:00",
                            duration_minutes=60,
                            display_label="Thu Dec 3, 2026, 10:00 AM MST",
                        )
                    ],
                    "next_cursor": None,
                },
            ),
            httpx.Response(
                200,
                json={
                    "type_id": "new-patient",
                    "time_zone": "America/Denver",
                    "days": [],
                    "slots": [
                        make_slot_payload(
                            slot_id="slot-scoped-1",
                            type_id="new-patient",
                            starts_at="2026-12-03T11:00:00-07:00",
                            ends_at="2026-12-03T12:00:00-07:00",
                            duration_minutes=60,
                        )
                    ],
                    "next_cursor": None,
                },
            ),
        ]
    )
    book_route = respx.post(f"{BASE_URL}/v1/appointments").mock(
        return_value=httpx.Response(
            201,
            json={
                "appointment": make_appointment_payload(
                    appointment_id=APPT_ID_1,
                    type_id="new-patient",
                    type_name="New Patient Visit",
                    duration_minutes=60,
                    confirmation_code="8NB5P3YR",
                ),
                "verification_token": "tok-booked-1",
                "verification_token_expires_at": make_token_expiry(),
            },
        )
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        # Unoffered slot rejected
        unoffered = await tools["propose_booking"](
            slot_ref="invented-slot",
            patient_name="Maria Lopez",
            patient_dob="1988-07-19",
            tool_context=fake_ctx,
        )
        assert unoffered["status"] == "error"
        assert unoffered["code"] == "invalid_slot_id"

        # Fetch unscoped + scoped slots (tool output exposes short slot_ref, not raw slot_id)
        unscoped_res = await tools["find_available_slots"](
            type_id="new-patient",
            date_from="2026-12-03",
            date_to="2026-12-03",
            tool_context=fake_ctx,
        )
        unscoped_ref = unscoped_res["slots"][0]["slot_ref"]
        assert "slot_id" not in unscoped_res["slots"][0]

        store_verification_token(
            fake_ctx.state, APPT_ID_2, "tok-2", FROZEN_NOW + timedelta(minutes=15)
        )
        scoped_res = await tools["find_available_slots"](
            type_id="new-patient",
            date_from="2026-12-03",
            date_to="2026-12-03",
            for_appointment_id=str(APPT_ID_2),
            tool_context=fake_ctx,
        )
        scoped_ref = scoped_res["slots"][0]["slot_ref"]

        # Scoped slot rejected for plain booking
        scoped_err = await tools["propose_booking"](
            slot_ref=scoped_ref,
            patient_name="Maria Lopez",
            patient_dob="1988-07-19",
            tool_context=fake_ctx,
        )
        assert scoped_err["status"] == "error"
        assert scoped_err["code"] == "slot_scope_mismatch"

        # Valid propose_booking returns patient_readback ONLY in tool result, zero PII in state
        proposed = await tools["propose_booking"](
            slot_ref=unscoped_ref,
            patient_name="Maria Lopez",
            patient_dob="1988-07-19",
            tool_context=fake_ctx,
        )
        assert proposed["status"] == "pending_confirmation"
        assert proposed["patient_readback"] == "Maria Lopez, born July 19, 1988"
        stored_pa = get_pending_action(fake_ctx.state)
        assert stored_pa is not None
        assert "Maria Lopez" not in stored_pa.readback
        assert "1988" not in stored_pa.readback
        assert "July 19" not in stored_pa.readback
        dumped_state = json.dumps(fake_ctx.state)
        assert "Maria Lopez" not in dumped_state
        assert "1988-07-19" not in dumped_state

        # Commit pending booking
        committed = await tools["commit_pending_action"](
            pending_action_id=proposed["pending_action_id"],
            tool_context=fake_ctx,
        )
        assert committed["status"] == "ok"
        assert committed["confirmation_code"] == "8NB5P3YR"
        assert get_pending_action(fake_ctx.state) is None
        assert get_verification_token(fake_ctx.state, APPT_ID_1) is not None
        assert read_session_state(fake_ctx.state).last_action_outcome is not None

        sent_body = json.loads(book_route.calls[0].request.content)
        assert sent_body["slot_id"] == "slot-new-1"
        assert sent_body["patient"] == {"name": "Maria Lopez", "dob": "1988-07-19"}


@respx.mock
async def test_propose_reschedule_rejects_type_mismatch_and_replacement_works(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """propose_reschedule blocks type changes locally; propose_replacement + commit succeeds."""
    store_verification_token(fake_ctx.state, APPT_ID_1, "tok-1", FROZEN_NOW + timedelta(minutes=15))
    respx.get(f"{BASE_URL}/v1/availability").mock(
        return_value=httpx.Response(
            200,
            json={
                "type_id": "annual-physical",
                "time_zone": "America/Denver",
                "days": [],
                "slots": [
                    make_slot_payload(
                        slot_id="slot-phys-1",
                        type_id="annual-physical",
                        starts_at="2026-12-02T10:00:00-07:00",
                        ends_at="2026-12-02T10:45:00-07:00",
                        duration_minutes=45,
                        display_label="Wed Dec 2, 2026, 10:00 AM MST",
                    )
                ],
                "next_cursor": None,
            },
        )
    )
    respx.get(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        return_value=httpx.Response(
            200,
            json={
                "appointment": make_appointment_payload(
                    starts_at="2026-12-01T15:00:00-07:00",  # within 24h of 09:00 MST
                    ends_at="2026-12-01T15:30:00-07:00",
                )
            },
        )
    )
    respx.post(f"{BASE_URL}/v1/appointments/{APPT_ID_1}:replace").mock(
        return_value=httpx.Response(
            200,
            json={
                "cancelled_appointment": make_appointment_payload(status="cancelled", version=2),
                "new_appointment": make_appointment_payload(
                    appointment_id=APPT_ID_2,
                    confirmation_code="9PC6R4ZT",
                    type_id="annual-physical",
                    type_name="Annual Physical",
                    duration_minutes=45,
                    starts_at="2026-12-02T10:00:00-07:00",
                    ends_at="2026-12-02T10:45:00-07:00",
                ),
                "verification_token": "tok-new-2",
                "verification_token_expires_at": make_token_expiry(),
            },
        )
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        avail = await tools["find_available_slots"](
            type_id="annual-physical",
            date_from="2026-12-02",
            date_to="2026-12-02",
            for_appointment_id=str(APPT_ID_1),
            tool_context=fake_ctx,
        )
        phys_ref = avail["slots"][0]["slot_ref"]

        # Reschedule rejects type mismatch before server mutation
        mismatch = await tools["propose_reschedule"](
            appointment_id=str(APPT_ID_1),
            slot_ref=phys_ref,
            tool_context=fake_ctx,
        )
        assert mismatch["status"] == "error"
        assert mismatch["code"] == "type_change_not_allowed"

        # Replacement succeeds with explicit cancel+rebook readback and 24h advisory note
        proposed = await tools["propose_replacement"](
            appointment_id=str(APPT_ID_1),
            slot_ref=phys_ref,
            tool_context=fake_ctx,
        )
        assert proposed["status"] == "pending_confirmation"
        assert "cancel" in proposed["readback"].lower()
        assert "new confirmation code" in proposed["readback"].lower()
        assert proposed["advisory_note"] is not None

        committed = await tools["commit_pending_action"](
            pending_action_id=proposed["pending_action_id"],
            tool_context=fake_ctx,
        )
        assert committed["status"] == "ok"
        assert committed["confirmation_code"] == "9PC6R4ZT"
        assert get_verification_token(fake_ctx.state, APPT_ID_2) is not None


@respx.mock
async def test_propose_cancel_confirm_reschedule_and_mid_conversation_expiry_and_timeout(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """Covers cancel, confirm, mid-conversation verification_expired, 401, and commit timeout."""
    store_verification_token(fake_ctx.state, APPT_ID_1, "tok-1", FROZEN_NOW + timedelta(minutes=15))
    respx.get(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        return_value=httpx.Response(200, json={"appointment": make_appointment_payload()})
    )
    respx.post(f"{BASE_URL}/v1/appointments/{APPT_ID_1}:confirm").mock(
        side_effect=[
            httpx.Response(
                403,
                json={
                    "type": "/problems/verification_expired",
                    "title": "Verification expired",
                    "status": 403,
                    "detail": "Token expired.",
                    "code": "verification_expired",
                },
            ),
            httpx.Response(
                200,
                json={"appointment": make_appointment_payload(status="confirmed", version=2)},
            ),
        ]
    )
    respx.post(f"{BASE_URL}/v1/appointments/{APPT_ID_1}:cancel").mock(
        side_effect=httpx.ReadTimeout("commit timed out")
    )

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        mutation_max_retries=0,
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        # Confirm proposal -> first commit gets 403 verification_expired -> token cleared
        prop_confirm = await tools["propose_confirmation"](
            appointment_id=str(APPT_ID_1), tool_context=fake_ctx
        )
        assert prop_confirm["status"] == "pending_confirmation"

        exp_commit = await tools["commit_pending_action"](
            pending_action_id=prop_confirm["pending_action_id"], tool_context=fake_ctx
        )
        assert exp_commit["status"] == "error"
        assert exp_commit["code"] == "verification_expired"
        assert exp_commit["requires_reverification"] is True
        assert get_verification_token(fake_ctx.state, APPT_ID_1) is None

        # Re-verify (store fresh token) -> commit succeeds
        store_verification_token(
            fake_ctx.state, APPT_ID_1, "tok-fresh", FROZEN_NOW + timedelta(minutes=15)
        )
        ok_confirm = await tools["commit_pending_action"](
            pending_action_id=prop_confirm["pending_action_id"], tool_context=fake_ctx
        )
        assert ok_confirm["status"] == "ok"
        assert ok_confirm["action_type"] == "confirm"

        # Cancel proposal -> commit times out -> returns status="unknown", keeps pending_action
        prop_cancel = await tools["propose_cancellation"](
            appointment_id=str(APPT_ID_1), tool_context=fake_ctx
        )
        assert prop_cancel["status"] == "pending_confirmation"

        timeout_commit = await tools["commit_pending_action"](
            pending_action_id=prop_cancel["pending_action_id"], tool_context=fake_ctx
        )
        assert timeout_commit["status"] == "unknown"
        assert timeout_commit["retryable"] is True
        assert get_pending_action(fake_ctx.state) is not None


@respx.mock
async def test_unauthenticated_401_never_clears_patient_verification_token(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """401 unauthenticated is service auth failure and must not prompt patient re-verification."""
    store_verification_token(fake_ctx.state, APPT_ID_1, "tok-1", FROZEN_NOW + timedelta(minutes=15))
    respx.get(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        return_value=httpx.Response(
            401,
            json={
                "type": "/problems/unauthenticated",
                "title": "Unauthenticated",
                "status": 401,
                "detail": "Missing gateway bearer token.",
                "code": "unauthenticated",
            },
        )
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)
        res = await tools["propose_cancellation"](
            appointment_id=str(APPT_ID_1), tool_context=fake_ctx
        )

    assert res["status"] == "error"
    assert res["code"] == "unauthenticated"
    assert res.get("requires_reverification") is not True
    assert get_verification_token(fake_ctx.state, APPT_ID_1) is not None


@pytest.mark.parametrize("bad_id", ["not-a-uuid", ""])
async def test_tools_reject_malformed_uuids_without_raising(
    bad_id: str,
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """Malformed UUID inputs return structured validation_error dicts, never stack traces."""
    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)
        res = await tools["propose_cancellation"](appointment_id=bad_id, tool_context=fake_ctx)
        assert res["status"] == "error"
        assert res["code"] == "validation_error"


@respx.mock
async def test_all_clinic_info_topics_and_input_validation_errors(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """Every ClinicInfoTopic returns its grounded section; bad tool inputs return errors."""
    respx.get(f"{BASE_URL}/v1/clinic-info").mock(
        return_value=httpx.Response(200, json=_clinic_info_payload())
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        for topic, expected_key in [
            ("hours", "office_hours"),
            ("address", "address"),
            ("directions", "directions"),
            ("parking", "parking"),
            ("transit", "public_transit"),
            ("phone", "phone"),
            ("faq", "faq"),
        ]:
            res = await tools["get_clinic_info"](topic=topic, tool_context=fake_ctx)
            assert res["status"] == "ok"
            assert expected_key in res

        assert (await tools["check_insurance"](plan_name="   ", tool_context=fake_ctx))[
            "code"
        ] == "validation_error"
        assert (await tools["request_staff_handoff"](reason="   ", tool_context=fake_ctx))[
            "code"
        ] == "validation_error"
        assert (
            await tools["verify_patient"](
                patient_name="Jane", patient_dob="not-a-date", tool_context=fake_ctx
            )
        )["code"] == "validation_error"

        # find_available_slots validation branches
        invalid_avail_cases: list[dict[str, Any]] = [
            {"type_id": "invalid-type", "date_from": "2026-12-03", "date_to": "2026-12-03"},
            {"type_id": "lab-work", "date_from": "bad", "date_to": "2026-12-03"},
            {
                "type_id": "lab-work",
                "date_from": "2026-12-03",
                "date_to": "2026-12-03",
                "time_from": "bad",
            },
            {
                "type_id": "lab-work",
                "date_from": "2026-12-03",
                "date_to": "2026-12-03",
                "time_to": "99:99",
            },
            {
                "type_id": "lab-work",
                "date_from": "2026-12-03",
                "date_to": "2026-12-03",
                "preferred_time": "10:00Z",
            },
            {
                "type_id": "lab-work",
                "date_from": "2026-12-03",
                "date_to": "2026-12-03",
                "limit": 99,
            },
            {
                "type_id": "lab-work",
                "date_from": "2026-12-03",
                "date_to": "2026-12-03",
                "for_appointment_id": "not-uuid",
            },
        ]
        for kwargs in invalid_avail_cases:
            err = await tools["find_available_slots"](tool_context=fake_ctx, **kwargs)
            assert err["status"] == "error"
            assert err["code"] == "validation_error"

        # propose_booking bad DOB / bad name
        assert (
            await tools["propose_booking"](
                slot_ref="S1", patient_name="Jane", patient_dob="1990/01/01", tool_context=fake_ctx
            )
        )["code"] == "validation_error"
        assert (
            await tools["propose_booking"](
                slot_ref="S1", patient_name="   ", patient_dob="1990-01-01", tool_context=fake_ctx
            )
        )["code"] == "validation_error"


@respx.mock
async def test_reschedule_cancel_commits_and_error_recovery_branches(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """Covers reschedule/cancel commits, expired/tampered pending actions, and API error codes."""
    store_verification_token(fake_ctx.state, APPT_ID_1, "tok-1", FROZEN_NOW + timedelta(minutes=15))
    respx.get(f"{BASE_URL}/v1/availability").mock(
        return_value=httpx.Response(
            200,
            json={
                "type_id": "follow-up",
                "time_zone": "America/Denver",
                "days": [],
                "slots": [make_slot_payload(slot_id="slot-fu-2")],
                "next_cursor": None,
            },
        )
    )
    respx.get(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        return_value=httpx.Response(
            200, json={"appointment": make_appointment_payload(status="confirmed")}
        )
    )
    respx.patch(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        side_effect=[
            httpx.Response(
                409,
                json={
                    "type": "/problems/idempotency_in_progress",
                    "title": "In progress",
                    "status": 409,
                    "detail": "In progress.",
                    "code": "idempotency_in_progress",
                },
            ),
            httpx.Response(
                200,
                json={"appointment": make_appointment_payload(version=2)},
            ),
        ]
    )
    respx.post(f"{BASE_URL}/v1/appointments/{APPT_ID_1}:cancel").mock(
        side_effect=[
            httpx.Response(
                409,
                json={
                    "type": "/problems/invalid_state",
                    "title": "Invalid state",
                    "status": 409,
                    "detail": "Already cancelled.",
                    "code": "invalid_state",
                },
            ),
            httpx.Response(
                200,
                json={"appointment": make_appointment_payload(status="cancelled", version=3)},
            ),
        ]
    )

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        mutation_max_retries=0,
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        # No pending action
        no_pa = await tools["commit_pending_action"](
            pending_action_id="missing", tool_context=fake_ctx
        )
        assert no_pa["code"] == "no_pending_action"

        # Same-type reschedule happy path: 409 idempotency_in_progress reconciles automatically
        # within the shielded commit grace window using the identical Idempotency-Key!
        avail = await tools["find_available_slots"](
            type_id="follow-up",
            date_from="2026-12-03",
            date_to="2026-12-03",
            for_appointment_id=str(APPT_ID_1),
            tool_context=fake_ctx,
        )
        prop_resched = await tools["propose_reschedule"](
            appointment_id=str(APPT_ID_1),
            slot_ref=avail["slots"][0]["slot_ref"],
            tool_context=fake_ctx,
        )
        assert prop_resched["status"] == "pending_confirmation"
        assert "reset" in (prop_resched["advisory_note"] or "").lower()

        ok_resched = await tools["commit_pending_action"](
            pending_action_id=prop_resched["pending_action_id"], tool_context=fake_ctx
        )
        assert ok_resched["status"] == "ok"
        assert ok_resched["action_type"] == "reschedule"
        assert get_pending_action(fake_ctx.state) is None

        # Cancel terminal 409 invalid_state clears pending_action; re-propose + commit succeeds
        prop_cancel = await tools["propose_cancellation"](
            appointment_id=str(APPT_ID_1), tool_context=fake_ctx
        )
        err_cancel = await tools["commit_pending_action"](
            pending_action_id=prop_cancel["pending_action_id"], tool_context=fake_ctx
        )
        assert err_cancel["status"] == "error"
        assert err_cancel["code"] == "invalid_state"
        assert get_pending_action(fake_ctx.state) is None

        prop_cancel_2 = await tools["propose_cancellation"](
            appointment_id=str(APPT_ID_1), tool_context=fake_ctx
        )
        ok_cancel = await tools["commit_pending_action"](
            pending_action_id=prop_cancel_2["pending_action_id"], tool_context=fake_ctx
        )
        assert ok_cancel["status"] == "ok"
        assert ok_cancel["action_type"] == "cancel"

        # Expired pending action clears itself cleanly
        prop_exp = await tools["propose_cancellation"](
            appointment_id=str(APPT_ID_1), tool_context=fake_ctx
        )
        frozen_clock.advance(timedelta(minutes=11))
        exp_res = await tools["commit_pending_action"](
            pending_action_id=prop_exp["pending_action_id"], tool_context=fake_ctx
        )
        assert exp_res["code"] == "pending_action_expired"
        assert get_pending_action(fake_ctx.state) is None

        # Locally expired verification token cleared on propose_*
        frozen_clock.advance(timedelta(minutes=10))
        local_exp = await tools["propose_cancellation"](
            appointment_id=str(APPT_ID_1), tool_context=fake_ctx
        )
        assert local_exp["code"] == "verification_expired"
        assert local_exp["requires_reverification"] is True
        assert get_verification_token(fake_ctx.state, APPT_ID_1) is None


@respx.mock
async def test_proposal_state_guards_and_error_mapping_branches(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """Rejects cancelled/past/confirmed state transitions and maps 429/timeout/unexpected errors."""
    store_verification_token(fake_ctx.state, APPT_ID_1, "tok-1", FROZEN_NOW + timedelta(minutes=15))
    respx.get(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        side_effect=[
            httpx.Response(200, json={"appointment": make_appointment_payload(status="cancelled")}),
            httpx.Response(200, json={"appointment": make_appointment_payload(is_past=True)}),
            httpx.Response(200, json={"appointment": make_appointment_payload(status="confirmed")}),
            httpx.Response(200, json={"appointment": make_appointment_payload(status="cancelled")}),
            httpx.Response(200, json={"appointment": make_appointment_payload(is_past=True)}),
        ]
    )
    respx.post(f"{BASE_URL}/v1/appointments:search").mock(
        return_value=httpx.Response(
            429,
            headers={"Retry-After": "900"},
            json={
                "type": "/problems/verification_locked",
                "title": "Locked",
                "status": 429,
                "detail": "Locked out.",
                "code": "verification_locked",
            },
        )
    )
    respx.get(f"{BASE_URL}/v1/appointment-types").mock(side_effect=httpx.ConnectError("down"))
    respx.get(f"{BASE_URL}/v1/insurance").mock(side_effect=httpx.ReadTimeout("slow"))

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        read_max_retries=0,
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        assert (
            await tools["propose_cancellation"](
                appointment_id=str(APPT_ID_1), tool_context=fake_ctx
            )
        )["code"] == "invalid_state"
        assert (
            await tools["propose_cancellation"](
                appointment_id=str(APPT_ID_1), tool_context=fake_ctx
            )
        )["code"] == "invalid_state"
        assert (
            await tools["propose_confirmation"](
                appointment_id=str(APPT_ID_1), tool_context=fake_ctx
            )
        )["code"] == "invalid_state"
        assert (
            await tools["propose_confirmation"](
                appointment_id=str(APPT_ID_1), tool_context=fake_ctx
            )
        )["code"] == "invalid_state"
        assert (
            await tools["propose_confirmation"](
                appointment_id=str(APPT_ID_1), tool_context=fake_ctx
            )
        )["code"] == "invalid_state"

        locked = await tools["verify_patient"](confirmation_code="7KQ4M2XD", tool_context=fake_ctx)
        assert locked["code"] == "verification_locked"
        assert locked["handoff_recommended"] is True
        assert locked["retry_after_seconds"] == 900

        transport_err = await tools["list_appointment_types"](tool_context=fake_ctx)
        assert transport_err["code"] == "service_unavailable"
        assert transport_err["retryable"] is True

        timeout_err = await tools["check_insurance"](plan_name="Aetna", tool_context=fake_ctx)
        assert timeout_err["code"] == "service_unavailable"
        assert timeout_err["retryable"] is True

    # Unexpected internal exception never leaks raw stack trace or message
    from riverbend_agent.tools._common import map_api_error

    mapped = map_api_error(RuntimeError("sensitive internal detail"))
    assert mapped["code"] == "internal_error"
    assert "sensitive internal detail" not in mapped["message"]


@respx.mock
async def test_hardening_inverted_ranges_future_dob_tampered_pending_and_verification_failed(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """Covers inverted dates/times, future DOB, tampered PendingAction, and 403 failed clearing."""
    store_verification_token(
        fake_ctx.state, APPT_ID_1, "tok-bad", FROZEN_NOW + timedelta(minutes=15)
    )
    respx.get(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        return_value=httpx.Response(
            403,
            json={
                "type": "/problems/verification_failed",
                "title": "Verification failed",
                "status": 403,
                "detail": "Token signature invalid.",
                "code": "verification_failed",
            },
        )
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        # Inverted date range and inverted time window rejected locally
        inv_dates = await tools["find_available_slots"](
            type_id="lab-work",
            date_from="2026-12-10",
            date_to="2026-12-03",
            tool_context=fake_ctx,
        )
        assert inv_dates["code"] == "invalid_date_range"

        inv_times = await tools["find_available_slots"](
            type_id="lab-work",
            date_from="2026-12-03",
            date_to="2026-12-03",
            time_from="15:00",
            time_to="10:00",
            tool_context=fake_ctx,
        )
        assert inv_times["code"] == "validation_error"

        # Future DOB rejected without leaking input
        future_dob = await tools["propose_booking"](
            slot_ref="S1",
            patient_name="Future Patient",
            patient_dob="2099-01-01",
            tool_context=fake_ctx,
        )
        assert future_dob["code"] == "validation_error"
        assert "2099-01-01" not in future_dob["message"]

        # 403 verification_failed clears rejected token and prompts verification
        failed_tok = await tools["propose_cancellation"](
            appointment_id=str(APPT_ID_1), tool_context=fake_ctx
        )
        assert failed_tok["code"] == "verification_failed"
        assert failed_tok["requires_verification"] is True
        assert get_verification_token(fake_ctx.state, APPT_ID_1) is None

        # Tampered PendingAction hash is rejected and cleared by commit_pending_action
        from riverbend_agent.pending import create_cancel_pending_action
        from riverbend_agent.state import set_pending_action
        from riverbend_contracts import AppointmentTypeId

        pa = create_cancel_pending_action(
            appointment_id=APPT_ID_1,
            expected_version=1,
            type_id=AppointmentTypeId.FOLLOW_UP,
            type_name="Follow-up Visit",
            starts_at=FROZEN_NOW + timedelta(days=2),
            display_time="Thu Dec 3, 2026, 9:00 AM MST",
            advisory_note=None,
            now=FROZEN_NOW,
            proposed_at_turn=1,
        )
        tampered = pa.model_copy(update={"args_hash": "0" * 64})
        set_pending_action(fake_ctx.state, tampered)
        invalid_commit = await tools["commit_pending_action"](
            pending_action_id=tampered.pending_action_id, tool_context=fake_ctx
        )
        assert invalid_commit["code"] == "pending_action_invalid"
        assert get_pending_action(fake_ctx.state) is None


@respx.mock
@pytest.mark.parametrize("action", ["book", "reschedule", "cancel", "confirm", "replace"])
async def test_commit_malformed_2xx_response_returns_unknown_and_keeps_pending_action(
    action: str,
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """Finding 3: 2xx with extra field on any of the 5 mutations -> status='unknown' + keep PA."""
    from riverbend_agent.tools import AgentToolCode

    store_verification_token(fake_ctx.state, APPT_ID_1, "tok-1", FROZEN_NOW + timedelta(minutes=15))
    respx.get(f"{BASE_URL}/v1/availability").mock(
        return_value=httpx.Response(
            200,
            json={
                "type_id": "follow-up",
                "time_zone": "America/Denver",
                "days": [],
                "slots": [make_slot_payload(slot_id="slot-1")],
                "next_cursor": None,
            },
        )
    )
    respx.get(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        return_value=httpx.Response(200, json={"appointment": make_appointment_payload()})
    )

    bad_appt = {**make_appointment_payload(), "unexpected_extra_field": "boom"}
    respx.post(f"{BASE_URL}/v1/appointments").mock(
        return_value=httpx.Response(
            201,
            json={
                "appointment": bad_appt,
                "verification_token": "tok-new",
                "verification_token_expires_at": make_token_expiry(),
            },
        )
    )
    respx.patch(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        return_value=httpx.Response(200, json={"appointment": bad_appt})
    )
    respx.post(f"{BASE_URL}/v1/appointments/{APPT_ID_1}:cancel").mock(
        return_value=httpx.Response(200, json={"appointment": bad_appt})
    )
    respx.post(f"{BASE_URL}/v1/appointments/{APPT_ID_1}:confirm").mock(
        return_value=httpx.Response(200, json={"appointment": bad_appt})
    )
    respx.post(f"{BASE_URL}/v1/appointments/{APPT_ID_1}:replace").mock(
        return_value=httpx.Response(
            200,
            json={
                "cancelled_appointment": bad_appt,
                "new_appointment": bad_appt,
                "verification_token": "tok-new",
                "verification_token_expires_at": make_token_expiry(),
            },
        )
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider()
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)
        if action == "book":
            avail = await tools["find_available_slots"](
                type_id="follow-up",
                date_from="2026-12-03",
                date_to="2026-12-03",
                tool_context=fake_ctx,
            )
            prop = await tools["propose_booking"](
                slot_ref=avail["slots"][0]["slot_ref"],
                patient_name="Jane Doe",
                patient_dob="1990-05-14",
                tool_context=fake_ctx,
            )
        elif action == "reschedule":
            avail = await tools["find_available_slots"](
                type_id="follow-up",
                date_from="2026-12-03",
                date_to="2026-12-03",
                for_appointment_id=str(APPT_ID_1),
                tool_context=fake_ctx,
            )
            prop = await tools["propose_reschedule"](
                appointment_id=str(APPT_ID_1),
                slot_ref=avail["slots"][0]["slot_ref"],
                tool_context=fake_ctx,
            )
        elif action == "cancel":
            prop = await tools["propose_cancellation"](
                appointment_id=str(APPT_ID_1), tool_context=fake_ctx
            )
        elif action == "confirm":
            prop = await tools["propose_confirmation"](
                appointment_id=str(APPT_ID_1), tool_context=fake_ctx
            )
        else:
            avail = await tools["find_available_slots"](
                type_id="follow-up",
                date_from="2026-12-03",
                date_to="2026-12-03",
                for_appointment_id=str(APPT_ID_1),
                tool_context=fake_ctx,
            )
            prop = await tools["propose_replacement"](
                appointment_id=str(APPT_ID_1),
                slot_ref=avail["slots"][0]["slot_ref"],
                tool_context=fake_ctx,
            )

        assert prop["status"] == "pending_confirmation"
        outcome = await tools["commit_pending_action"](
            pending_action_id=prop["pending_action_id"], tool_context=fake_ctx
        )
        assert outcome["status"] == "unknown"
        assert outcome["code"] == AgentToolCode.OUTCOME_UNKNOWN
        assert outcome["retryable"] is True
        assert get_pending_action(fake_ctx.state) is not None


@respx.mock
async def test_handoff_failure_uses_temp_cached_clinic_contact_only_when_available(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """Finding 10: failed handoff returns handoff_recorded=False + temp-cached phone/hours only."""
    respx.post(f"{BASE_URL}/v1/handoffs").mock(return_value=httpx.Response(503, text="unavailable"))
    respx.get(f"{BASE_URL}/v1/clinic-info").mock(
        return_value=httpx.Response(200, json=_clinic_info_payload())
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider(), read_max_retries=0
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)

        # Before get_clinic_info: no hard-coded phone number returned
        no_cache = await tools["request_staff_handoff"](
            reason="Billing question", tool_context=fake_ctx
        )
        assert no_cache["status"] == "error"
        assert no_cache["handoff_recorded"] is False
        assert "clinic_phone" not in no_cache

        # After get_clinic_info caches contact in temp: state: phone & hours included on failure
        await tools["get_clinic_info"](topic="hours", tool_context=fake_ctx)
        with_cache = await tools["request_staff_handoff"](
            reason="Billing question", tool_context=fake_ctx
        )
        assert with_cache["status"] == "error"
        assert with_cache["handoff_recorded"] is False
        assert with_cache["clinic_phone"] == "(303) 555-0142"
        assert "office_hours_summary" in with_cache


@respx.mock
async def test_all_12_tools_always_include_status_on_error_paths(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
) -> None:
    """Finding 9: every one of the 12 tools returns a dict containing 'status' on error paths."""
    respx.get(f"{BASE_URL}/v1/appointment-types").mock(side_effect=httpx.ConnectError("down"))
    respx.get(f"{BASE_URL}/v1/clinic-info").mock(side_effect=httpx.ConnectError("down"))
    respx.get(f"{BASE_URL}/v1/insurance").mock(side_effect=httpx.ConnectError("down"))
    respx.post(f"{BASE_URL}/v1/handoffs").mock(side_effect=httpx.ConnectError("down"))

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider(), read_max_retries=0
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)
        ctx = FakeContext()
        calls: list[tuple[str, dict[str, Any]]] = [
            ("list_appointment_types", {}),
            ("find_available_slots", {"type_id": "bad", "date_from": "x", "date_to": "y"}),
            ("verify_patient", {}),
            ("propose_booking", {"slot_ref": "S1", "patient_name": "", "patient_dob": "bad"}),
            ("propose_reschedule", {"appointment_id": str(APPT_ID_1), "slot_ref": "S1"}),
            ("propose_cancellation", {"appointment_id": str(APPT_ID_1)}),
            ("propose_confirmation", {"appointment_id": str(APPT_ID_1)}),
            ("propose_replacement", {"appointment_id": str(APPT_ID_1), "slot_ref": "S1"}),
            ("commit_pending_action", {"pending_action_id": "missing"}),
            ("check_insurance", {"plan_name": "Aetna"}),
            ("get_clinic_info", {"topic": "hours"}),
            ("request_staff_handoff", {"reason": "help"}),
        ]
        assert {name for name, _ in calls} == set(tools.keys())
        for name, kwargs in calls:
            res = await tools[name](tool_context=ctx, **kwargs)
            assert isinstance(res, dict)
            assert "status" in res
            assert res["status"] == "error"


def test_twenty_four_hour_advisory_quotes_seed_policy_verbatim() -> None:
    """Finding 12: TWENTY_FOUR_HOUR_ADVISORY quotes only the canonical seed policy."""
    from riverbend_agent.tools._common import TWENTY_FOUR_HOUR_ADVISORY

    assert (
        TWENTY_FOUR_HOUR_ADVISORY
        == "Please cancel or reschedule at least 24 hours before your appointment."
    )


@respx.mock
async def test_m6_forward_notes_handoff_pii_redaction_response_error_and_cross_turn_contact(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
) -> None:
    """M6 forward fixes: handoff redacts PII, ResponseError has own copy, contact persists."""
    from riverbend_agent.client import SchedulingApiResponseError
    from riverbend_agent.tools._common import map_api_error

    # 1. SchedulingApiResponseError gets its own unexpected-response message
    mapped_resp = map_api_error(SchedulingApiResponseError("bad json"))
    assert mapped_resp["status"] == "error"
    assert mapped_resp["code"] == "service_unavailable"
    assert "unexpected response" in mapped_resp["message"].lower()

    # 2. request_staff_handoff scrubs DOB, confirmation codes, and email before forwarding
    handoff_route = respx.post(f"{BASE_URL}/v1/handoffs").mock(
        side_effect=[
            httpx.Response(
                201,
                json={
                    "id": str(APPT_ID_1),
                    "reason": "[REDACTED]",
                    "status": "recorded",
                    "created_at": FROZEN_NOW.isoformat(),
                    "clinic_phone": "(303) 555-0142",
                    "office_hours_summary": "Mon-Fri 08:00-17:00",
                },
            ),
            httpx.Response(503, text="down"),
        ]
    )
    respx.get(f"{BASE_URL}/v1/clinic-info").mock(
        return_value=httpx.Response(200, json=_clinic_info_payload())
    )

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider(), read_max_retries=0
    ) as client:
        tools = _tool_map(client=client, clock=frozen_clock, sealer=sealer, settings=local_settings)
        res = await tools["request_staff_handoff"](
            reason="Billing check for DOB 1990-05-14 code 7KQ4-M2XD email jane@example.com",
            tool_context=fake_ctx,
        )
        assert res["status"] == "ok"
        sent_body = json.loads(handoff_route.calls[0].request.content)
        assert "1990-05-14" not in sent_body["reason"]
        assert "7KQ4-M2XD" not in sent_body["reason"]
        assert "jane@example.com" not in sent_body["reason"]
        assert "[REDACTED]" in sent_body["reason"]

        # 3. Persisted clinic_contact survives across turns after temp: keys are cleared
        await tools["get_clinic_info"](topic="phone", tool_context=fake_ctx)
        fake_ctx.state.pop("temp:clinic_contact", None)
        fallback_err = await tools["request_staff_handoff"](
            reason="Needs staff assistance", tool_context=fake_ctx
        )
        assert fallback_err["status"] == "error"
        assert fallback_err["handoff_recorded"] is False
        assert fallback_err["clinic_phone"] == "(303) 555-0142"
        assert "office_hours_summary" in fallback_err


async def test_execute_pending_action_post_send_unexpected_error_returns_unknown_with_action_type(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-send unexpected error returns unknown with true action_type and keeps pending."""
    import structlog.testing

    from riverbend_agent.pending import create_cancel_pending_action
    from riverbend_agent.state import set_pending_action
    from riverbend_agent.tools._common import AgentToolCode, ToolDependencies
    from riverbend_agent.tools.commit import execute_pending_action
    from riverbend_contracts import AppointmentTypeId, PendingActionType

    store_verification_token(fake_ctx.state, APPT_ID_1, "tok-1", FROZEN_NOW + timedelta(minutes=15))
    pending = create_cancel_pending_action(
        appointment_id=APPT_ID_1,
        expected_version=1,
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=FROZEN_NOW + timedelta(days=2),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        advisory_note=None,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(fake_ctx.state, pending)

    async def _raise_post_send(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("boom: secret patient detail")

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider(), mutation_max_retries=0
    ) as client:
        monkeypatch.setattr(client, "cancel_appointment", _raise_post_send)
        deps = ToolDependencies(
            client=client, clock=frozen_clock, sealer=sealer, settings=local_settings
        )
        with structlog.testing.capture_logs() as captured:
            res = await execute_pending_action(pending, deps=deps, state=fake_ctx.state)

    assert res["status"] == "unknown"
    assert res["action_type"] == PendingActionType.CANCEL.value
    assert res["code"] == AgentToolCode.OUTCOME_UNKNOWN.value
    assert res["retryable"] is True
    assert get_pending_action(fake_ctx.state) == pending

    err_logs = [
        entry for entry in captured if entry.get("event") == "commit_post_send_unexpected_error"
    ]
    assert len(err_logs) == 1
    assert err_logs[0].get("error_type") == "RuntimeError"
    assert "boom" not in str(err_logs[0])
    assert "secret patient detail" not in str(err_logs[0])


async def test_execute_pending_action_pre_send_unexpected_error_maps_to_error_not_unknown(
    frozen_clock: FixedClock,
    sealer: PendingActionSealer,
    local_settings: AgentSettings,
    fake_ctx: FakeContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-send unexpected exception goes through map_api_error and must not return unknown."""
    from riverbend_agent.pending import create_cancel_pending_action
    from riverbend_agent.state import set_pending_action
    from riverbend_agent.tools import commit as commit_mod
    from riverbend_agent.tools._common import ToolDependencies
    from riverbend_agent.tools.commit import execute_pending_action
    from riverbend_contracts import AppointmentTypeId, ErrorCode

    pending = create_cancel_pending_action(
        appointment_id=APPT_ID_1,
        expected_version=1,
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=FROZEN_NOW + timedelta(days=2),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        advisory_note=None,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    set_pending_action(fake_ctx.state, pending)

    def _raise_pre_send(*_args: object, **_kwargs: object) -> str:
        raise RuntimeError("pre-send unexpected failure")

    monkeypatch.setattr(commit_mod, "resolve_verification_token", _raise_pre_send)

    async with SchedulingApiClient(
        base_url=BASE_URL, id_token_provider=NoopIdTokenProvider(), mutation_max_retries=0
    ) as client:
        deps = ToolDependencies(
            client=client, clock=frozen_clock, sealer=sealer, settings=local_settings
        )
        res = await execute_pending_action(pending, deps=deps, state=fake_ctx.state)

    assert res["status"] == "error"
    assert res["code"] == ErrorCode.INTERNAL_ERROR.value
    assert res["retryable"] is False
