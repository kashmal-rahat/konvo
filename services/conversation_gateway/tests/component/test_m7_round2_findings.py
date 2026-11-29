"""End-to-end tests for M7 round-2 review findings (Major A, Minor 1, Minor 2)."""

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
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import ConfigDict, SecretStr

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.pending import PendingActionSealer, create_book_pending_action
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_agent.state import increment_turn_count, set_pending_action
from riverbend_contracts import AppointmentTypeId, AppointmentWithToken, BookAppointmentRequest
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.config import SchedulingApiSettings

FROZEN_NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
ORIGIN = "https://chat.riverbend.example"
HASH_KEY = "test-shared-hmac-key"
COOKIE_KEY = "test-session-cookie-key"
ALL_LETTER_CODE = "KQMXRTBH"


class _FixedCodeGenerator:
    """Test CodeGenerator returning a forced all-letter Crockford confirmation code."""

    def __init__(self, code: str) -> None:
        self._code = code

    def generate(self) -> str:
        return self._code


def _make_scheduling_client_with_code(
    clock: FixedClock, *, code: str = ALL_LETTER_CODE
) -> SchedulingApiClient:
    api_settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("slot-secret"),
        appointment_token_hmac_key=SecretStr("appt-secret"),
        hash_hmac_key=SecretStr(HASH_KEY),
        trust_local_gateway_headers=True,
    )
    container = build_in_memory_container(
        settings=api_settings,
        clock=clock,
        code_generator=_FixedCodeGenerator(code),
    )
    scheduling_app = create_scheduling_app(api_settings, container=container)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=scheduling_app),
        base_url="http://scheduling.local",
    )
    return SchedulingApiClient(
        base_url="http://scheduling.local",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
        timeout_seconds=3.0,
    )


def _local_settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, object] = {
        "app_env": "local",
        "llm_mode": LlmMode.STUB,
        "scheduling_api_url": "http://scheduling.local",
        "hash_hmac_key": SecretStr(HASH_KEY),
        "session_cookie_key": SecretStr(COOKIE_KEY),
        "client_ip_mode": ClientIpMode.DIRECT_CLOUD_RUN,
        "cors_allowed_origins": [ORIGIN],
        "chat_access_mode": "disabled",
    }
    defaults.update(overrides)
    return GatewaySettings(**defaults)  # type: ignore[arg-type]


class _CommitToolLlm(BaseLlm):
    """Calls commit_pending_action, optionally raising on the follow-up model turn."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    pending_action_id: str
    crash_followup: bool = False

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
                                id="fc-commit-r2",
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
        if self.crash_followup:
            raise RuntimeError("follow-up model failure after commit")
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text="Booked.")]),
            partial=False,
            turn_complete=True,
        )


@pytest.mark.unit
async def test_all_letter_code_from_button_confirm_is_masked_in_history() -> None:
    """Major A (1): Button-confirmed all-letter code KQMXRTBH must be masked in /history."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client_with_code(clock, code=ALL_LETTER_CODE)
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]
    sealer = PendingActionSealer(HASH_KEY)

    app = create_app(
        _local_settings(),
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
        session_id = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
        assert session_id is not None

        pending = create_book_pending_action(
            slot_id=slot.slot_id,
            type_id=slot.type_id,
            type_name="Follow-up Visit",
            starts_at=slot.starts_at,
            ends_at=slot.ends_at,
            display_time=slot.display_label,
            patient_name="Pat Alpha",
            patient_dob=datetime(1985, 4, 12, tzinfo=UTC).date(),
            sealer=sealer,
            now=clock.now(),
            proposed_at_turn=1,
        )
        sess = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert sess is not None
        delta: dict[str, Any] = {}
        increment_turn_count(delta)
        set_pending_action(delta, pending)
        await gw.session_service.append_event(
            sess,
            Event(
                invocation_id="seed-btn-r2",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta),
            ),
        )

        confirm_resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"event": "confirm", "pending_action_id": pending.pending_action_id},
        )
        assert confirm_resp.status_code == 200
        assert ALL_LETTER_CODE in confirm_resp.text

        hist_resp = await client.get("/v1/chat/sessions/current/history")
        assert hist_resp.status_code == 200
        history_texts = "\n".join(item["text"] for item in hist_resp.json()["messages"])
        assert ALL_LETTER_CODE not in history_texts
        assert "****-RTBH" in history_texts


@pytest.mark.unit
async def test_all_letter_code_masked_in_history_for_cancel_mid_commit_and_post_commit_crash() -> (
    None
):
    """Major A (2): All-letter code KQMXRTBH masked on cancel-mid-commit and post-commit crash."""
    # Path 1: Typed-turn cancel-mid-commit
    clock1 = FixedClock(FROZEN_NOW)
    api_client1 = _make_scheduling_client_with_code(clock1, code=ALL_LETTER_CODE)
    avail1 = await api_client1.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot1 = avail1.slots[0]
    original_book1 = api_client1.book_appointment

    async def slow_book1(
        request: BookAppointmentRequest,
        *,
        idempotency_key: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AppointmentWithToken:
        # The booking takes longer than the whole turn budget, so the turn timeout always
        # fires mid-commit; the 1 s budget leaves slow CI runners ample time to reach the commit.
        await asyncio.sleep(1.25)
        return await original_book1(
            request,
            idempotency_key=idempotency_key,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )

    api_client1.book_appointment = slow_book1  # type: ignore[method-assign]
    sealer = PendingActionSealer(HASH_KEY)
    pending1 = create_book_pending_action(
        slot_id=slot1.slot_id,
        type_id=slot1.type_id,
        type_name="Follow-up Visit",
        starts_at=slot1.starts_at,
        ends_at=slot1.ends_at,
        display_time=slot1.display_label,
        patient_name="Pat Beta",
        patient_dob=datetime(1986, 2, 10, tzinfo=UTC).date(),
        sealer=sealer,
        now=clock1.now(),
        proposed_at_turn=1,
    )
    app1 = create_app(
        _local_settings(turn_timeout_seconds=1.0, commit_grace_timeout_seconds=3.0),
        api_client=api_client1,
        clock=clock1,
        model=_CommitToolLlm(model="m1", pending_action_id=pending1.pending_action_id),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw1 = app1.state.container
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app1),
        base_url=ORIGIN,
    ) as client1:
        await client1.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        sid1 = gw1.cookie_signer.verify(client1.cookies.get("__Host-riverbend_session", ""))
        assert sid1 is not None
        sess1 = await gw1.session_service.get_session(
            app_name=gw1.settings.adk_app_name, user_id=sid1, session_id=sid1
        )
        assert sess1 is not None
        delta1: dict[str, Any] = {"turn_count": 1}
        set_pending_action(delta1, pending1)
        await gw1.session_service.append_event(
            sess1,
            Event(
                invocation_id="seed-cancel-r2",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta1),
            ),
        )
        r1 = await client1.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Yes, book it"},
        )
        assert r1.status_code == 200
        assert ALL_LETTER_CODE in r1.text

        h1 = await client1.get("/v1/chat/sessions/current/history")
        assert h1.status_code == 200
        h1_texts = "\n".join(item["text"] for item in h1.json()["messages"])
        assert ALL_LETTER_CODE not in h1_texts
        assert "****-RTBH" in h1_texts

    # Path 2: Post-commit follow-up model failure
    clock2 = FixedClock(FROZEN_NOW)
    api_client2 = _make_scheduling_client_with_code(clock2, code=ALL_LETTER_CODE)
    avail2 = await api_client2.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot2 = avail2.slots[0]
    pending2 = create_book_pending_action(
        slot_id=slot2.slot_id,
        type_id=slot2.type_id,
        type_name="Follow-up Visit",
        starts_at=slot2.starts_at,
        ends_at=slot2.ends_at,
        display_time=slot2.display_label,
        patient_name="Pat Gamma",
        patient_dob=datetime(1987, 3, 15, tzinfo=UTC).date(),
        sealer=sealer,
        now=clock2.now(),
        proposed_at_turn=1,
    )
    app2 = create_app(
        _local_settings(),
        api_client=api_client2,
        clock=clock2,
        model=_CommitToolLlm(
            model="m2", pending_action_id=pending2.pending_action_id, crash_followup=True
        ),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw2 = app2.state.container
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2),
        base_url=ORIGIN,
    ) as client2:
        await client2.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        sid2 = gw2.cookie_signer.verify(client2.cookies.get("__Host-riverbend_session", ""))
        assert sid2 is not None
        sess2 = await gw2.session_service.get_session(
            app_name=gw2.settings.adk_app_name, user_id=sid2, session_id=sid2
        )
        assert sess2 is not None
        delta2: dict[str, Any] = {"turn_count": 1}
        set_pending_action(delta2, pending2)
        await gw2.session_service.append_event(
            sess2,
            Event(
                invocation_id="seed-crash-r2",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta2),
            ),
        )
        r2 = await client2.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Yes, book it"},
        )
        assert r2.status_code == 200
        assert ALL_LETTER_CODE in r2.text

        h2 = await client2.get("/v1/chat/sessions/current/history")
        assert h2.status_code == 200
        h2_texts = "\n".join(item["text"] for item in h2.json()["messages"])
        assert ALL_LETTER_CODE not in h2_texts
        assert "****-RTBH" in h2_texts


class _FailPostCommitAppendSessionService(InMemorySessionService):
    """Fails append_event specifically when persisting post-commit recovery events."""

    async def append_event(self, session: Any, event: Event) -> Event:  # noqa: ANN401
        if event.invocation_id.startswith("post-commit-"):
            raise RuntimeError("session database write failed")
        return await super().append_event(session, event)


@pytest.mark.unit
async def test_post_commit_recovery_streams_code_even_when_append_event_fails() -> None:
    """Minor 1: If append_event raises in post-commit recovery, patient still sees the code."""
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client_with_code(clock, code=ALL_LETTER_CODE)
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
        patient_name="Pat Delta",
        patient_dob=datetime(1988, 8, 8, tzinfo=UTC).date(),
        sealer=sealer,
        now=clock.now(),
        proposed_at_turn=1,
    )
    flaky_ss = _FailPostCommitAppendSessionService()
    app = create_app(
        _local_settings(),
        api_client=api_client,
        clock=clock,
        model=_CommitToolLlm(
            model="m3", pending_action_id=pending.pending_action_id, crash_followup=True
        ),
        session_service=flaky_ss,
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
        delta: dict[str, Any] = {"turn_count": 1}
        set_pending_action(delta, pending)
        await gw.session_service.append_event(
            sess,
            Event(
                invocation_id="seed-minor1",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta),
            ),
        )

        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Yes, book it"},
        )
        assert resp.status_code == 200
        assert "Booked:" in resp.text
        assert ALL_LETTER_CODE in resp.text
        assert "event: done" in resp.text


@pytest.mark.unit
def test_startup_model_validator_logs_validator_message_without_secret(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Minor 2: Model-level ValidationError logs validator message without leaking secrets."""
    sentinel = "SUPER_SECRET_ROUND2_999"
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("LLM_MODE", "stub")
    monkeypatch.setenv("HASH_HMAC_KEY", sentinel)
    monkeypatch.setenv("SESSION_COOKIE_KEY", sentinel)

    from conversation_gateway import main as gw_main

    with pytest.raises(SystemExit) as gw_exit:
        gw_main.main()
    assert gw_exit.value.code == 1
    gw_err = capsys.readouterr().err
    assert sentinel not in gw_err
    parsed_gw = json.loads(gw_err.strip())
    assert parsed_gw["error_type"] == "ValidationError"
    assert any("LLM_MODE=stub" in msg for msg in parsed_gw.get("messages", []))

    monkeypatch.setenv("SLOT_TOKEN_HMAC_KEY", sentinel)
    monkeypatch.setenv("APPOINTMENT_TOKEN_HMAC_KEY", sentinel)
    monkeypatch.setenv("TRUST_LOCAL_GATEWAY_HEADERS", "true")

    from scheduling_api import main as api_main

    with pytest.raises(SystemExit) as api_exit:
        api_main.run_server()
    assert api_exit.value.code == 1
    api_err = capsys.readouterr().err
    assert sentinel not in api_err
    parsed_api = json.loads(api_err.strip())
    assert parsed_api["error_type"] == "ValidationError"
    assert any("TRUST_LOCAL_GATEWAY_HEADERS" in msg for msg in parsed_api.get("messages", []))
