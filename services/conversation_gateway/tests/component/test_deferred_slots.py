"""Component tests for deferred `slots` SSE emission and suppression on find+propose turns."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, time
from typing import Any

import httpx
import pytest
from google.adk.events import Event, EventActions
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import ConfigDict, SecretStr

from conversation_gateway.chat.service import TurnRequestContext
from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from conversation_gateway.http.dependencies import GatewayContainer
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_agent.state import get_offered_slot, store_verification_token
from riverbend_contracts import AppointmentTypeId, BookAppointmentRequest, PatientInput
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.config import SchedulingApiSettings

FROZEN_NOW = datetime(2026, 11, 29, 16, 0, 0, tzinfo=UTC)
ORIGIN = "https://chat.riverbend.example"
HASH_KEY = "test-shared-hmac-key"
COOKIE_KEY = "test-session-cookie-key"


def _parse_sse(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    event_name: str | None = None
    data_lines: list[str] = []
    for raw_line in body.splitlines():
        if raw_line == "":
            if event_name is not None:
                events.append((event_name, json.loads("\n".join(data_lines))))
            event_name = None
            data_lines = []
        elif raw_line.startswith("event:"):
            event_name = raw_line.removeprefix("event:").strip()
        elif raw_line.startswith("data:"):
            data_lines.append(raw_line.removeprefix("data:").strip())
    if event_name is not None and data_lines:
        events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def _make_scheduling_client(clock: FixedClock) -> SchedulingApiClient:
    api_settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("slot-secret"),
        appointment_token_hmac_key=SecretStr("appt-secret"),
        hash_hmac_key=SecretStr(HASH_KEY),
        trust_local_gateway_headers=True,
    )
    container = build_in_memory_container(settings=api_settings, clock=clock)
    scheduling_app = create_scheduling_app(api_settings, container=container)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=scheduling_app),
        base_url="http://scheduling.local",
    )
    return SchedulingApiClient(
        base_url="http://scheduling.local",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
    )


def _make_gateway_settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, object] = {
        "app_env": "local",
        "llm_mode": LlmMode.LIVE,
        "scheduling_api_url": "http://scheduling.local",
        "hash_hmac_key": HASH_KEY,
        "session_cookie_key": COOKIE_KEY,
        "client_ip_mode": ClientIpMode.LOCAL_PEER,
        "cors_allowed_origins": [ORIGIN],
        "chat_access_mode": "disabled",
        "cookie_secure": False,
        "turn_timeout_seconds": 30.0,
        "session_lock_ttl_seconds": 45.0,
    }
    defaults.update(overrides)
    return GatewaySettings(**defaults)  # type: ignore[arg-type]


async def _seed_verified_appointment(
    api_client: SchedulingApiClient,
    gw: GatewayContainer,
    session_id: str,
) -> tuple[str, str]:
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=date(2026, 11, 30),
        date_to=date(2026, 11, 30),
        preferred_time=time(8, 0),
    )
    booked = await api_client.book_appointment(
        BookAppointmentRequest(
            slot_id=avail.slots[0].slot_id,
            patient=PatientInput(name="Jane Doe", dob=date(1990, 5, 14)),
        ),
        idempotency_key=f"seed-{session_id}",
        session_ref_hash="a" * 64,
    )
    await gw.chat_service.ensure_adk_session(session_id)
    sess = await gw.session_service.get_session(
        app_name=gw.settings.adk_app_name,
        user_id=session_id,
        session_id=session_id,
    )
    assert sess is not None
    delta: dict[str, Any] = {}
    store_verification_token(
        delta,
        booked.appointment.id,
        booked.verification_token,
        booked.verification_token_expires_at,
    )
    await gw.session_service.append_event(
        sess,
        Event(invocation_id="seed-verif", author="user", actions=EventActions(state_delta=delta)),
    )
    return str(booked.appointment.id), booked.appointment.confirmation_code


class _FindAndProposeRescheduleLlm(BaseLlm):
    """Calls find_available_slots then propose_reschedule in one turn, or fails propose."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    appt_id: str
    fail_propose: bool = False
    step: int = 0
    found_slot_id: str = ""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        _ = stream
        self.step += 1
        if self.step == 1:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc-find",
                                name="find_available_slots",
                                args={
                                    "type_id": "follow-up",
                                    "date_from": "2026-11-30",
                                    "date_to": "2026-11-30",
                                    "preferred_time": "09:00",
                                    "for_appointment_id": self.appt_id,
                                },
                            )
                        )
                    ],
                ),
                partial=False,
                turn_complete=True,
            )
            return
        if self.step == 2:
            for content in llm_request.contents:
                for part in content.parts or []:
                    if (
                        part.function_response is not None
                        and part.function_response.name == "find_available_slots"
                        and isinstance(part.function_response.response, dict)
                    ):
                        slots = part.function_response.response.get("slots") or []
                        if slots:
                            self.found_slot_id = str(slots[0]["slot_ref"])
            slot_arg = "S999" if self.fail_propose else self.found_slot_id
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc-propose",
                                name="propose_reschedule",
                                args={"appointment_id": self.appt_id, "slot_ref": slot_arg},
                            )
                        )
                    ],
                ),
                partial=False,
                turn_complete=True,
            )
            return
        reply = (
            "That slot could not be proposed. Please choose another available time below."
            if self.fail_propose
            else "I have prepared your reschedule to Monday, November 30, 2026, at 9:00 AM MST."
        )
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text=reply)]),
            partial=False,
            turn_complete=True,
        )


class _FindThenFailLlm(BaseLlm):
    """Calls find_available_slots then times out or raises on the follow-up model step."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    mode: str
    step: int = 0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        _ = (llm_request, stream)
        self.step += 1
        if self.step == 1:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc-find",
                                name="find_available_slots",
                                args={
                                    "type_id": "follow-up",
                                    "date_from": "2026-11-30",
                                    "date_to": "2026-11-30",
                                },
                            )
                        )
                    ],
                ),
                partial=False,
                turn_complete=True,
            )
            return
        if self.mode == "timeout":
            await asyncio.sleep(2.0)
        elif self.mode == "error":
            raise RuntimeError("follow-up model outage")


@pytest.mark.unit
async def test_browse_turn_emits_slots_after_tokens_and_before_done() -> None:
    """In a browse turn, `slots` arrives after `token` events and before `done`."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    app = create_app(
        _make_gateway_settings(llm_mode=LlmMode.STUB),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "What follow-up slots are available?"},
        )
        assert resp.status_code == 200
        events = _parse_sse(resp.text)
        names = [name for name, _ in events]
        assert "slots" in names
        assert "token" in names
        assert "pending_action" not in names
        last_token_idx = max(i for i, n in enumerate(names) if n == "token")
        slots_idx = names.index("slots")
        done_idx = names.index("done")
        assert last_token_idx < slots_idx < done_idx


@pytest.mark.unit
async def test_find_and_propose_turn_suppresses_slots_and_emits_pending_action() -> None:
    """A find+propose turn emits pending_action with zero slots and keeps offered_slot_ids."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    # Placeholder model replaced after seeding appointment id
    llm = _FindAndProposeRescheduleLlm(model="find-propose", appt_id="placeholder")
    app = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=llm,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container
    appt_id, _ = await _seed_verified_appointment(api_client, gw, "fp-sess")
    llm.appt_id = appt_id

    lease = await gw.chat_service.acquire_turn_lease("fp-sess")
    frames = [
        frame
        async for frame in gw.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id="fp-sess", session_ref_hash="a" * 64, client_ip_hash="b" * 64
            ),
            user_text="Reschedule to 9 AM the same day",
            lease=lease,
        )
    ]
    events = _parse_sse("".join(frames))
    names = [name for name, _ in events]
    assert "slots" not in names
    assert names.count("pending_action") == 1
    assert names.index("token") < names.index("pending_action") < names.index("done")

    # Invariant 3: offered_slot_ids registration is unchanged and slot_ref resolves to signed id
    from riverbend_agent.state import resolve_slot_ref

    sess = await gw.session_service.get_session(
        app_name=gw.settings.adk_app_name, user_id="fp-sess", session_id="fp-sess"
    )
    assert sess is not None
    resolved = resolve_slot_ref(sess.state, llm.found_slot_id)
    assert resolved is not None
    assert get_offered_slot(sess.state, resolved.slot_id) is not None


@pytest.mark.unit
async def test_failed_propose_keeps_deferred_slot_cards() -> None:
    """When propose_* returns an error, held slots still appear after text and before done."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    llm = _FindAndProposeRescheduleLlm(
        model="find-failed-propose", appt_id="placeholder", fail_propose=True
    )
    app = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=llm,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container
    appt_id, _ = await _seed_verified_appointment(api_client, gw, "fail-prop-sess")
    llm.appt_id = appt_id

    lease = await gw.chat_service.acquire_turn_lease("fail-prop-sess")
    frames = [
        frame
        async for frame in gw.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id="fail-prop-sess", session_ref_hash="a" * 64, client_ip_hash="b" * 64
            ),
            user_text="Reschedule to 9 AM the same day",
            lease=lease,
        )
    ]
    events = _parse_sse("".join(frames))
    names = [name for name, _ in events]
    assert "pending_action" not in names
    assert names.count("slots") == 1
    assert names.index("token") < names.index("slots") < names.index("done")


@pytest.mark.unit
async def test_timeout_cancel_and_degraded_error_after_find_drop_held_slots() -> None:
    """When a turn times out, cancels, or degrades after find_available_slots, slots are dropped."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)

    # 1. Timeout after find -> no slots emitted
    app_to = create_app(
        _make_gateway_settings(turn_timeout_seconds=0.15),
        api_client=api_client,
        clock=clock,
        model=_FindThenFailLlm(model="find-to", mode="timeout"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_to),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Show slots"},
        )
        events = _parse_sse(resp.text)
        assert not any(n == "slots" for n, _ in events)
        assert any(n == "error" and d.get("code") == "turn_timeout" for n, d in events)

    # 2. Degraded error after find -> no slots emitted
    app_err = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=_FindThenFailLlm(model="find-err", mode="error"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_err),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Show slots"},
        )
        events = _parse_sse(resp.text)
        assert not any(n == "slots" for n, _ in events)
        assert any(n == "done" and d.get("degraded") is True for n, d in events)

    # 3. CancelledError after find -> no slots emitted
    app_cancel = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=_FindThenFailLlm(model="unused", mode="error"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app_cancel.state.container

    async def _find_then_cancel(*_args: object, **_kwargs: object) -> AsyncGenerator[Event]:
        yield Event(
            invocation_id="inv-slots-cancel",
            author="user",
            partial=False,
            content=types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id="fc-1",
                            name="find_available_slots",
                            response={
                                "status": "ok",
                                "type_id": "follow-up",
                                "time_zone": "America/Denver",
                                "days": [],
                                "slots": ["not-a-dict", {"slot_id": "slot:v1:test"}],
                                "next_cursor": None,
                            },
                        )
                    )
                ],
            ),
        )
        raise asyncio.CancelledError

    gw.chat_service._runner.run_async = _find_then_cancel
    await gw.chat_service.ensure_adk_session("cancel-slots-sess")
    lease = await gw.chat_service.acquire_turn_lease("cancel-slots-sess")
    collected: list[str] = []

    async def _drain() -> None:
        async for frame in gw.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id="cancel-slots-sess",
                session_ref_hash="a" * 64,
                client_ip_hash="b" * 64,
            ),
            user_text="Show slots",
            lease=lease,
        ):
            collected.append(frame)

    with pytest.raises(asyncio.CancelledError):
        await _drain()
    assert not any(n == "slots" for n, _ in _parse_sse("".join(collected)))
