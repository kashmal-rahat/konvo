"""Component tests for button Confirm turn-binding and stale pending-action clearing (C3)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from google.adk.events import Event, EventActions
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import ConfigDict, PrivateAttr, SecretStr

from conversation_gateway.chat.service import TurnRequestContext
from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.pending import PendingAction, PendingActionSealer, create_book_pending_action
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_agent.state import get_pending_action, increment_turn_count, set_pending_action
from riverbend_contracts import AppointmentTypeId
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.config import SchedulingApiSettings

FROZEN_NOW = datetime(2026, 12, 1, 16, 0, 0, tzinfo=UTC)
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


def _make_scheduling_client(clock: FixedClock) -> tuple[SchedulingApiClient, Any]:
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
    api_client = SchedulingApiClient(
        base_url="http://scheduling.local",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
    )
    return api_client, container


def _make_gateway_settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, object] = {
        "app_env": "local",
        "llm_mode": LlmMode.STUB,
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


async def _send_text(client: httpx.AsyncClient, text: str) -> list[tuple[str, dict[str, Any]]]:
    resp = await client.post(
        "/v1/chat/sessions/current/messages",
        headers={"Origin": ORIGIN},
        json={"text": text},
    )
    assert resp.status_code == 200
    return _parse_sse(resp.text)


async def _send_button(
    client: httpx.AsyncClient, event: str, pending_action_id: str
) -> list[tuple[str, dict[str, Any]]]:
    resp = await client.post(
        "/v1/chat/sessions/current/messages",
        headers={"Origin": ORIGIN},
        json={"event": event, "pending_action_id": pending_action_id},
    )
    assert resp.status_code == 200
    return _parse_sse(resp.text)


@pytest.mark.unit
async def test_side_question_clears_stale_proposal_and_blocks_old_button_confirm() -> None:
    """Proposal -> side question ('is parking free?') clears pending & rejects old Confirm."""
    clock = FixedClock(FROZEN_NOW)
    api_client, sched_container = _make_scheduling_client(clock)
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
        ev_avail = await _send_text(client, "Book a Follow-up Visit")
        slot = next(p for name, p in ev_avail if name == "slots")["slots"][0]
        await _send_text(client, f"I'd like to select {slot['display_label']}")
        ev_prop = await _send_text(client, "Jane Doe, 1990-05-15")
        pa = next(p for name, p in ev_prop if name == "pending_action")
        old_id = pa["pending_action_id"]
        assert [p for name, p in ev_prop if name == "done"][-1]["pending_active"] is True

        # Unrelated typed side question -> clears stale pending_action at turn end
        ev_side = await _send_text(client, "Is parking free?")
        assert [p for name, p in ev_side if name == "done"][-1]["pending_active"] is False

        # /history must not return the cleared pending action
        hist = await client.get("/v1/chat/sessions/current/history")
        assert hist.status_code == 200
        assert hist.json()["pending_action"] is None

        # Clicking the old Confirm button is rejected with ZERO API writes
        ev_btn = await _send_button(client, "confirm", old_id)
        done = [p for name, p in ev_btn if name == "done"][-1]
        assert done["outcome"]["status"] == "failed"
        assert done["pending_active"] is False
        assert len(sched_container.repo._appointments) == 0


@pytest.mark.unit
async def test_repropose_on_old_slot_replaces_pending_and_rejects_old_id() -> None:
    """Proposal -> selecting another slot and re-proposing keeps PA2 and rejects PA1."""
    clock = FixedClock(FROZEN_NOW)
    api_client, sched_container = _make_scheduling_client(clock)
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
        ev_avail = await _send_text(client, "Book a Follow-up Visit")
        slots = next(p for name, p in ev_avail if name == "slots")["slots"]
        slot1, slot2 = slots[0], slots[1]

        ev_p1 = await _send_text(
            client, f"I'd like to select {slot1['display_label']} for Jane Doe, 1990-05-15"
        )
        pa1_id = next(p for name, p in ev_p1 if name == "pending_action")["pending_action_id"]

        # Click second slot & re-propose in one turn -> PA2 replaces PA1
        ev_p2 = await _send_text(
            client, f"I'd like to select {slot2['display_label']} for Jane Doe, 1990-05-15"
        )
        pa2_id = next(p for name, p in ev_p2 if name == "pending_action")["pending_action_id"]
        assert pa2_id != pa1_id

        # Old PA1 button confirm is rejected without writing; PA2 stays active
        ev_old = await _send_button(client, "confirm", pa1_id)
        done_old = [p for name, p in ev_old if name == "done"][-1]
        assert done_old["outcome"]["status"] == "failed"
        assert done_old["pending_active"] is True
        assert len(sched_container.repo._appointments) == 0

        # New PA2 button confirm succeeds (zero LLM calls, zero functionCall events)
        ev_new = await _send_button(client, "confirm", pa2_id)
        done_new = [p for name, p in ev_new if name == "done"][-1]
        assert done_new["outcome"]["status"] == "succeeded"
        assert done_new["pending_active"] is False
        assert len(sched_container.repo._appointments) == 1


@pytest.mark.unit
async def test_qualified_yes_clears_pending_and_blocks_button_confirm() -> None:
    """Proposal -> 'Yes, but make it 3pm' clears pending and rejects subsequent button confirm."""
    clock = FixedClock(FROZEN_NOW)
    api_client, sched_container = _make_scheduling_client(clock)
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
        ev_avail = await _send_text(client, "Book a Follow-up Visit")
        slot = next(p for name, p in ev_avail if name == "slots")["slots"][0]
        ev_prop = await _send_text(
            client, f"I'd like to select {slot['display_label']} for Jane Doe, 1990-05-15"
        )
        pa_id = next(p for name, p in ev_prop if name == "pending_action")["pending_action_id"]

        ev_qual = await _send_text(client, "Yes, but make it 3pm")
        assert [p for name, p in ev_qual if name == "done"][-1]["pending_active"] is False
        ev_btn = await _send_button(client, "confirm", pa_id)
        done_btn = [p for name, p in ev_btn if name == "done"][-1]
        assert done_btn["outcome"]["status"] == "failed"
        assert done_btn["pending_active"] is False
        assert len(sched_container.repo._appointments) == 0


class _FailAfterStartLlm(BaseLlm):
    """Times out, raises RuntimeError, or records prompt text to inspect InstructionProvider."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    mode: str
    _seen_instructions: list[str] = PrivateAttr(default_factory=list)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        _ = stream
        if llm_request.config and llm_request.config.system_instruction:
            self._seen_instructions.append(str(llm_request.config.system_instruction))
        if self.mode == "timeout":
            await asyncio.sleep(2.0)
        elif self.mode == "error":
            raise RuntimeError("upstream outage")
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text="Parking is free.")],
            ),
            partial=False,
            turn_complete=True,
        )


@pytest.mark.unit
async def test_timeout_cancel_and_degraded_clear_prior_stale_proposal() -> None:
    """Timeout, cancel, and degraded error on a later typed turn still clear a prior proposal."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]
    sealer = PendingActionSealer(HASH_KEY)

    def _make_pending() -> PendingAction:
        return create_book_pending_action(
            slot_id=slot.slot_id,
            type_id=slot.type_id,
            type_name="Follow-up Visit",
            starts_at=slot.starts_at,
            ends_at=slot.ends_at,
            display_time=slot.display_label,
            patient_name="Pat Stale",
            patient_dob=datetime(1990, 5, 14, tzinfo=UTC).date(),
            sealer=sealer,
            now=clock.now(),
            proposed_at_turn=1,
        )

    for mode in ("timeout", "error"):
        app = create_app(
            _make_gateway_settings(
                llm_mode=LlmMode.LIVE,
                turn_timeout_seconds=0.15 if mode == "timeout" else 30.0,
            ),
            api_client=api_client,
            clock=clock,
            model=_FailAfterStartLlm(model=f"m-{mode}", mode=mode),
            classifier=NoopSafetyClassifier(),
            model_armor=NoopModelArmorScreener(),
        )
        gw = app.state.container
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
        ) as client:
            await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
            sid = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
            assert sid is not None
            sess = await gw.session_service.get_session(
                app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
            )
            assert sess is not None
            delta: dict[str, Any] = {}
            increment_turn_count(delta)
            set_pending_action(delta, _make_pending())
            await gw.session_service.append_event(
                sess,
                Event(
                    invocation_id=f"seed-{mode}",
                    author="riverbend_scheduling_assistant",
                    actions=EventActions(state_delta=delta),
                ),
            )

            ev_fail = await _send_text(client, "Is parking free?")
            assert [p for name, p in ev_fail if name == "done"][-1]["pending_active"] is False
            after = await gw.session_service.get_session(
                app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
            )
            assert after is not None
            assert get_pending_action(after.state) is None

    # CancelledError on a later typed turn also clears the prior stale proposal
    app_cancel = create_app(
        _make_gateway_settings(llm_mode=LlmMode.LIVE),
        api_client=api_client,
        clock=clock,
        model=_FailAfterStartLlm(model="m-cancel", mode="ok"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw_c = app_cancel.state.container
    await gw_c.chat_service.ensure_adk_session("cancel-stale-sess")
    sess_c = await gw_c.session_service.get_session(
        app_name=gw_c.settings.adk_app_name,
        user_id="cancel-stale-sess",
        session_id="cancel-stale-sess",
    )
    assert sess_c is not None
    delta_c: dict[str, Any] = {}
    increment_turn_count(delta_c)
    set_pending_action(delta_c, _make_pending())
    await gw_c.session_service.append_event(
        sess_c,
        Event(
            invocation_id="seed-cancel",
            author="riverbend_scheduling_assistant",
            actions=EventActions(state_delta=delta_c),
        ),
    )

    async def _increment_then_cancel(*_args: object, **_kwargs: object) -> AsyncGenerator[Event]:
        s = await gw_c.session_service.get_session(
            app_name=gw_c.settings.adk_app_name,
            user_id="cancel-stale-sess",
            session_id="cancel-stale-sess",
        )
        assert s is not None
        d: dict[str, Any] = dict(s.state)
        increment_turn_count(d)
        await gw_c.session_service.append_event(
            s,
            Event(
                invocation_id="turn2-cancel",
                author="user",
                actions=EventActions(state_delta={"turn_count": d["turn_count"]}),
            ),
        )
        if len(_args) < 0:  # pragma: no cover
            yield Event(invocation_id="never", author="model")
        raise asyncio.CancelledError

    gw_c.chat_service._runner.run_async = _increment_then_cancel
    lease_c = await gw_c.chat_service.acquire_turn_lease("cancel-stale-sess")

    async def _drain() -> None:
        async for _ in gw_c.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id="cancel-stale-sess",
                session_ref_hash="a" * 64,
                client_ip_hash="b" * 64,
            ),
            user_text="Is parking free?",
            lease=lease_c,
        ):
            pass

    with pytest.raises(asyncio.CancelledError):
        await _drain()
    after_c = await gw_c.session_service.get_session(
        app_name=gw_c.settings.adk_app_name,
        user_id="cancel-stale-sess",
        session_id="cancel-stale-sess",
    )
    assert after_c is not None
    assert get_pending_action(after_c.state) is None


@pytest.mark.unit
async def test_instruction_provider_stops_injecting_cleared_pending_action() -> None:
    """After a side question clears PA1, the next turn sees active_pending_action: none."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]
    sealer = PendingActionSealer(HASH_KEY)
    pending = create_book_pending_action(
        slot_id=slot.slot_id,
        type_id=slot.type_id,
        type_name="Follow-up Visit",
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
        display_time=slot.display_label,
        patient_name="Pat Prompt",
        patient_dob=datetime(1990, 5, 14, tzinfo=UTC).date(),
        sealer=sealer,
        now=clock.now(),
        proposed_at_turn=1,
    )
    spy = _FailAfterStartLlm(model="spy-inst", mode="ok")
    app = create_app(
        _make_gateway_settings(llm_mode=LlmMode.LIVE),
        api_client=api_client,
        clock=clock,
        model=spy,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        sid = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
        assert sid is not None
        sess = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
        )
        assert sess is not None
        delta: dict[str, Any] = {}
        increment_turn_count(delta)
        set_pending_action(delta, pending)
        await gw.session_service.append_event(
            sess,
            Event(
                invocation_id="seed-inst",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta),
            ),
        )

        # Turn 2 (side question) clears the stale proposal at end of turn
        await _send_text(client, "Is parking free?")
        # Turn 3 must see active_pending_action: none in its system instruction
        await _send_text(client, "What are your hours?")
        assert len(spy._seen_instructions) == 2
        assert "active_pending_action: none" in spy._seen_instructions[1]
        assert pending.pending_action_id not in spy._seen_instructions[1]


@pytest.mark.unit
async def test_immediate_button_confirm_and_typed_yes_still_commit() -> None:
    """Regressions: button Confirm (0 LLM calls, 0 functionCall) and immediate typed yes."""
    clock = FixedClock(FROZEN_NOW)
    api_client, sched_container = _make_scheduling_client(clock)
    app = create_app(
        _make_gateway_settings(llm_mode=LlmMode.STUB),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        # 1) Immediate button Confirm right after proposal
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        sid = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
        assert sid is not None
        ev_avail = await _send_text(client, "Book a Follow-up Visit")
        slots = next(p for name, p in ev_avail if name == "slots")["slots"]
        ev_prop = await _send_text(
            client, f"I'd like to select {slots[0]['display_label']} for Jane Doe, 1990-05-15"
        )
        pa_id = next(p for name, p in ev_prop if name == "pending_action")["pending_action_id"]

        sess_before = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
        )
        assert sess_before is not None
        events_before = len(sess_before.events)

        # Replace runner with a guard that fails if any LLM turn is invoked during button confirm
        async def _forbid_runner(*_args: object, **_kwargs: object) -> AsyncGenerator[Event]:
            if len(_args) < 0:  # pragma: no cover
                yield Event(invocation_id="never", author="model")
            raise AssertionError("Button confirm must never invoke the LLM runner")

        original_run_async = gw.chat_service._runner.run_async
        gw.chat_service._runner.run_async = _forbid_runner
        try:
            ev_btn = await _send_button(client, "confirm", pa_id)
        finally:
            gw.chat_service._runner.run_async = original_run_async

        assert [p for name, p in ev_btn if name == "done"][-1]["outcome"]["status"] == "succeeded"
        assert len(sched_container.repo._appointments) == 1

        sess_after = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
        )
        assert sess_after is not None
        new_events = sess_after.events[events_before:]
        assert len(new_events) == 2
        for ev in new_events:
            assert ev.content is not None
            for part in ev.content.parts or []:
                assert part.function_call is None
                assert part.function_response is None

        # 2) Typed "yes" on the immediately following turn still commits
        ev_prop2 = await _send_text(
            client, f"I'd like to select {slots[1]['display_label']} for John Smith, 1985-03-20"
        )
        assert any(name == "pending_action" for name, _ in ev_prop2)
        ev_yes = await _send_text(client, "Yes, please confirm")
        assert [p for name, p in ev_yes if name == "done"][-1]["outcome"]["status"] == "succeeded"
        assert len(sched_container.repo._appointments) == 2


class _ProposeThenFailLlm(BaseLlm):
    """Calls propose_booking on step 1, then times out or raises on the follow-up narration step."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    mode: str
    slot_id: str
    _calls: int = PrivateAttr(default=0)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        _ = llm_request, stream
        self._calls += 1
        if self._calls == 1:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc-prop-1",
                                name="propose_booking",
                                args={
                                    "slot_ref": self.slot_id,
                                    "patient_name": "Pat Current",
                                    "patient_dob": "1990-05-14",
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
            # Stall far past the turn budget; the hard turn timeout cancels this sleep.
            await asyncio.sleep(30.0)
        raise RuntimeError("narration failed after proposal")


@pytest.mark.unit
async def test_timeout_or_error_clears_proposal_the_patient_never_saw() -> None:
    """F-01: if narration times out or errors after propose_*, the readback card was never shown,
    so the proposal must not stay armed for a later "okay" or a Confirm button."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]

    for mode in ("timeout", "error"):
        app = create_app(
            _make_gateway_settings(
                llm_mode=LlmMode.LIVE,
                # Generous budget: the proposal step (screening, model call 1, propose_booking
                # sealing + session write) must finish before the timeout, even on slow CI
                # runners under coverage. 0.2 s raced and failed there; the stall above then
                # deterministically triggers the timeout path. Stays below the 8 s first-token
                # timeout so the turn timeout, not model failover, is what fires.
                turn_timeout_seconds=2.0 if mode == "timeout" else 30.0,
            ),
            api_client=api_client,
            clock=clock,
            model=_ProposeThenFailLlm(model=f"m-prop-{mode}", mode=mode, slot_id=slot.slot_id),
            classifier=NoopSafetyClassifier(),
            model_armor=NoopModelArmorScreener(),
        )
        gw = app.state.container
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
        ) as client:
            await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
            sid = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
            assert sid is not None
            sess = await gw.session_service.get_session(
                app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
            )
            assert sess is not None
            # Seed the offered slot so propose_booking passes check_slot_offered
            from riverbend_agent.state import record_offered_slots

            delta: dict[str, Any] = {}
            record_offered_slots(delta, [slot])
            await gw.session_service.append_event(
                sess,
                Event(
                    invocation_id=f"seed-slot-{mode}",
                    author="riverbend_scheduling_assistant",
                    actions=EventActions(state_delta=delta),
                ),
            )

            ev_same = await _send_text(client, "Book that slot for Pat Current, 1990-05-14")
            names = [name for name, _ in ev_same]
            # The turn failed: no readback card was sent, and none may stay armed.
            assert "pending_action" not in names
            assert [p for name, p in ev_same if name == "done"][-1]["pending_active"] is False
            after = await gw.session_service.get_session(
                app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
            )
            assert after is not None
            assert get_pending_action(after.state) is None
            history = (await client.get("/v1/chat/sessions/current/history")).json()
            assert history.get("pending_action") is None


@pytest.mark.unit
async def test_defense_in_depth_stale_button_confirm_and_clear_error_resilience() -> None:
    """Button confirm rejects stale state directly & _clear_stale_pending_action handles errors."""
    clock = FixedClock(FROZEN_NOW)
    api_client, sched_container = _make_scheduling_client(clock)
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]
    sealer = PendingActionSealer(HASH_KEY)
    pending = create_book_pending_action(
        slot_id=slot.slot_id,
        type_id=slot.type_id,
        type_name="Follow-up Visit",
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
        display_time=slot.display_label,
        patient_name="Pat Defense",
        patient_dob=datetime(1990, 5, 14, tzinfo=UTC).date(),
        sealer=sealer,
        now=clock.now(),
        proposed_at_turn=1,
    )
    app = create_app(
        _make_gateway_settings(llm_mode=LlmMode.STUB),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        sid = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
        assert sid is not None
        sess = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
        )
        assert sess is not None
        # Seed a stale state directly (proposed_at_turn=1, turn_count=2)
        delta: dict[str, Any] = {}
        increment_turn_count(delta)
        increment_turn_count(delta)
        set_pending_action(delta, pending)
        await gw.session_service.append_event(
            sess,
            Event(
                invocation_id="seed-stale-direct",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta),
            ),
        )
        ev_btn = await _send_button(client, "confirm", pending.pending_action_id)
        done = [p for name, p in ev_btn if name == "done"][-1]
        assert done["outcome"]["status"] == "failed"
        assert done["outcome"]["code"] == "pending_action_expired"
        assert done["pending_active"] is False
        assert len(sched_container.repo._appointments) == 0

        # Non-matching decline when no pending action exists -> pending_active is False
        ev_dec = await _send_button(client, "decline", "nonexistent-id")
        assert [p for name, p in ev_dec if name == "done"][-1]["pending_active"] is False

        after = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
        )
        assert after is not None
        assert get_pending_action(after.state) is None

    # Missing session on stream_button_turn -> pending_active is False
    lease_missing = await gw.chat_service.acquire_turn_lease("missing-session-id")
    from riverbend_contracts import ChatActionEventInput, ChatActionEventType

    missing_chunks = [
        chunk
        async for chunk in gw.chat_service.stream_button_turn(
            ctx=TurnRequestContext(
                session_id="missing-session-id",
                session_ref_hash="a" * 64,
                client_ip_hash="b" * 64,
            ),
            action=ChatActionEventInput(
                event=ChatActionEventType.CONFIRM,
                pending_action_id="pa-missing",
            ),
            lease=lease_missing,
        )
    ]
    missing_events = _parse_sse("".join(missing_chunks))
    assert [p for name, p in missing_events if name == "done"][-1]["pending_active"] is False

    # Missing session on _is_pending_action_active -> False
    assert await gw.chat_service._is_pending_action_active("missing-session-id") is False

    # Best-effort helpers tolerate session-service failures without crashing a turn
    original_get = gw.session_service.get_session

    async def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("transient db error")

    gw.session_service.get_session = _boom
    try:
        await gw.chat_service._clear_stale_pending_action("any-session")
        assert await gw.chat_service._is_pending_action_active("any-session") is False
    finally:
        gw.session_service.get_session = original_get
