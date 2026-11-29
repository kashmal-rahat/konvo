"""Component tests for extended StubChatLlm offline flows (booking, confirm, reschedule, cancel)."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import PrivateAttr, SecretStr

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from riverbend_agent.client import (
    NoopIdTokenProvider,
    SchedulingApiClient,
    SchedulingApiTransportError,
)
from riverbend_agent.clock import FixedClock
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_contracts import (
    AppointmentTypeId,
    BookAppointmentRequest,
    PatientInput,
    PendingActionType,
)
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.config import SchedulingApiSettings

DENVER = ZoneInfo("America/Denver")
FROZEN_NOW = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
ORIGIN = "http://localhost:8000"


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    event_name = ""
    data_lines: list[str] = []
    for line in raw.splitlines():
        if line.startswith("event: "):
            event_name = line[len("event: ") :].strip()
        elif line.startswith("data: "):
            data_lines.append(line[len("data: ") :])
        elif line == "" and event_name:
            payload = json.loads("\n".join(data_lines)) if data_lines else {}
            events.append((event_name, payload))
            event_name = ""
            data_lines = []
    return events


def _make_gateway_app() -> FastAPI:
    clock = FixedClock(FROZEN_NOW)
    sched_settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("test-slot-key-123456"),
        appointment_token_hmac_key=SecretStr("test-appt-key-123456"),
        hash_hmac_key=SecretStr("test-hash-key-123456"),
        trust_local_gateway_headers=True,
        clinic_clock_override=FROZEN_NOW.isoformat(),
    )
    sched_container = build_in_memory_container(settings=sched_settings, clock=clock)
    sched_app = create_scheduling_app(sched_settings, container=sched_container)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=sched_app),
        base_url="http://scheduling-api.test",
    )
    api_client = SchedulingApiClient(
        base_url="http://scheduling-api.test",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
    )
    gw_settings = GatewaySettings(
        app_env="local",
        llm_mode=LlmMode.STUB,
        chat_access_mode="disabled",
        scheduling_api_url="http://scheduling-api.test",
        hash_hmac_key=SecretStr("test-hash-key-123456"),
        session_cookie_key=SecretStr("test-cookie-key-123456"),
        client_ip_mode=ClientIpMode.LOCAL_PEER,
        cors_allowed_origins=[ORIGIN],
        cookie_secure=False,
        clinic_clock_override=FROZEN_NOW.isoformat(),
    )
    return create_app(
        gw_settings,
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )


async def _send_text(client: httpx.AsyncClient, text: str) -> list[tuple[str, dict[str, Any]]]:
    resp = await client.post(
        "/v1/chat/sessions/current/messages",
        headers={"Origin": ORIGIN},
        json={"text": text},
    )
    assert resp.status_code == 200, resp.text
    return _parse_sse(resp.text)


async def _send_action(
    client: httpx.AsyncClient, event: str, pending_action_id: str
) -> list[tuple[str, dict[str, Any]]]:
    resp = await client.post(
        "/v1/chat/sessions/current/messages",
        headers={"Origin": ORIGIN},
        json={"event": event, "pending_action_id": pending_action_id},
    )
    assert resp.status_code == 200, resp.text
    return _parse_sse(resp.text)


@pytest.mark.unit
async def test_stub_llm_full_booking_confirm_reschedule_cancel_flows() -> None:
    app = _make_gateway_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        sess = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert sess.status_code == 201

        # 1. Book flow via display_label slot selection (no raw slot_id in user bubble!)
        ev_avail = await _send_text(client, "I want to book a Follow-up Visit")
        slots_events = [p for name, p in ev_avail if name == "slots"]
        assert slots_events, "Expected slots SSE event"
        first_slot = slots_events[0]["slots"][0]
        label = first_slot["display_label"]

        ev_pick = await _send_text(client, f"I'd like to select {label}")
        pick_text = "".join(p["text"] for name, p in ev_pick if name == "token")
        assert "name" in pick_text.lower()
        assert "birth" in pick_text.lower()

        ev_prop = await _send_text(client, "Jane Doe, 1990-05-15")
        pending_events = [p for name, p in ev_prop if name == "pending_action"]
        assert pending_events, "Expected pending_action SSE event for booking"
        book_pa = pending_events[0]
        assert book_pa["action_type"] == "book"

        ev_confirm = await _send_action(client, "confirm", book_pa["pending_action_id"])
        done_payload = [p for name, p in ev_confirm if name == "done"][-1]
        assert done_payload["outcome"]["status"] == "succeeded"
        assert done_payload["outcome"]["action_type"] == "book"
        code = done_payload["outcome"]["confirmation_code"]
        assert len(code) == 8

        # 2. Confirm attendance flow via confirmation code + Confirm button
        ev_c_prop = await _send_text(client, f"Please confirm my appointment {code}")
        confirm_pas = [p for name, p in ev_c_prop if name == "pending_action"]
        assert confirm_pas, f"Expected pending_action for confirm, got {ev_c_prop}"
        assert confirm_pas[0]["action_type"] == "confirm"

        ev_c_done = await _send_action(client, "confirm", confirm_pas[0]["pending_action_id"])
        c_done = [p for name, p in ev_c_done if name == "done"][-1]
        assert c_done["outcome"]["status"] == "succeeded"
        assert c_done["outcome"]["action_type"] == "confirm"

        # 3. Reschedule flow via scoped slots + slot display_label selection + Confirm button
        ev_r_avail = await _send_text(client, f"I need to reschedule my appointment {code}")
        r_slots = [p for name, p in ev_r_avail if name == "slots"]
        assert r_slots, f"Expected slots SSE event for reschedule, got {ev_r_avail}"
        second_slot = r_slots[0]["slots"][1]
        ev_r_prop = await _send_text(client, f"I'd like to select {second_slot['display_label']}")
        r_pas = [p for name, p in ev_r_prop if name == "pending_action"]
        assert r_pas, f"Expected pending_action for reschedule, got {ev_r_prop}"
        assert r_pas[0]["action_type"] == "reschedule"

        ev_r_done = await _send_action(client, "confirm", r_pas[0]["pending_action_id"])
        r_done = [p for name, p in ev_r_done if name == "done"][-1]
        assert r_done["outcome"]["status"] == "succeeded"
        assert r_done["outcome"]["action_type"] == "reschedule"
        assert r_done["outcome"]["confirmation_code"] == code

        # 4. Cancel flow: decline via Change button first, then re-propose and confirm
        ev_x_prop = await _send_text(client, f"Please cancel my appointment {code}")
        x_pas = [p for name, p in ev_x_prop if name == "pending_action"]
        assert x_pas, f"Expected pending_action for cancel, got {ev_x_prop}"
        assert x_pas[0]["action_type"] == "cancel"

        ev_decline = await _send_action(client, "decline", x_pas[0]["pending_action_id"])
        decline_done = [p for name, p in ev_decline if name == "done"][-1]
        assert decline_done["outcome"]["status"] == "declined"

        # Already verified in session — asking "Cancel my appointment" without code still works
        ev_x_prop2 = await _send_text(client, "Cancel my appointment")
        x_pas2 = [p for name, p in ev_x_prop2 if name == "pending_action"]
        assert x_pas2
        assert x_pas2[0]["action_type"] == "cancel"

        ev_x_done = await _send_action(client, "confirm", x_pas2[0]["pending_action_id"])
        x_done = [p for name, p in ev_x_done if name == "done"][-1]
        assert x_done["outcome"]["status"] == "succeeded"
        assert x_done["outcome"]["action_type"] == "cancel"


@pytest.mark.unit
async def test_stub_llm_prompts_verification_before_unverified_cancel() -> None:
    app = _make_gateway_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        ev = await _send_text(client, "I want to cancel my appointment")
        text = "".join(p["text"] for name, p in ev if name == "token")
        assert "confirmation code" in text.lower()
        assert not [p for name, p in ev if name == "pending_action"]


@pytest.mark.unit
async def test_stub_llm_typed_yes_commits_and_qualified_yes_is_blocked_by_guard() -> None:
    app = _make_gateway_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})

        ev_avail = await _send_text(client, "I want to book a Follow-up Visit")
        slot = next(p for name, p in ev_avail if name == "slots")["slots"][0]
        await _send_text(client, f"I'd like to select {slot['display_label']}")
        ev_prop = await _send_text(client, "Jane Doe, 1990-05-15")
        assert [p for name, p in ev_prop if name == "pending_action"]

        # Qualified "yes, but..." MUST be blocked by real check_commit_allowed guard (never commits)
        ev_blocked = await _send_text(client, "Yes, but make it 3pm")
        blocked_done = [p for name, p in ev_blocked if name == "done"][-1]
        assert "outcome" not in blocked_done

        # Re-propose cleanly, then type explicit "Yes, book it" -> real commit_pending_action
        ev_prop2 = await _send_text(
            client, f"I'd like to select {slot['display_label']} for Jane Doe, 1990-05-15"
        )
        assert [p for name, p in ev_prop2 if name == "pending_action"]

        ev_typed_yes = await _send_text(client, "Yes, book it")
        done_payload = [p for name, p in ev_typed_yes if name == "done"][-1]
        assert done_payload["outcome"]["status"] == "succeeded"
        assert done_payload["outcome"]["action_type"] == PendingActionType.BOOK.value
        assert len(done_payload["outcome"]["confirmation_code"]) == 8


@pytest.mark.unit
async def test_stub_llm_ignores_unoffered_pasted_slot_id() -> None:
    app = _make_gateway_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        ev = await _send_text(
            client,
            "Book slot:v1:forged-unoffered-slot for Jane Doe, 1990-05-15",
        )
        text = "".join(p["text"] for name, p in ev if name == "token")
        assert "slot_id was not returned" not in text.lower()
        assert not [p for name, p in ev if name == "pending_action"]

    from conversation_gateway.stub_llm import _match_offered_slot

    offered = [{"slot_id": "slot:v1:offered-1", "slot_ref": "S1", "display_label": "9:00 AM MST"}]
    assert _match_offered_slot("pick slot:v1:offered-1", offered) == offered[0]
    assert _match_offered_slot("pick slot:v1:other", offered) is None


@pytest.mark.unit
async def test_typed_commit_unknown_outcome_preserves_cancel_action_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Typed commit returning status=unknown must report the true action_type (cancel, not book)."""
    clock = FixedClock(FROZEN_NOW)
    sched_settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("test-slot-key-123456"),
        appointment_token_hmac_key=SecretStr("test-appt-key-123456"),
        hash_hmac_key=SecretStr("test-hash-key-123456"),
        trust_local_gateway_headers=True,
        clinic_clock_override=FROZEN_NOW.isoformat(),
    )
    sched_container = build_in_memory_container(settings=sched_settings, clock=clock)
    sched_app = create_scheduling_app(sched_settings, container=sched_container)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=sched_app),
        base_url="http://scheduling-api.test",
    )
    api_client = SchedulingApiClient(
        base_url="http://scheduling-api.test",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
    )

    # Pre-book one appointment directly via API client so we can test typed cancel -> unknown
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date(),
    )
    booked = await api_client.book_appointment(
        BookAppointmentRequest(
            slot_id=avail.slots[0].slot_id,
            patient=PatientInput(
                name="Alex Rivera", dob=datetime(1988, 3, 12, tzinfo=DENVER).date()
            ),
        ),
        idempotency_key="seed-book-1",
        session_ref_hash="a" * 64,
    )
    appt_id = str(booked.appointment.id)
    code = booked.appointment.confirmation_code

    # Patch cancel_appointment to raise a transport error so commit_pending_action returns unknown
    async def _always_timeout(*_args: object, **_kwargs: object) -> object:
        raise SchedulingApiTransportError("simulated timeout after send")

    monkeypatch.setattr(api_client, "cancel_appointment", _always_timeout)

    def _tc(name: str, args: dict[str, Any], cid: str) -> LlmResponse:
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part(function_call=types.FunctionCall(id=cid, name=name, args=args))],
            ),
            partial=False,
            turn_complete=True,
        )

    def _txt(text: str) -> LlmResponse:
        return LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text=text)]),
            partial=False,
            turn_complete=True,
        )

    class _QueuedLlm(BaseLlm):
        model: str = "queued-scripted"
        _queue: list[LlmResponse] = PrivateAttr(default_factory=list)

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse]:
            del llm_request, stream
            yield self._queue.pop(0)

    scripted = _QueuedLlm()
    scripted._queue.extend(
        [
            _tc("verify_patient", {"confirmation_code": code}, "c1"),
            _tc("propose_cancellation", {"appointment_id": appt_id}, "c2"),
            _txt("Please confirm cancelling your appointment."),
        ]
    )

    gw_settings = GatewaySettings(
        app_env="local",
        llm_mode=LlmMode.LIVE,
        chat_access_mode="disabled",
        scheduling_api_url="http://scheduling-api.test",
        hash_hmac_key=SecretStr("test-hash-key-123456"),
        session_cookie_key=SecretStr("test-cookie-key-123456"),
        client_ip_mode=ClientIpMode.LOCAL_PEER,
        cors_allowed_origins=[ORIGIN],
        cookie_secure=False,
        clinic_clock_override=FROZEN_NOW.isoformat(),
        commit_grace_timeout_seconds=0.2,
        commit_reconcile_poll_seconds=0.05,
    )
    app = create_app(
        gw_settings,
        api_client=api_client,
        clock=clock,
        model=scripted,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        ev_prop = await _send_text(client, f"Please cancel my appointment {code}")
        pa_events = [p for name, p in ev_prop if name == "pending_action"]
        assert pa_events
        pending_action_id = pa_events[0]["pending_action_id"]

        scripted._queue.extend(
            [
                _tc("commit_pending_action", {"pending_action_id": pending_action_id}, "c3"),
                _txt(
                    "Your cancellation was submitted, but confirmation could not be verified yet."
                ),
            ]
        )

        ev_commit = await _send_text(client, "Yes, cancel it")
        done_payload = [p for name, p in ev_commit if name == "done"][-1]
        assert done_payload["outcome"]["status"] == "unknown"
        assert done_payload["outcome"]["action_type"] == PendingActionType.CANCEL.value


@pytest.mark.unit
async def test_stub_llm_more_times_pages_the_last_availability_search() -> None:
    """F-08: the widget's "More times" button sends "Show me more times". The offline stub must
    page the previous search with its next_cursor (as the real model does), not restart."""
    app = _make_gateway_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        sess = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert sess.status_code == 201

        first = await _send_text(client, "I want to book Lab Work")
        first_slots = [p for name, p in first if name == "slots"]
        assert first_slots
        assert first_slots[-1]["next_cursor"]
        first_ids = {s["slot_id"] for s in first_slots[-1]["slots"]}

        more = await _send_text(client, "Show me more times")
        more_slots = [p for name, p in more if name == "slots"]
        assert more_slots, f"Expected a second page of slots, got {more}"
        more_ids = {s["slot_id"] for s in more_slots[-1]["slots"]}
        assert more_ids
        assert more_ids.isdisjoint(first_ids)


@pytest.mark.unit
def test_stub_llm_more_times_only_pages_a_successful_search_with_a_cursor() -> None:
    """F-08 edge cases: no earlier search, a failed search, or a last page give no page args."""
    from conversation_gateway.stub_llm import _latest_availability_page

    def _req(*responses: dict[str, Any]) -> LlmRequest:
        contents: list[types.Content] = [
            types.Content(role="user", parts=[types.Part.from_text(text="Lab work please")])
        ]
        for idx, resp in enumerate(responses):
            call_id = f"c{idx}"
            contents.append(
                types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id=call_id,
                                name="find_available_slots",
                                args={"type_id": "lab-work"},
                            )
                        )
                    ],
                )
            )
            contents.append(
                types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                id=call_id, name="find_available_slots", response=resp
                            )
                        )
                    ],
                )
            )
        return LlmRequest(contents=contents)

    assert _latest_availability_page(_req()) is None
    assert (
        _latest_availability_page(_req({"status": "error", "code": "invalid_date_range"})) is None
    )
    assert _latest_availability_page(_req({"status": "ok", "next_cursor": None})) is None
    paged = _latest_availability_page(_req({"status": "ok", "next_cursor": "cur-1"}))
    assert paged == {"type_id": "lab-work", "cursor": "cur-1"}


@pytest.mark.unit
async def test_stub_llm_more_times_without_an_earlier_search_falls_back_to_greeting() -> None:
    app = _make_gateway_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        events = await _send_text(client, "Show me more times")
        assert not [p for name, p in events if name == "slots"]
        assert "scheduling assistant" in "".join(p["text"] for name, p in events if name == "token")
