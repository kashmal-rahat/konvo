"""Component tests for conversation-gateway: sessions, SSE, button commits, shielding, PII."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import ConfigDict, SecretStr

from conversation_gateway.config import GatewaySettings
from conversation_gateway.http.app import create_app
from conversation_gateway.observability.telemetry import AllowListSpanExporter
from conversation_gateway.persistence.session_lock import InMemorySessionLockStore
from conversation_gateway.security.recaptcha import RecaptchaResult
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.pending import PendingActionSealer, create_book_pending_action
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_agent.state import get_last_action_outcome, get_pending_action, set_pending_action
from riverbend_contracts import AppointmentTypeId, ErrorCode
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.config import SchedulingApiSettings

FROZEN_NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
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
    transport = httpx.ASGITransport(app=scheduling_app)
    http_client = httpx.AsyncClient(transport=transport, base_url="http://scheduling.local")
    api_client = SchedulingApiClient(
        base_url="http://scheduling.local",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
        timeout_seconds=3.0,
    )
    return api_client, container


def _make_gateway_settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, object] = {
        "app_env": "local",
        "llm_mode": "stub",
        "scheduling_api_url": "http://scheduling.local",
        "hash_hmac_key": HASH_KEY,
        "session_cookie_key": COOKIE_KEY,
        "client_ip_mode": "direct_cloud_run",
        "cors_allowed_origins": [ORIGIN],
        "turn_timeout_seconds": 30.0,
        "session_lock_ttl_seconds": 45.0,
    }
    defaults.update(overrides)
    return GatewaySettings(**defaults)  # type: ignore[arg-type]


class _CountingSpyLlm(BaseLlm):
    """Test LLM that counts every call and yields a fixed text reply."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    call_count: int = 0
    reply_text: str = "Hello from spy LLM."
    delay_seconds: float = 0.0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        self.call_count += 1
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text=self.reply_text)]),
            partial=False,
            turn_complete=True,
        )


class _FailingLlm(BaseLlm):
    """Test LLM that always raises to trigger degraded mode."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        if llm_request.model == "__never__":  # pragma: no cover
            yield LlmResponse()
        raise RuntimeError("upstream model outage")


class _CommitToolScriptedLlm(BaseLlm):
    """Scripted LLM that calls commit_pending_action with a given pending_action_id."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    pending_action_id: str

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        has_tool_resp = any(
            part.function_response is not None
            for content in llm_request.contents
            for part in (content.parts or [])
        )
        if not has_tool_resp:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc-commit",
                                name="commit_pending_action",
                                args={"pending_action_id": self.pending_action_id},
                            )
                        )
                    ],
                ),
                partial=False,
                turn_complete=True,
            )
            return
        yield LlmResponse(
            content=types.Content(
                role="model", parts=[types.Part.from_text(text="Confirmed your booking.")]
            ),
            partial=False,
            turn_complete=True,
        )


@pytest.mark.unit
async def test_session_lifecycle_idle_timeout_end_and_masked_history() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    spy_llm = _CountingSpyLlm(
        model="spy",
        reply_text="Your confirmation code is 7KQ4-M2XD and your DOB 1985-04-12 is noted.",
    )
    app = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=spy_llm,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        create_resp = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert create_resp.status_code == 201
        assert create_resp.json() == {"session_active": True, "idle_timeout_seconds": 900}
        set_cookie = create_resp.headers["set-cookie"]
        assert "__Host-riverbend_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "Secure" in set_cookie
        assert "SameSite=lax" in set_cookie.lower() or "samesite=lax" in set_cookie.lower()
        assert "Max-Age" not in set_cookie
        assert "Expires" not in set_cookie

        msg_resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "My DOB is 1985-04-12, code 7KQ4-M2XD."},
        )
        assert msg_resp.status_code == 200
        sse = _parse_sse(msg_resp.text)
        assert any(name == "done" for name, _ in sse)

        hist_resp = await client.get("/v1/chat/sessions/current/history")
        assert hist_resp.status_code == 200
        hist_json = hist_resp.json()
        assert len(hist_json["messages"]) == 2
        for msg in hist_json["messages"]:
            assert "1985-04-12" not in msg["text"]
            assert "7KQ4-M2XD" not in msg["text"]
            assert "****-M2XD" in msg["text"]

        # Advance 15 minutes -> idle expired; cannot read /history or send messages
        clock.advance(timedelta(minutes=15))
        expired_hist = await client.get("/v1/chat/sessions/current/history")
        assert expired_hist.status_code == 401
        assert expired_hist.json()["code"] == ErrorCode.SESSION_EXPIRED.value

        expired_msg = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Hello?"},
        )
        assert expired_msg.status_code == 401
        assert expired_msg.json()["code"] == ErrorCode.SESSION_EXPIRED.value

        # New session -> explicit :end immediately invalidates
        r2 = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert r2.status_code == 201
        end_resp = await client.post("/v1/chat/sessions/current:end", headers={"Origin": ORIGIN})
        assert end_resp.status_code == 200
        assert end_resp.json()["session_active"] is False

        # Replay cookie after :end -> rejected
        after_end = await client.get("/v1/chat/sessions/current/history")
        assert after_end.status_code == 401


@pytest.mark.unit
async def test_direct_button_confirm_and_decline_zero_llm_zero_function_call() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, sched_container = _make_scheduling_client(clock)
    spy_llm = _CountingSpyLlm(model="spy")
    app = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=spy_llm,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container
    sealer = PendingActionSealer(HASH_KEY)

    # Get a real signed slot from scheduling-api
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        r = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert r.status_code == 201
        session_id = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
        assert session_id is not None

        # Seed a PendingAction into ADK session state as if propose_booking ran
        pending = create_book_pending_action(
            slot_id=slot.slot_id,
            type_id=slot.type_id,
            type_name="Follow-up Visit",
            starts_at=slot.starts_at,
            ends_at=slot.ends_at,
            display_time=slot.display_label,
            patient_name="Jane Doe",
            patient_dob=datetime(1985, 4, 12, tzinfo=UTC).date(),
            sealer=sealer,
            now=clock.now(),
            proposed_at_turn=1,
        )
        adk_session = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert adk_session is not None
        delta: dict[str, Any] = {}
        set_pending_action(delta, pending)
        from google.adk.events import Event, EventActions

        await gw.session_service.append_event(
            adk_session,
            Event(
                invocation_id="seed-propose",
                author="riverbend_scheduling_assistant",
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=f"Please confirm: {pending.readback}")],
                ),
                actions=EventActions(state_delta=delta),
            ),
        )

        # Click Confirm button -> ZERO LLM call, ZERO functionCall event!
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"event": "confirm", "pending_action_id": pending.pending_action_id},
        )
        assert resp.status_code == 200
        assert spy_llm.call_count == 0
        sse = _parse_sse(resp.text)
        tokens = "".join(data["text"] for name, data in sse if name == "token")
        assert "Booked:" in tokens
        assert "Confirmation code" in tokens
        done_payload = [data for name, data in sse if name == "done"][-1]
        assert done_payload["outcome"]["status"] == "succeeded"
        assert done_payload["outcome"]["confirmation_code"]

        # Verify session events have ZERO functionCall parts and state is updated
        updated_session = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert updated_session is not None
        assert get_pending_action(updated_session.state) is None
        outcome = get_last_action_outcome(updated_session.state)
        assert outcome is not None
        assert outcome.status == "succeeded"
        for ev in updated_session.events:
            if ev.content and ev.content.parts:
                for part in ev.content.parts:
                    assert part.function_call is None
                    assert part.function_response is None
        assert any(
            ev.author == "user"
            and ev.content
            and ev.content.parts
            and ev.content.parts[0].text == "[pressed Confirm]"
            for ev in updated_session.events
        )

        # Verify appointment actually exists in scheduling-api
        booked_code = done_payload["outcome"]["confirmation_code"]
        stored_appt = await sched_container.repo.find_by_confirmation_code(booked_code)
        assert stored_appt is not None

        # Now seed another pending action and click Decline
        slot2 = avail.slots[1]
        pending2 = create_book_pending_action(
            slot_id=slot2.slot_id,
            type_id=slot2.type_id,
            type_name="Follow-up Visit",
            starts_at=slot2.starts_at,
            ends_at=slot2.ends_at,
            display_time=slot2.display_label,
            patient_name="Jane Doe",
            patient_dob=datetime(1985, 4, 12, tzinfo=UTC).date(),
            sealer=sealer,
            now=clock.now(),
            proposed_at_turn=2,
        )
        delta2: dict[str, Any] = {}
        set_pending_action(delta2, pending2)
        await gw.session_service.append_event(
            updated_session,
            Event(
                invocation_id="seed-propose-2",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta2),
            ),
        )
        decline_resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"event": "decline", "pending_action_id": pending2.pending_action_id},
        )
        assert decline_resp.status_code == 200
        assert spy_llm.call_count == 0
        after_decline = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert after_decline is not None
        assert get_pending_action(after_decline.state) is None
        decline_outcome = get_last_action_outcome(after_decline.state)
        assert decline_outcome is not None
        assert decline_outcome.status == "declined"


@pytest.mark.unit
async def test_button_confirm_reconciles_409_idempotency_in_progress_within_grace_window() -> None:
    clock = FixedClock(FROZEN_NOW)
    real_client, _ = _make_scheduling_client(clock)
    avail = await real_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]

    # Wrap book_appointment so first call returns 409 idempotency_in_progress and second succeeds
    from riverbend_agent.client import SchedulingApiError
    from riverbend_contracts import AppointmentWithToken, BookAppointmentRequest

    attempts = 0
    original_book = real_client.book_appointment

    async def flaky_book(
        request: BookAppointmentRequest,
        *,
        idempotency_key: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AppointmentWithToken:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SchedulingApiError(
                status_code=409,
                code=ErrorCode.IDEMPOTENCY_IN_PROGRESS,
                detail="Request in progress.",
            )
        return await original_book(
            request,
            idempotency_key=idempotency_key,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )

    real_client.book_appointment = flaky_book  # type: ignore[method-assign]

    app = create_app(
        _make_gateway_settings(commit_reconcile_poll_seconds=0.02),
        api_client=real_client,
        clock=clock,
        model=_CountingSpyLlm(model="spy"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container
    sealer = PendingActionSealer(HASH_KEY)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        session_id = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
        assert session_id is not None

        pending = create_book_pending_action(
            slot_id=slot.slot_id,
            type_id=slot.type_id,
            type_name="Follow-up Visit",
            starts_at=slot.starts_at,
            ends_at=slot.ends_at,
            display_time=slot.display_label,
            patient_name="Alex Rivera",
            patient_dob=datetime(1990, 5, 10, tzinfo=UTC).date(),
            sealer=sealer,
            now=clock.now(),
            proposed_at_turn=1,
        )
        adk_session = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert adk_session is not None
        delta: dict[str, Any] = {}
        set_pending_action(delta, pending)
        from google.adk.events import Event, EventActions

        await gw.session_service.append_event(
            adk_session,
            Event(
                invocation_id="seed-p",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta),
            ),
        )

        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"event": "confirm", "pending_action_id": pending.pending_action_id},
        )
        assert resp.status_code == 200
        assert attempts == 2
        sse = _parse_sse(resp.text)
        done_payload = [data for name, data in sse if name == "done"][-1]
        assert done_payload["outcome"]["status"] == "succeeded"


@pytest.mark.unit
async def test_runner_turn_cancel_mid_commit_shields_and_persists_reconciled_state() -> None:
    """Prove M7 forward note: 30 s hard cancel mid-commit_pending_action still persists state."""
    clock = FixedClock(FROZEN_NOW)
    real_client, _ = _make_scheduling_client(clock)
    avail = await real_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]

    # Delay book_appointment past the turn timeout (0.15s) but well inside 5s commit grace window
    from riverbend_contracts import AppointmentWithToken, BookAppointmentRequest

    original_book = real_client.book_appointment

    async def slow_book(
        request: BookAppointmentRequest,
        *,
        idempotency_key: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AppointmentWithToken:
        await asyncio.sleep(0.25)
        return await original_book(
            request,
            idempotency_key=idempotency_key,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )

    real_client.book_appointment = slow_book  # type: ignore[method-assign]

    sealer = PendingActionSealer(HASH_KEY)
    pending = create_book_pending_action(
        slot_id=slot.slot_id,
        type_id=slot.type_id,
        type_name="Follow-up Visit",
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
        display_time=slot.display_label,
        patient_name="Samira Khan",
        patient_dob=datetime(1988, 7, 20, tzinfo=UTC).date(),
        sealer=sealer,
        now=clock.now(),
        proposed_at_turn=1,
    )

    scripted = _CommitToolScriptedLlm(model="scripted", pending_action_id=pending.pending_action_id)
    app = create_app(
        _make_gateway_settings(turn_timeout_seconds=0.15, commit_grace_timeout_seconds=2.0),
        api_client=real_client,
        clock=clock,
        model=scripted,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        session_id = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
        assert session_id is not None

        adk_session = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert adk_session is not None
        delta: dict[str, Any] = {"turn_count": 1}
        set_pending_action(delta, pending)
        from google.adk.events import Event, EventActions

        await gw.session_service.append_event(
            adk_session,
            Event(
                invocation_id="seed-turn-1",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta),
            ),
        )

        # User types "Yes, book it" -> turn cancels at 0.15s while commit finishes at 0.25s!
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Yes, book it"},
        )
        assert resp.status_code == 200
        sse = _parse_sse(resp.text)
        tokens = "".join(data["text"] for name, data in sse if name == "token")
        # Never claim failure when the shielded write succeeded!
        assert "failed" not in tokens.lower()
        assert "Booked" in tokens or "Confirmation code" in tokens

        # Verify ADK session state WAS persisted via append_event after cancellation!
        persisted = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert persisted is not None
        assert get_pending_action(persisted.state) is None
        outcome = get_last_action_outcome(persisted.state)
        assert outcome is not None
        assert outcome.status == "succeeded"


@pytest.mark.unit
async def test_hard_turn_timeout_releases_session_lease() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    lock_store = InMemorySessionLockStore()
    slow_llm = _CountingSpyLlm(model="slow", delay_seconds=1.0)
    app = create_app(
        _make_gateway_settings(turn_timeout_seconds=0.1, session_lock_ttl_seconds=45.0),
        api_client=api_client,
        clock=clock,
        model=slow_llm,
        lock_store=lock_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        session_id = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
        assert session_id is not None

        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Hi"},
        )
        assert resp.status_code == 200
        sse = _parse_sse(resp.text)
        assert any(name == "error" for name, _ in sse)
        # Lease must be released immediately after hard cancel (well before 45 s TTL)
        assert lock_store.active_lock_count() == 0


@pytest.mark.unit
async def test_degraded_mode_serves_static_faq_and_phone_banner() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    app = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=_FailingLlm(model="failing"),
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
            json={"text": "Where do I park?"},
        )
        assert resp.status_code == 200
        sse = _parse_sse(resp.text)
        tokens = "".join(data["text"] for name, data in sse if name == "token")
        assert "Lot B" in tokens
        assert "(303) 555-0142" in tokens
        done = [data for name, data in sse if name == "done"][-1]
        assert done.get("degraded") is True


@pytest.mark.unit
async def test_local_stub_llm_smoke_emits_slots_pending_and_emergency() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    app = create_app(
        _make_gateway_settings(llm_mode="stub"),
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

        # Availability query -> stub calls find_available_slots -> gateway emits slots SSE event
        r_slots = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "What follow-up slots are available?"},
        )
        assert r_slots.status_code == 200
        sse_slots = _parse_sse(r_slots.text)
        slot_events = [data for name, data in sse_slots if name == "slots"]
        assert len(slot_events) >= 1
        assert len(slot_events[0]["slots"]) >= 1

        # Emergency phrase still short-circuits via real before_agent_callback -> 911
        r_911 = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "I can't breathe right now"},
        )
        assert r_911.status_code == 200
        tokens_911 = "".join(
            data["text"] for name, data in _parse_sse(r_911.text) if name == "token"
        )
        assert "911" in tokens_911


@pytest.mark.unit
async def test_rate_limit_recaptcha_and_static_widget_serving(tmp_path: Path) -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    (tmp_path / "index.html").write_text("<!doctype html><html><body>Widget Demo</body></html>")
    (tmp_path / "widget.js").write_text("console.log('riverbend');")

    class _FakeRecaptcha:
        async def verify(self, token: str | None, *, expected_action: str) -> RecaptchaResult:
            if token == "good-token":
                return RecaptchaResult(allowed=True, score=0.9)
            return RecaptchaResult(allowed=False, score=0.1, reason="low_score")

    app = create_app(
        _make_gateway_settings(
            enable_recaptcha=True,
            recaptcha_site_key="test-site-key",
            rate_limit_sessions_per_minute=3,
            widget_dist_dir=str(tmp_path),
        ),
        api_client=api_client,
        clock=clock,
        model=_CountingSpyLlm(model="spy"),
        recaptcha_verifier=_FakeRecaptcha(),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        # Static widget serving with CSP header
        demo = await client.get("/")
        assert demo.status_code == 200
        assert "Widget Demo" in demo.text
        assert "Content-Security-Policy" in demo.headers
        assert "script-src 'self'" in demo.headers["Content-Security-Policy"]

        # reCAPTCHA blocks low score
        blocked = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN, "X-Recaptcha-Token": "bad-token"},
        )
        assert blocked.status_code == 403

        # Valid reCAPTCHA succeeds up to rate limit (2), then 429 rate_limited
        ok1 = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN, "X-Recaptcha-Token": "good-token"},
        )
        assert ok1.status_code == 201
        ok2 = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN, "X-Recaptcha-Token": "good-token"},
        )
        assert ok2.status_code == 201
        rl = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN, "X-Recaptcha-Token": "good-token"},
        )
        assert rl.status_code == 429
        assert rl.json()["code"] == ErrorCode.RATE_LIMITED.value
        assert "Retry-After" in rl.headers


@pytest.mark.unit
async def test_otel_spans_and_logs_contain_zero_pii_or_message_content(
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(AllowListSpanExporter(exporter)))

    app = create_app(
        _make_gateway_settings(),
        api_client=api_client,
        clock=clock,
        model=_CountingSpyLlm(model="spy", reply_text="Booked for Jane Doe, code 7KQ4-M2XD."),
        tracer_provider=provider,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "My name is Jane Doe, DOB 1985-04-12, code 7KQ4-M2XD"},
        )

    captured = capsys.readouterr()
    combined_logs = captured.out + captured.err
    assert "1985-04-12" not in combined_logs
    assert "7KQ4-M2XD" not in combined_logs
    assert "Jane Doe" not in combined_logs

    spans = exporter.get_finished_spans()
    assert len(spans) >= 1
    for span in spans:
        attrs_str = json.dumps(dict(span.attributes or {}), default=str)
        assert "1985-04-12" not in attrs_str
        assert "7KQ4-M2XD" not in attrs_str
        assert "Jane Doe" not in attrs_str
        assert "gen_ai.prompt" not in attrs_str
        assert "gen_ai.completion" not in attrs_str
