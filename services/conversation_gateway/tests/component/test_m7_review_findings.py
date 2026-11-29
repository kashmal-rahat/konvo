"""Targeted tests reproducing M7 review findings (Majors 1-4, Minors 5-8, 10)."""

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
from pydantic import ConfigDict, SecretStr, ValidationError

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from conversation_gateway.persistence.session_lock import InMemorySessionLockStore
from conversation_gateway.security.credentials import validate_startup_guards
from conversation_gateway.security.masking import mask_history_text
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.pending import PendingActionSealer, create_book_pending_action
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_agent.state import get_last_action_outcome, set_pending_action
from riverbend_contracts import AppointmentTypeId, AppointmentWithToken, BookAppointmentRequest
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


# --- Finding 2: /history masking realistic messages, all-letter codes, dates/DOBs ---


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "role", "known_codes", "expected_present", "expected_absent"),
    [
        # Normal weekday + month + day + time must NEVER be garbled!
        (
            "Tuesday, December 8 at 10:00 AM MST is available.",
            "assistant",
            (),
            ["Tuesday, December 8 at 10:00 AM MST"],
            ["****-MBER", "[DOB redacted]"],
        ),
        # Realistic booking confirmation with all-letter confirmation code
        (
            "Booked: Annual Physical, Tuesday, December 8, 2026 at 10:00 AM MST. "
            "Confirmation code KQMXRTBH.",
            "assistant",
            ("KQMXRTBH",),
            [
                "Booked: Annual Physical, Tuesday, December 8, 2026 at 10:00 AM MST.",
                "****-RTBH",
            ],
            ["KQMXRTBH", "****-MBER", "[DOB redacted]"],
        ),
        # Assistant message with upcoming ISO/US appointment dates stays intact
        (
            "Your Follow-up Visit is scheduled for 2026-12-08 (12/08/2026). Code 7KQ4-M2XD.",
            "assistant",
            ("7KQ4-M2XD",),
            ["2026-12-08", "12/08/2026", "****-M2XD"],
            ["7KQ4-M2XD", "[DOB redacted]"],
        ),
        # Assistant message repeating a past DOB (>1 year ago) IS masked
        (
            "Confirmed for patient born 7 March 1980 (1980-03-07, 3/7/80).",
            "assistant",
            (),
            ["[DOB redacted]"],
            ["7 March 1980", "1980-03-07", "3/7/80"],
        ),
        # User message dates (including day-month-year and two-digit year) are masked as DOB
        (
            "My birthday is 7 March 1980, also written 3/7/80 or 03/07/1980 or 1980-03-07.",
            "user",
            (),
            ["[DOB redacted]"],
            ["7 March 1980", "3/7/80", "03/07/1980", "1980-03-07"],
        ),
        # F-07: a patient's own slot selection (a future date) is not a DOB and stays readable
        (
            "I'd like to select Tue Dec 8, 2026, 10:00 AM MST",
            "user",
            (),
            ["Dec 8, 2026"],
            ["[DOB redacted]"],
        ),
        # F-07: future dates the patient types (requested appointments) stay readable
        (
            "Can I come on 12/21/2026 or 2026-12-22 instead?",
            "user",
            (),
            ["12/21/2026", "2026-12-22"],
            ["[DOB redacted]"],
        ),
        # F-07: a recent past date in a patient message may be an infant's DOB: masked
        (
            "My son was born on 11/01/2026, can he get lab work?",
            "user",
            (),
            ["[DOB redacted]"],
            ["11/01/2026"],
        ),
        # Explicit DOB phrases are always masked, whatever the date
        (
            "DOB: 2026-12-21",
            "user",
            (),
            ["[DOB redacted]"],
            ["2026-12-21"],
        ),
        # Compact alphanumeric code fallback (lookahead stays inside word)
        (
            "My code is 9B2C3D4E for Tuesday, December 8.",
            "user",
            (),
            ["****-3D4E", "Tuesday, December 8"],
            ["9B2C3D4E", "****-MBER"],
        ),
    ],
)
def test_mask_history_text_preserves_appointments_and_masks_codes_and_dobs(
    text: str,
    role: str,
    known_codes: tuple[str, ...],
    expected_present: list[str],
    expected_absent: list[str],
) -> None:
    masked = mask_history_text(
        text,
        role=role,  # type: ignore[arg-type]
        known_codes=known_codes,
        now=FROZEN_NOW,
    )
    for snippet in expected_present:
        assert snippet in masked, f"Expected {snippet!r} in {masked!r}"
    for snippet in expected_absent:
        assert snippet not in masked, f"Did not expect {snippet!r} in {masked!r}"


# --- Finding 3: typed-text commit succeeds then follow-up LLM raises ---


class _CommitThenCrashLlm(BaseLlm):
    """Calls commit_pending_action on first LLM step, then raises on the follow-up step."""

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
                                id="fc-commit-crash",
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
        raise RuntimeError("follow-up model call crashed after commit succeeded")


@pytest.mark.unit
async def test_typed_commit_shows_confirmation_code_even_if_followup_llm_raises() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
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
        patient_name="Elena Vance",
        patient_dob=datetime(1984, 5, 11, tzinfo=UTC).date(),
        sealer=sealer,
        now=clock.now(),
        proposed_at_turn=1,
    )

    app = create_app(
        _local_settings(),
        api_client=api_client,
        clock=clock,
        model=_CommitThenCrashLlm(
            model="crash-after-commit", pending_action_id=pending.pending_action_id
        ),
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

        sess = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert sess is not None
        delta: dict[str, Any] = {"turn_count": 1}
        set_pending_action(delta, pending)
        await gw.session_service.append_event(
            sess,
            Event(
                invocation_id="seed-p-crash",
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
        sse = _parse_sse(resp.text)
        tokens = "".join(data["text"] for name, data in sse if name == "token")
        assert "Booked:" in tokens
        assert "Confirmation code" in tokens
        assert "failed" not in tokens.lower()
        done = [data for name, data in sse if name == "done"][-1]
        assert done["outcome"]["status"] == "succeeded"
        assert done["outcome"]["confirmation_code"]

        persisted = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert persisted is not None
        outcome = get_last_action_outcome(persisted.state)
        assert outcome is not None
        assert outcome.status == "succeeded"


# --- Finding 4: hide_input_in_errors=True across all 3 BaseSettings ---


@pytest.mark.unit
def test_settings_validation_errors_never_leak_secret_values(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sentinel = "SUPER_SECRET_SENTINEL_998877"

    # Reproduce real env-var startup path where Pydantic parses raw strings from os.environ
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("LLM_MODE", "stub")
    monkeypatch.setenv("HASH_HMAC_KEY", sentinel)
    monkeypatch.setenv("SESSION_COOKIE_KEY", sentinel)
    with pytest.raises(ValidationError) as gw_exc:
        GatewaySettings()
    assert sentinel not in str(gw_exc.value)
    assert sentinel not in repr(gw_exc.value)

    # conversation_gateway.main() logs only error_type + field names and exits non-zero
    from conversation_gateway import main as gw_main

    with pytest.raises(SystemExit) as gw_exit:
        gw_main.main()
    assert gw_exit.value.code == 1
    gw_err = capsys.readouterr().err
    assert sentinel not in gw_err
    parsed_gw_err = json.loads(gw_err.strip())
    assert parsed_gw_err["error_type"] == "ValidationError"
    assert "fields" in parsed_gw_err

    # scheduling_api settings & main()
    monkeypatch.setenv("SLOT_TOKEN_HMAC_KEY", sentinel)
    monkeypatch.setenv("APPOINTMENT_TOKEN_HMAC_KEY", sentinel)
    monkeypatch.setenv("TRUST_LOCAL_GATEWAY_HEADERS", "true")
    with pytest.raises(ValidationError) as api_exc:
        SchedulingApiSettings()
    assert sentinel not in str(api_exc.value)
    assert sentinel not in repr(api_exc.value)

    from scheduling_api import main as api_main

    with pytest.raises(SystemExit) as api_exit:
        api_main.run_server()
    assert api_exit.value.code == 1
    api_err = capsys.readouterr().err
    assert sentinel not in api_err
    parsed_api_err = json.loads(api_err.strip())
    assert parsed_api_err["error_type"] == "ValidationError"
    assert "fields" in parsed_api_err

    # riverbend_agent settings
    monkeypatch.setenv("SCHEDULING_API_URL", "http://insecure.example")
    with pytest.raises(ValidationError) as agent_exc:
        AgentSettings()
    assert sentinel not in str(agent_exc.value)
    assert sentinel not in repr(agent_exc.value)


# --- Finding 5: turn_timeout + commit_grace + 5 s < session_lock_ttl ---


@pytest.mark.unit
def test_session_lock_ttl_must_exceed_turn_plus_grace_plus_persist_budget() -> None:
    with pytest.raises(ValidationError, match="session_lock_ttl_seconds"):
        _local_settings(
            turn_timeout_seconds=35.0,
            commit_grace_timeout_seconds=6.0,
            session_lock_ttl_seconds=45.0,
        )


# --- Finding 6: slow-drip timeout on typed turn and button-commit path ---


class _SlowDripLlm(BaseLlm):
    """Streams one token every 0.05 s indefinitely to test hard turn timeout."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        for idx in range(100):
            await asyncio.sleep(0.05)
            yield LlmResponse(
                content=types.Content(
                    role="model", parts=[types.Part.from_text(text=f"chunk-{idx} ")]
                ),
                partial=True,
                turn_complete=False,
            )


@pytest.mark.unit
async def test_slow_drip_typed_turn_hits_turn_timeout_and_releases_lease() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    lock_store = InMemorySessionLockStore()
    app = create_app(
        _local_settings(turn_timeout_seconds=0.22),
        api_client=api_client,
        clock=clock,
        model=_SlowDripLlm(model="slow-drip"),
        lock_store=lock_store,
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
            json={"text": "Tell me everything"},
        )
        assert resp.status_code == 200
        sse = _parse_sse(resp.text)
        err_events = [data for name, data in sse if name == "error"]
        assert any(ev.get("code") == "turn_timeout" for ev in err_events)
        assert lock_store.active_lock_count() == 0


@pytest.mark.unit
async def test_slow_drip_button_commit_past_grace_records_unknown_and_releases_lease() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]

    async def stalling_book(
        request: BookAppointmentRequest,
        *,
        idempotency_key: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AppointmentWithToken:
        del request, idempotency_key, client_ip_hash, session_ref_hash
        await asyncio.sleep(2.0)
        raise AssertionError("should be cancelled before completing")

    api_client.book_appointment = stalling_book  # type: ignore[method-assign]

    lock_store = InMemorySessionLockStore()
    app = create_app(
        _local_settings(turn_timeout_seconds=0.1, commit_grace_timeout_seconds=0.15),
        api_client=api_client,
        clock=clock,
        lock_store=lock_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container
    sealer = PendingActionSealer(HASH_KEY)
    pending = create_book_pending_action(
        slot_id=slot.slot_id,
        type_id=slot.type_id,
        type_name="Follow-up Visit",
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
        display_time=slot.display_label,
        patient_name="Pat Slow",
        patient_dob=datetime(1990, 1, 2, tzinfo=UTC).date(),
        sealer=sealer,
        now=clock.now(),
        proposed_at_turn=1,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        session_id = gw.cookie_signer.verify(client.cookies.get("__Host-riverbend_session", ""))
        assert session_id is not None
        sess = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert sess is not None
        delta: dict[str, Any] = {}
        delta["turn_count"] = 1
        set_pending_action(delta, pending)
        await gw.session_service.append_event(
            sess,
            Event(
                invocation_id="seed-stall",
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
        sse = _parse_sse(resp.text)
        done = [data for name, data in sse if name == "done"][-1]
        assert done["outcome"]["status"] == "unknown"
        assert lock_store.active_lock_count() == 0


# --- Finding 7: /health/ready does not leak internal guard reason in response body ---


@pytest.mark.unit
async def test_health_ready_returns_generic_not_ready_detail_without_guard_reason() -> None:
    prod_settings = GatewaySettings(
        app_env="production",
        llm_mode=LlmMode.LIVE,
        google_genai_use_enterprise=True,
        google_cloud_project="example-proj",
        google_cloud_location="us",
        gcp_region="us-central1",
        model_armor_template_id="tmpl-1",
        scheduling_api_url="https://scheduling.internal.example",
        id_token_audience="https://scheduling.internal.example",
        hash_hmac_key=SecretStr(HASH_KEY),
        session_cookie_key=SecretStr(COOKIE_KEY),
        client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
        cors_allowed_origins=[ORIGIN],
        chat_access_code=SecretStr("TEST-CODE-0000-0000"),
    )
    creds_ok = True
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    app = create_app(
        prod_settings,
        api_client=api_client,
        clock=clock,
        credential_checker=lambda: creds_ok,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        creds_ok = False
        r = await client.get("/health/ready")
        assert r.status_code == 503
        body = r.json()
        assert body["detail"] == "not ready"
        assert "credentials" not in body["detail"].lower()


# --- Finding 8: GEMINI_API_KEY rejected outside local ---


@pytest.mark.unit
def test_gemini_api_key_rejected_outside_local() -> None:
    with pytest.raises(ValidationError, match="GEMINI_API_KEY"):
        GatewaySettings(
            app_env="production",
            llm_mode=LlmMode.LIVE,
            google_genai_use_enterprise=True,
            gemini_api_key=SecretStr("AIza-fake-gemini-key"),
            google_cloud_project="example-proj",
            google_cloud_location="us",
            gcp_region="us-central1",
            model_armor_template_id="tmpl-1",
            scheduling_api_url="https://scheduling.internal.example",
            id_token_audience="https://scheduling.internal.example",
            hash_hmac_key=SecretStr(HASH_KEY),
            session_cookie_key=SecretStr(COOKIE_KEY),
            client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
            cors_allowed_origins=[ORIGIN],
            chat_access_code=SecretStr("TEST-CODE-0000-0000"),
        )

    valid_prod = GatewaySettings(
        app_env="production",
        llm_mode=LlmMode.LIVE,
        google_genai_use_enterprise=True,
        google_cloud_project="example-proj",
        google_cloud_location="us",
        gcp_region="us-central1",
        model_armor_template_id="tmpl-1",
        scheduling_api_url="https://scheduling.internal.example",
        id_token_audience="https://scheduling.internal.example",
        hash_hmac_key=SecretStr(HASH_KEY),
        session_cookie_key=SecretStr(COOKIE_KEY),
        client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
        cors_allowed_origins=[ORIGIN],
        chat_access_code=SecretStr("TEST-CODE-0000-0000"),
    )
    ok, reason = validate_startup_guards(
        valid_prod,
        credential_checker=lambda: True,
        environ={"GEMINI_API_KEY": "leaked-gemini-key"},
    )
    assert ok is False
    assert reason is not None
    assert "GEMINI_API_KEY" in reason
