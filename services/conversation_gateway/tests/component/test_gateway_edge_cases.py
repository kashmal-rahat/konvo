"""Additional edge-case component & unit tests for conversation-gateway coverage."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from google.adk.events import Event, EventActions
from pydantic import SecretStr

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.degraded import DegradedResponder
from conversation_gateway.http.app import create_app
from conversation_gateway.security.access_code import AccessCodeVerifier
from riverbend_agent.client import (
    NoopIdTokenProvider,
    SchedulingApiClient,
)
from riverbend_agent.clock import FixedClock
from riverbend_agent.pending import (
    PendingActionSealer,
    create_book_pending_action,
    create_cancel_pending_action,
)
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_agent.state import (
    get_last_action_outcome,
    get_pending_action,
    get_verification_token,
    increment_turn_count,
    set_pending_action,
    store_verification_token,
)
from riverbend_contracts import AppointmentTypeId, BookAppointmentRequest, ErrorCode, PatientInput
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.config import SchedulingApiSettings

FROZEN_NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
ORIGIN = "https://chat.riverbend.example"
HASH_KEY = "test-shared-hmac-key"
COOKIE_KEY = "test-session-cookie-key"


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
    return (
        SchedulingApiClient(
            base_url="http://scheduling.local",
            http_client=http_client,
            id_token_provider=NoopIdTokenProvider(),
            timeout_seconds=3.0,
        ),
        container,
    )


def _settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, object] = {
        "app_env": "local",
        "llm_mode": "stub",
        "scheduling_api_url": "http://scheduling.local",
        "hash_hmac_key": HASH_KEY,
        "session_cookie_key": COOKIE_KEY,
        "client_ip_mode": "direct_cloud_run",
        "cors_allowed_origins": [ORIGIN],
        "chat_access_mode": "disabled",
    }
    defaults.update(overrides)
    return GatewaySettings(**defaults)  # type: ignore[arg-type]


@pytest.mark.unit
async def test_button_confirm_handles_expired_slot_and_verification_expired() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    app = create_app(
        _settings(),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container
    sealer = PendingActionSealer(HASH_KEY)

    # Book an appointment first so we have a real appointment_id + verification token
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]
    booked = await api_client.book_appointment(
        BookAppointmentRequest(
            slot_id=slot.slot_id,
            patient=PatientInput(
                name="Taylor Brooks", dob=datetime(1992, 3, 15, tzinfo=UTC).date()
            ),
        ),
        idempotency_key="seed-book-1",
        session_ref_hash=gw.hasher.hash_session_ref("seed-session"),
    )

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

        # 1. Seed a cancel PendingAction + a verification token that expires in 1 min,
        # then advance 2 min -> button confirm returns verification_expired & clears token
        pending_cancel = create_cancel_pending_action(
            appointment_id=booked.appointment.id,
            expected_version=booked.appointment.version,
            type_id=booked.appointment.type_id,
            type_name=booked.appointment.type_name,
            starts_at=booked.appointment.starts_at,
            display_time="Tue Dec 1, 10:00 AM MST",
            advisory_note=None,
            now=clock.now(),
            proposed_at_turn=1,
        )
        delta: dict[str, Any] = {}
        increment_turn_count(delta)
        set_pending_action(delta, pending_cancel)
        store_verification_token(
            delta,
            booked.appointment.id,
            booked.verification_token,
            clock.now() + timedelta(minutes=1),
            starts_at=booked.appointment.starts_at,
        )
        await gw.session_service.append_event(
            adk_session,
            Event(
                invocation_id="seed-cancel",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta),
            ),
        )

        clock.advance(timedelta(minutes=2))
        resp_ve = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"event": "confirm", "pending_action_id": pending_cancel.pending_action_id},
        )
        assert resp_ve.status_code == 200
        assert "verification has expired" in resp_ve.text.lower()
        after_ve = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert after_ve is not None
        assert get_verification_token(after_ve.state, booked.appointment.id) is None

        # 2. Seed a book PendingAction on an already-booked slot -> 409 slot_unavailable recovery!
        pending_taken = create_book_pending_action(
            slot_id=slot.slot_id,
            type_id=slot.type_id,
            type_name="Follow-up Visit",
            starts_at=slot.starts_at,
            ends_at=slot.ends_at,
            display_time=slot.display_label,
            patient_name="Chris Lee",
            patient_dob=datetime(1991, 6, 1, tzinfo=UTC).date(),
            sealer=sealer,
            now=clock.now(),
            proposed_at_turn=2,
        )
        delta2: dict[str, Any] = dict(after_ve.state)
        increment_turn_count(delta2)
        set_pending_action(delta2, pending_taken)
        await gw.session_service.append_event(
            after_ve,
            Event(
                invocation_id="seed-taken",
                author="riverbend_scheduling_assistant",
                actions=EventActions(state_delta=delta2),
            ),
        )
        resp_taken = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"event": "confirm", "pending_action_id": pending_taken.pending_action_id},
        )
        assert resp_taken.status_code == 200
        assert "no longer available" in resp_taken.text.lower()
        after_taken = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert after_taken is not None
        assert get_pending_action(after_taken.state) is None


@pytest.mark.unit
async def test_button_confirm_shielded_across_turn_timeout() -> None:
    """Prove direct button confirm shields an in-flight API write across the turn timeout."""
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    avail = await api_client.find_availability(
        type_id=AppointmentTypeId.FOLLOW_UP,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date() + timedelta(days=3),
    )
    slot = avail.slots[0]
    from riverbend_contracts import AppointmentWithToken

    original_book = api_client.book_appointment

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

    api_client.book_appointment = slow_book  # type: ignore[method-assign]

    app = create_app(
        _settings(turn_timeout_seconds=0.12, commit_grace_timeout_seconds=2.0),
        api_client=api_client,
        clock=clock,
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
            patient_name="Morgan Reed",
            patient_dob=datetime(1987, 9, 9, tzinfo=UTC).date(),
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
                invocation_id="seed-btn-shield",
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
        assert "Booked:" in resp.text
        persisted = await gw.session_service.get_session(
            app_name=gw.settings.adk_app_name, user_id=session_id, session_id=session_id
        )
        assert persisted is not None
        assert get_pending_action(persisted.state) is None
        outcome = get_last_action_outcome(persisted.state)
        assert outcome is not None
        assert outcome.status == "succeeded"


@pytest.mark.unit
async def test_health_live_ready_and_csrf_rejection() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    db_healthy = True

    async def _db_check() -> bool:
        return db_healthy

    app = create_app(
        _settings(),
        api_client=api_client,
        clock=clock,
        db_health_check=_db_check,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 200
        assert (await client.get("/healthz")).status_code == 404
        assert (await client.get("/readyz")).status_code == 404

        db_healthy = False
        r_down = await client.get("/health/ready")
        assert r_down.status_code == 503

        # Missing or foreign Origin rejected with 403 (never patient verification_failed)
        csrf_bad = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": "https://attacker.example"},
        )
        assert csrf_bad.status_code == 403
        assert csrf_bad.json()["code"] == ErrorCode.VALIDATION_ERROR.value


@pytest.mark.unit
async def test_production_startup_and_health_ready_fail_without_credentials() -> None:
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
    with pytest.raises(RuntimeError, match="credentials"):
        create_app(prod_settings, credential_checker=lambda: False)

    # Start with credentials present, then credentials become unavailable -> /health/ready fails 503
    creds_ok = True
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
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
        assert (await client.get("/health/ready")).status_code == 200
        creds_ok = False
        assert (await client.get("/health/ready")).status_code == 503


@pytest.mark.unit
def test_default_production_factory_wires_resilience_and_security_wrappers() -> None:
    """Verify AGENTS.md §9: default production path wires CircuitBreakerLlm and real security."""
    from riverbend_agent.resilience import CircuitBreakerLlm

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
    app = create_app(prod_settings, credential_checker=lambda: True)
    gw = app.state.container
    assert isinstance(gw.chat_service._agent.model, CircuitBreakerLlm)
    assert isinstance(gw.access_code_verifier, AccessCodeVerifier)


@pytest.mark.unit
def test_degraded_responder_static_faqs_and_banner() -> None:
    responder = DegradedResponder.from_seed_file(_settings().seed_data_path)
    assert "(303) 555-0142" in responder.banner()
    assert "08:00" in responder.reply("What are your office hours?")
    assert "Lot B" in responder.reply("Where is parking?")
    assert "Interstate 70" in responder.reply("How do I get directions?")
    assert "Bus route 12" in responder.reply("Is there public transit?")
    assert "400 Harbor Mill Road" in responder.reply("What is the address?")
    assert "photo ID" in responder.reply("What should I bring?")
    assert "thirty minutes" in responder.reply("How early should I arrive?")
    assert "24 hours" in responder.reply("What is the cancellation policy?")
    assert "temporarily unavailable" in responder.reply("Random question")


@pytest.mark.unit
async def test_stub_llm_full_tool_flows_and_error_handlers() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    app = create_app(
        _settings(llm_mode="stub"),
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

        # Insurance accepted, ambiguous, not_accepted
        r_aetna = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Do you take Aetna insurance?"},
        )
        assert "Aetna" in r_aetna.text
        r_bcbs = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Do you accept Blue Cross?"},
        )
        assert "clarify" in r_bcbs.text.lower()
        r_kaiser = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Do you take Kaiser?"},
        )
        assert "not on our accepted" in r_kaiser.text.lower()

        # Clinic info & staff handoff
        r_park = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Where is parking?"},
        )
        assert "Lot B" in r_park.text
        r_handoff = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Can I talk to a human staff representative?"},
        )
        assert "event: handoff" in r_handoff.text
        assert "(303) 555-0142" in r_handoff.text

        # Greeting fallback
        r_hi = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Hello!"},
        )
        assert "Riverbend General Hospital" in r_hi.text

        # Validation 422, 404, 405 RFC 9457 responses
        r_422 = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"unexpected": True},
        )
        assert r_422.status_code == 422
        assert r_422.json()["code"] == ErrorCode.VALIDATION_ERROR.value

        r_404 = await client.get("/v1/chat/does-not-exist")
        assert r_404.status_code == 404
        assert r_404.json()["code"] == ErrorCode.NOT_FOUND.value

        r_405 = await client.get("/v1/chat/sessions")
        assert r_405.status_code == 405
        assert r_405.json()["code"] == ErrorCode.METHOD_NOT_ALLOWED.value


@pytest.mark.unit
def test_uvicorn_pii_formatter_and_button_outcome_formatting() -> None:
    import json
    import logging

    from conversation_gateway.chat.service import _format_button_outcome_message
    from conversation_gateway.observability.logging import (
        PiiScrubbingJsonFormatter,
        build_uvicorn_log_config,
    )
    from riverbend_contracts import PendingActionType

    cfg = build_uvicorn_log_config(
        log_level="INFO", service_name="conversation-gateway", release="0.1.0"
    )
    assert "uvicorn.error" in cfg["loggers"]
    fmt = PiiScrubbingJsonFormatter(service_name="conversation-gateway", release="0.1.0")
    try:
        raise ValueError("Sensitive DOB 1985-04-12 and code 7KQ4-M2XD")
    except ValueError:
        import sys

        rec = logging.LogRecord(
            name="uvicorn.error",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Error for 1985-04-12 code 7KQ4-M2XD",
            args=(),
            exc_info=sys.exc_info(),
        )
    line = json.loads(fmt.format(rec))
    assert line["error_type"] == "ValueError"
    assert "1985-04-12" not in line["event"]
    assert "7KQ4-M2XD" not in line["event"]

    for atype, payload in (
        (
            PendingActionType.RESCHEDULE,
            {
                "status": "ok",
                "confirmation_code": "7KQ4-M2XD",
                "appointment": {"type_name": "Follow-up Visit", "display_time": "Wed Dec 2"},
            },
        ),
        (
            PendingActionType.CANCEL,
            {
                "status": "ok",
                "appointment": {"type_name": "Follow-up Visit", "display_time": "Wed Dec 2"},
            },
        ),
        (
            PendingActionType.CONFIRM,
            {
                "status": "ok",
                "appointment": {"type_name": "Follow-up Visit", "display_time": "Wed Dec 2"},
            },
        ),
        (
            PendingActionType.REPLACE,
            {
                "status": "ok",
                "confirmation_code": "9B2C-3D4E",
                "new_appointment": {"type_name": "Annual Physical", "display_time": "Thu Dec 3"},
            },
        ),
        (PendingActionType.BOOK, {"status": "unknown", "code": "outcome_unknown"}),
        (PendingActionType.RESCHEDULE, {"status": "error", "code": "precondition_failed"}),
    ):
        msg, meta = _format_button_outcome_message(atype, payload)
        assert msg
        assert meta["action_type"] == atype.value


@pytest.mark.unit
def test_gateway_otlp_exporter_wraps_allow_list_in_batch_processor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OTEL_EXPORTER=otlp wires BatchSpanProcessor(AllowListSpanExporter(OTLPSpanExporter))."""
    from fastapi import FastAPI
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    from conversation_gateway.observability import telemetry as gw_telemetry

    fake_creds = object()
    monkeypatch.setattr(
        "conversation_gateway.observability.telemetry.google.auth.default",
        lambda scopes=None: (fake_creds, "detected-proj"),
    )
    settings = _settings(
        otel_exporter="otlp",
        google_cloud_project="explicit-gw-proj",
    )
    app = FastAPI()
    provider = gw_telemetry.configure_telemetry(app, settings)
    try:
        assert provider.resource.attributes["gcp.project_id"] == "explicit-gw-proj"
        processors = provider._active_span_processor._span_processors
        assert len(processors) == 1
        assert isinstance(processors[0], BatchSpanProcessor)
        assert isinstance(processors[0].span_exporter, gw_telemetry.AllowListSpanExporter)
        assert isinstance(processors[0].span_exporter._inner, OTLPSpanExporter)
    finally:
        provider.shutdown()


@pytest.mark.unit
async def test_gateway_emits_non_pii_ttft_and_turn_outcome_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S1: Gateway emits non-PII chat_turn_first_token and chat_turn_outcome logs."""
    import asyncio
    from collections.abc import AsyncGenerator

    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types
    from pydantic import ConfigDict

    from conversation_gateway.chat import service as chat_service_mod

    recorded: list[tuple[str, dict[str, object]]] = []

    class _SpyLogger:
        def info(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

        def warning(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

        def error(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

    monkeypatch.setattr(chat_service_mod, "logger", _SpyLogger())

    # 1. Normal typed turn
    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    app_ok = create_app(
        _settings(llm_mode="stub"),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    pii_prompt = "Hi, my name is Jane Secretpatient born 1984-05-12, where is parking?"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_ok), base_url=ORIGIN
    ) as client:
        assert (
            await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        ).status_code == 201
        resp = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": pii_prompt},
        )
        assert resp.status_code == 200

    ttft_events = [kw for ev, kw in recorded if ev == "chat_turn_first_token"]
    outcome_events = [kw for ev, kw in recorded if ev == "chat_turn_outcome"]
    assert len(ttft_events) == 1
    assert isinstance(ttft_events[0]["ttft_ms"], (int, float))
    assert float(ttft_events[0]["ttft_ms"]) >= 0.0
    assert ttft_events[0]["turn_mode"] == "typed_text"
    assert set(ttft_events[0].keys()) <= {"ttft_ms", "turn_mode", "session_ref_hash", "trace_id"}

    assert len(outcome_events) == 1
    assert outcome_events[0]["result"] == "ok"
    assert outcome_events[0]["turn_mode"] == "typed_text"
    assert outcome_events[0]["degraded"] is False
    assert isinstance(outcome_events[0]["duration_ms"], (int, float))
    assert set(outcome_events[0].keys()) <= {
        "result",
        "turn_mode",
        "duration_ms",
        "degraded",
        "session_ref_hash",
        "trace_id",
    }
    serialized = str(recorded)
    assert "Secretpatient" not in serialized
    assert "1984-05-12" not in serialized
    assert "Lot B" not in serialized

    # 2. Timeout turn -> result="timeout", no fake ttft
    recorded.clear()

    class _SlowLlm(BaseLlm):
        model_config = ConfigDict(arbitrary_types_allowed=True)

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse]:
            _ = (llm_request, stream)
            await asyncio.sleep(5.0)
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="late")]),
                partial=False,
                turn_complete=True,
            )

    app_to = create_app(
        _settings(
            llm_mode="live",
            turn_timeout_seconds=0.1,
            commit_grace_timeout_seconds=0.2,
            session_lock_ttl_seconds=10,
        ),
        api_client=api_client,
        clock=clock,
        model=_SlowLlm(model="slow"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_to), base_url=ORIGIN
    ) as client:
        assert (
            await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        ).status_code == 201
        r_to = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Slow question"},
        )
        assert r_to.status_code == 200
    assert [kw for ev, kw in recorded if ev == "chat_turn_first_token"] == []
    to_outcomes = [kw for ev, kw in recorded if ev == "chat_turn_outcome"]
    assert len(to_outcomes) == 1
    assert to_outcomes[0]["result"] == "timeout"

    # 3. Error / degraded turn -> result="error", degraded=True
    recorded.clear()

    class _BoomLlm(BaseLlm):
        model_config = ConfigDict(arbitrary_types_allowed=True)

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse]:
            _ = stream
            if llm_request.model != "__never__":
                raise RuntimeError("upstream outage")
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="")]),
                partial=False,
                turn_complete=True,
            )

    app_err = create_app(
        _settings(llm_mode="live"),
        api_client=api_client,
        clock=clock,
        model=_BoomLlm(model="boom"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_err), base_url=ORIGIN
    ) as client:
        assert (
            await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        ).status_code == 201
        r_err = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": ORIGIN},
            json={"text": "Where is parking?"},
        )
        assert r_err.status_code == 200
    assert [kw for ev, kw in recorded if ev == "chat_turn_first_token"] == []
    err_outcomes = [kw for ev, kw in recorded if ev == "chat_turn_outcome"]
    assert len(err_outcomes) == 1
    assert err_outcomes[0]["result"] == "error"
    assert err_outcomes[0]["degraded"] is True


@pytest.mark.unit
def test_classify_commit_outcome_rules() -> None:
    """R4: Unified commit outcome classifier handles succeeded, unknown, 4xx, and 5xx."""
    from conversation_gateway.chat.service import classify_commit_outcome

    assert classify_commit_outcome({"status": "succeeded"}) == "ok"
    assert classify_commit_outcome({"status": "unknown", "code": "outcome_unknown"}) == "timeout"
    assert classify_commit_outcome({"status": "failed", "code": "slot_unavailable"}) == "ok"
    assert classify_commit_outcome({"status": "failed", "code": "slot_expired"}) == "ok"
    assert classify_commit_outcome({"status": "failed", "code": "verification_expired"}) == "ok"
    assert classify_commit_outcome({"status": "failed", "code": "invalid"}) == "ok"
    assert classify_commit_outcome({"status": "failed", "code": "service_unavailable"}) == "error"
    assert classify_commit_outcome({"status": "failed", "code": "transport_error"}) == "error"
    assert classify_commit_outcome({"status": "failed", "code": "internal_error"}) == "error"
    assert classify_commit_outcome({"status": "unexpected"}) == "error"


@pytest.mark.unit
async def test_gateway_turn_outcomes_r2_r3_r5_r6_edge_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2/R3/R5/R6: Error defaults, disconnect cancel, zero button TTFT, and recovery paths."""
    import asyncio
    from collections.abc import AsyncGenerator
    from datetime import date

    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types
    from pydantic import ConfigDict

    from conversation_gateway.chat import service as chat_service_mod
    from conversation_gateway.chat.service import TurnRequestContext
    from riverbend_agent.pending import PendingActionSealer, create_book_pending_action
    from riverbend_agent.state import set_pending_action
    from riverbend_contracts import AppointmentTypeId, ChatActionEventInput, ChatActionEventType

    recorded: list[tuple[str, dict[str, object]]] = []

    class _SpyLogger:
        def info(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

        def warning(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

        def error(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

    monkeypatch.setattr(chat_service_mod, "logger", _SpyLogger())

    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)

    # (R3 + R2d) Button Decline & Confirm turns emit ZERO chat_turn_first_token and log result="ok"
    app_btn = create_app(
        _settings(llm_mode="stub"),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app_btn.state.container
    sid = "btn-r3-sess"
    await gw.chat_service.ensure_adk_session(sid)
    adk_sess = await gw.session_service.get_session(
        app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
    )
    assert adk_sess is not None
    sealer = PendingActionSealer(gw.settings.hash_hmac_key.get_secret_value().encode("utf-8"))
    slots_resp = await api_client.find_availability(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=FROZEN_NOW.date(),
        date_to=FROZEN_NOW.date(),
    )
    slot = slots_resp.slots[0]

    pending = create_book_pending_action(
        slot_id=slot.slot_id,
        type_id=AppointmentTypeId.LAB_WORK,
        type_name="Lab Work",
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
        display_time=slot.display_label,
        patient_name="Jane Doe",
        patient_dob=date(1985, 4, 12),
        proposed_at_turn=0,
        now=FROZEN_NOW,
        sealer=sealer,
    )
    set_pending_action(adk_sess.state, pending)

    # (R3 + R2d) Button Decline & mismatched Decline + Confirm turns emit ZERO TTFT and log "ok"
    ctx = TurnRequestContext(session_id=sid, session_ref_hash="a" * 64, client_ip_hash="b" * 64)
    lease = await gw.chat_service.acquire_turn_lease(sid)
    chunks = [
        c
        async for c in gw.chat_service.stream_button_turn(
            ctx=ctx,
            action=ChatActionEventInput(
                event=ChatActionEventType.DECLINE, pending_action_id=pending.pending_action_id
            ),
            lease=lease,
        )
    ]
    assert any("event: done" in c for c in chunks)
    assert [kw for ev, kw in recorded if ev == "chat_turn_first_token"] == []
    outcomes = [kw for ev, kw in recorded if ev == "chat_turn_outcome"]
    assert len(outcomes) == 1
    assert outcomes[0]["result"] == "ok"

    # Mismatched button decline & invalid/expired button confirm both log "ok" and zero TTFT
    recorded.clear()
    lease_d2 = await gw.chat_service.acquire_turn_lease(sid)
    _ = [
        c
        async for c in gw.chat_service.stream_button_turn(
            ctx=ctx,
            action=ChatActionEventInput(
                event=ChatActionEventType.DECLINE, pending_action_id="wrong-id"
            ),
            lease=lease_d2,
        )
    ]
    assert [kw for ev, kw in recorded if ev == "chat_turn_first_token"] == []
    assert next(kw for ev, kw in recorded if ev == "chat_turn_outcome")["result"] == "ok"

    recorded.clear()
    lease_c2 = await gw.chat_service.acquire_turn_lease(sid)
    _ = [
        c
        async for c in gw.chat_service.stream_button_turn(
            ctx=ctx,
            action=ChatActionEventInput(
                event=ChatActionEventType.CONFIRM, pending_action_id="wrong-id"
            ),
            lease=lease_c2,
        )
    ]
    assert [kw for ev, kw in recorded if ev == "chat_turn_first_token"] == []
    assert next(kw for ev, kw in recorded if ev == "chat_turn_outcome")["result"] == "ok"

    # Button turn client disconnect (aclose mid-stream) logs result="cancelled"
    recorded.clear()
    set_pending_action(adk_sess.state, pending)
    lease_bc = await gw.chat_service.acquire_turn_lease(sid)
    btn_gen = gw.chat_service.stream_button_turn(
        ctx=ctx,
        action=ChatActionEventInput(
            event=ChatActionEventType.DECLINE, pending_action_id=pending.pending_action_id
        ),
        lease=lease_bc,
    )
    first_btn_chunk = await anext(btn_gen)
    assert "event: token" in first_btn_chunk
    await btn_gen.aclose()
    assert next(kw for ev, kw in recorded if ev == "chat_turn_outcome")["result"] == "cancelled"

    # (R5) Button confirm normal success logs "ok" and zero TTFT
    recorded.clear()
    set_pending_action(adk_sess.state, pending)
    lease_ok = await gw.chat_service.acquire_turn_lease(sid)
    ok_chunks = [
        c
        async for c in gw.chat_service.stream_button_turn(
            ctx=ctx,
            action=ChatActionEventInput(
                event=ChatActionEventType.CONFIRM, pending_action_id=pending.pending_action_id
            ),
            lease=lease_ok,
        )
    ]
    assert any("event: done" in c for c in ok_chunks)
    assert [kw for ev, kw in recorded if ev == "chat_turn_first_token"] == []
    assert next(kw for ev, kw in recorded if ev == "chat_turn_outcome")["result"] == "ok"

    # (F5 / R6 line 454) Button turn on missing ADK session logs result="session_expired"
    recorded.clear()
    missing_ctx = TurnRequestContext(
        session_id="missing-sess", session_ref_hash="a" * 64, client_ip_hash="b" * 64
    )
    lease_m = await gw.chat_service.acquire_turn_lease("missing-sess")
    _ = [
        c
        async for c in gw.chat_service.stream_button_turn(
            ctx=missing_ctx,
            action=ChatActionEventInput(event=ChatActionEventType.CONFIRM, pending_action_id="x"),
            lease=lease_m,
        )
    ]
    assert [kw for ev, kw in recorded if ev == "chat_turn_first_token"] == []
    assert next(kw for ev, kw in recorded if ev == "chat_turn_outcome")["result"] == (
        "session_expired"
    )

    # (R2b) Button confirm raising an unhandled exception logs result="error"
    recorded.clear()
    set_pending_action(adk_sess.state, pending)

    async def _boom_append(*args: object, **kwargs: object) -> None:
        _ = (args, kwargs)
        raise RuntimeError("session db write failed")

    monkeypatch.setattr(gw.chat_service, "_append_text_only_exchange", _boom_append)
    lease_e = await gw.chat_service.acquire_turn_lease(sid)
    with pytest.raises(RuntimeError, match="session db write failed"):
        async for _ in gw.chat_service.stream_button_turn(
            ctx=ctx,
            action=ChatActionEventInput(
                event=ChatActionEventType.CONFIRM, pending_action_id=pending.pending_action_id
            ),
            lease=lease_e,
        ):
            pass
    assert [kw for ev, kw in recorded if ev == "chat_turn_first_token"] == []
    assert next(kw for ev, kw in recorded if ev == "chat_turn_outcome")["result"] == "error"

    # (R2c) Client disconnect (aclose mid-stream) on typed text turn logs result="cancelled"
    recorded.clear()

    class _TwoChunkLlm(BaseLlm):
        model_config = ConfigDict(arbitrary_types_allowed=True)

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse]:
            _ = (llm_request, stream)
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="Chunk 1 ")]),
                partial=True,
                turn_complete=False,
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="Chunk 2")]),
                partial=False,
                turn_complete=True,
            )

    app_cancel = create_app(
        _settings(llm_mode="live"),
        api_client=api_client,
        clock=clock,
        model=_TwoChunkLlm(model="two-chunk"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw_c = app_cancel.state.container
    await gw_c.chat_service.ensure_adk_session("cancel-sess")
    lease_c = await gw_c.chat_service.acquire_turn_lease("cancel-sess")
    gen = gw_c.chat_service.stream_text_turn(
        ctx=TurnRequestContext(
            session_id="cancel-sess", session_ref_hash="a" * 64, client_ip_hash="b" * 64
        ),
        user_text="Hello",
        lease=lease_c,
    )
    first_chunk = await anext(gen)
    assert "event: token" in first_chunk
    await gen.aclose()
    cancel_outcomes = [kw for ev, kw in recorded if ev == "chat_turn_outcome"]
    assert len(cancel_outcomes) == 1
    assert cancel_outcomes[0]["result"] == "cancelled"

    # (R2a) Exception from pending-action get_session after inner try logs result="error"
    recorded.clear()

    class _ProposeThenDoneLlm(BaseLlm):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        calls: int = 0

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse]:
            _ = (llm_request, stream)
            self.calls += 1
            if self.calls == 1:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_function_call(
                                name="propose_booking",
                                args={
                                    "slot_ref": slot.slot_id,
                                    "patient_name": "Jane Doe",
                                    "patient_dob": "1985-04-12",
                                },
                            )
                        ],
                    ),
                    partial=False,
                    turn_complete=False,
                )
            else:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text="Please confirm your booking.")],
                    ),
                    partial=False,
                    turn_complete=True,
                )

    app_pa_err = create_app(
        _settings(llm_mode="live"),
        api_client=api_client,
        clock=clock,
        model=_ProposeThenDoneLlm(model="propose-err"),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw_p = app_pa_err.state.container
    await gw_p.chat_service.ensure_adk_session("pa-err-sess")
    pa_sess = await gw_p.session_service.get_session(
        app_name=gw_p.settings.adk_app_name, user_id="pa-err-sess", session_id="pa-err-sess"
    )
    assert pa_sess is not None
    # Seed offered slot so propose_booking succeeds and sets proposed_in_turn=True
    from google.adk.events import Event, EventActions

    from riverbend_agent.state import record_offered_slots

    seed_delta: dict[str, object] = {}
    record_offered_slots(seed_delta, [slot])
    await gw_p.session_service.append_event(
        pa_sess,
        Event(
            invocation_id="seed-slot",
            author="user",
            actions=EventActions(state_delta=seed_delta),
        ),
    )

    orig_get_session = gw_p.session_service.get_session
    get_calls = {"n": 0}

    async def _fail_on_pending_lookup(*args: object, **kwargs: object) -> object:
        get_calls["n"] += 1
        # Runner calls get_session once at start; fail on the post-loop pending_action lookup
        if get_calls["n"] >= 2:
            raise RuntimeError("db vanished before pending_action lookup")
        return await orig_get_session(*args, **kwargs)

    monkeypatch.setattr(gw_p.session_service, "get_session", _fail_on_pending_lookup)
    lease_p = await gw_p.chat_service.acquire_turn_lease("pa-err-sess")
    with pytest.raises(RuntimeError, match="db vanished"):
        async for _ in gw_p.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id="pa-err-sess", session_ref_hash="a" * 64, client_ip_hash="b" * 64
            ),
            user_text="Book that slot for Jane Doe 1985-04-12",
            lease=lease_p,
        ):
            pass
    pa_outcomes = [kw for ev, kw in recorded if ev == "chat_turn_outcome"]
    assert len(pa_outcomes) == 1
    assert pa_outcomes[0]["result"] == "error"

    # (R2c inner CancelledError) asyncio.CancelledError during run_async logs result="cancelled"
    recorded.clear()

    async def _raising_cancel_run_async(*_args: object, **_kwargs: object) -> AsyncGenerator[Event]:
        if len(_args) < 0:
            yield Event(invocation_id="never", author="model")  # pragma: no cover
        raise asyncio.CancelledError

    with monkeypatch.context() as mp:
        mp.setattr(gw.chat_service._runner, "run_async", _raising_cancel_run_async)
        await gw.chat_service.ensure_adk_session("ce-sess")
        lease_ce = await gw.chat_service.acquire_turn_lease("ce-sess")
        with pytest.raises(asyncio.CancelledError):
            async for _ in gw.chat_service.stream_text_turn(
                ctx=TurnRequestContext(
                    session_id="ce-sess", session_ref_hash="a" * 64, client_ip_hash="b" * 64
                ),
                user_text="Hello",
                lease=lease_ce,
            ):
                pass
    assert next(kw for ev, kw in recorded if ev == "chat_turn_outcome")["result"] == "cancelled"

    # (R6) Timeout-after-commit recovery logs classified outcome ("ok")
    recorded.clear()
    slot2 = slots_resp.slots[1]
    pending2 = create_book_pending_action(
        slot_id=slot2.slot_id,
        type_id=AppointmentTypeId.LAB_WORK,
        type_name="Lab Work",
        starts_at=slot2.starts_at,
        ends_at=slot2.ends_at,
        display_time=slot2.display_label,
        patient_name="Jane Doe",
        patient_dob=date(1985, 4, 12),
        proposed_at_turn=0,
        now=FROZEN_NOW,
        sealer=sealer,
    )

    class _CommitThenTimeoutLlm(BaseLlm):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        calls: int = 0
        pending_id: str

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse]:
            _ = (llm_request, stream)
            self.calls += 1
            if self.calls == 1:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_function_call(
                                name="commit_pending_action",
                                args={"pending_action_id": self.pending_id},
                            )
                        ],
                    ),
                    partial=False,
                    turn_complete=False,
                )
            else:
                await asyncio.sleep(5.0)
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part.from_text(text="late")]),
                    partial=False,
                    turn_complete=True,
                )

    app_post_to = create_app(
        _settings(
            llm_mode="live",
            turn_timeout_seconds=0.35,
            commit_grace_timeout_seconds=0.2,
            session_lock_ttl_seconds=10,
        ),
        api_client=api_client,
        clock=clock,
        model=_CommitThenTimeoutLlm(model="commit-to", pending_id=pending2.pending_action_id),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw_pt = app_post_to.state.container
    await gw_pt.chat_service.ensure_adk_session("post-to-sess")
    pt_sess = await gw_pt.session_service.get_session(
        app_name=gw_pt.settings.adk_app_name, user_id="post-to-sess", session_id="post-to-sess"
    )
    assert pt_sess is not None
    pending_delta: dict[str, object] = {}
    set_pending_action(pending_delta, pending2)
    await gw_pt.session_service.append_event(
        pt_sess,
        Event(
            invocation_id="seed-pending",
            author="user",
            actions=EventActions(state_delta=pending_delta),
        ),
    )
    lease_pt = await gw_pt.chat_service.acquire_turn_lease("post-to-sess")
    pt_chunks = [
        c
        async for c in gw_pt.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id="post-to-sess", session_ref_hash="a" * 64, client_ip_hash="b" * 64
            ),
            user_text="Yes, confirm it",
            lease=lease_pt,
        )
    ]
    assert any("event: done" in c for c in pt_chunks)
    pt_outcomes = [kw for ev, kw in recorded if ev == "chat_turn_outcome"]
    assert len(pt_outcomes) == 1
    assert pt_outcomes[0]["result"] == "ok"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("commit_response", "expected_result"),
    [
        (
            {
                "status": "error",
                "action_type": "book",
                "code": "service_unavailable",
                "message": "Upstream scheduling API returned 503.",
            },
            "error",
        ),
        (
            {
                "status": "error",
                "action_type": "book",
                "code": "slot_unavailable",
                "message": "That slot was just taken.",
            },
            "ok",
        ),
        (
            {
                "status": "ok",
                "action_type": "book",
                "confirmation_code": "23456789",
                "appointment": {
                    "id": "01930000-0000-7000-8000-000000000099",
                    "type_name": "Lab Work",
                    "display_time": "Tue Dec 1, 10:00 AM MST",
                    "confirmation_code": "23456789",
                },
            },
            "ok",
        ),
    ],
)
async def test_typed_turn_commit_outcome_classification_f4(
    monkeypatch: pytest.MonkeyPatch,
    commit_response: dict[str, object],
    expected_result: str,
) -> None:
    """F4: Typed turn DONE classifies last_commit_result (5xx->error, business->ok, ok->ok)."""
    from collections.abc import AsyncGenerator
    from datetime import date

    from google.adk.events import Event, EventActions
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types
    from pydantic import ConfigDict

    from conversation_gateway.chat import service as chat_service_mod
    from conversation_gateway.chat.service import TurnRequestContext
    from riverbend_agent.pending import PendingActionSealer, create_book_pending_action
    from riverbend_agent.state import set_pending_action
    from riverbend_agent.tools import commit as commit_mod
    from riverbend_contracts import AppointmentTypeId

    recorded: list[tuple[str, dict[str, object]]] = []

    class _SpyLogger:
        def info(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

        def warning(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

        def error(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

    monkeypatch.setattr(chat_service_mod, "logger", _SpyLogger())

    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    slots_resp = await api_client.find_availability(
        type_id=AppointmentTypeId.LAB_WORK,
        date_from=date(2026, 12, 1),
        date_to=date(2026, 12, 1),
        limit=6,
    )
    slot = slots_resp.slots[0]
    cfg = _settings(llm_mode="live")
    sealer = PendingActionSealer(cfg.hash_hmac_key.get_secret_value().encode("utf-8"))
    pending = create_book_pending_action(
        slot_id=slot.slot_id,
        type_id=AppointmentTypeId.LAB_WORK,
        type_name="Lab Work",
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
        display_time=slot.display_label,
        patient_name="Jane Doe",
        patient_dob=date(1985, 4, 12),
        proposed_at_turn=0,
        now=FROZEN_NOW,
        sealer=sealer,
    )

    async def _fake_execute_pending_action(*_args: object, **_kwargs: object) -> dict[str, object]:
        return dict(commit_response)

    monkeypatch.setattr(commit_mod, "execute_pending_action", _fake_execute_pending_action)

    class _CommitAndReplyLlm(BaseLlm):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        calls: int = 0
        pending_id: str

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse]:
            _ = (llm_request, stream)
            self.calls += 1
            if self.calls == 1:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_function_call(
                                name="commit_pending_action",
                                args={"pending_action_id": self.pending_id},
                            )
                        ],
                    ),
                    partial=False,
                    turn_complete=False,
                )
            else:
                yield LlmResponse(
                    content=types.Content(
                        role="model", parts=[types.Part.from_text(text="Done processing.")]
                    ),
                    partial=False,
                    turn_complete=True,
                )

    app = create_app(
        cfg,
        api_client=api_client,
        clock=clock,
        model=_CommitAndReplyLlm(model="f4-commit", pending_id=pending.pending_action_id),
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container
    sid = "f4-typed-commit"
    await gw.chat_service.ensure_adk_session(sid)
    sess = await gw.session_service.get_session(
        app_name=gw.settings.adk_app_name, user_id=sid, session_id=sid
    )
    assert sess is not None
    delta: dict[str, object] = {}
    set_pending_action(delta, pending)
    await gw.session_service.append_event(
        sess,
        Event(
            invocation_id="seed-f4",
            author="user",
            actions=EventActions(state_delta=delta),
        ),
    )

    lease = await gw.chat_service.acquire_turn_lease(sid)
    chunks = [
        c
        async for c in gw.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id=sid, session_ref_hash="a" * 64, client_ip_hash="b" * 64
            ),
            user_text="Yes, confirm it",
            lease=lease,
        )
    ]
    assert any("event: done" in c for c in chunks)
    outcomes = [kw for ev, kw in recorded if ev == "chat_turn_outcome"]
    assert len(outcomes) == 1
    assert outcomes[0]["result"] == expected_result


@pytest.mark.unit
async def test_primary_429_followed_by_fallback_429_logs_degraded_and_outcome_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(d) Primary 429 -> fallback 429 raises to gateway degraded mode & chat_turn_outcome error."""
    from collections.abc import AsyncGenerator

    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.google_llm import _ResourceExhaustedError
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.genai.errors import ClientError
    from pydantic import ConfigDict

    from conversation_gateway.chat import service as chat_service_mod
    from conversation_gateway.chat.service import TurnRequestContext
    from riverbend_agent.resilience import CircuitBreakerLlm, ModelCircuitBreaker

    recorded: list[tuple[str, dict[str, object]]] = []

    class _SpyLogger:
        def info(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

        def warning(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

        def error(self, event: str, **kwargs: object) -> None:
            recorded.append((event, dict(kwargs)))

    monkeypatch.setattr(chat_service_mod, "logger", _SpyLogger())

    class _Always429Llm(BaseLlm):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        calls: int = 0

        async def generate_content_async(
            self,
            llm_request: LlmRequest,
            stream: bool = False,
        ) -> AsyncGenerator[LlmResponse]:
            _ = (llm_request, stream)
            self.calls += 1
            if self.calls < 0:  # pragma: no cover
                yield LlmResponse()
            ce = ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})
            raise _ResourceExhaustedError(ce)

    primary = _Always429Llm(model="gemini-4-hydrogen")
    fallback = _Always429Llm(model="gemini-3.8-flash")
    breaker = ModelCircuitBreaker(
        primary_model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        capacity_open_duration_seconds=60.0,
    )
    wrapper = CircuitBreakerLlm(
        model="gemini-4-hydrogen",
        primary_llm=primary,
        fallback_llm=fallback,
        breaker=breaker,
        first_token_timeout_seconds=1.0,
    )

    clock = FixedClock(FROZEN_NOW)
    api_client, _ = _make_scheduling_client(clock)
    app = create_app(
        _settings(llm_mode="live"),
        api_client=api_client,
        clock=clock,
        model=wrapper,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    gw = app.state.container
    sid = "both-429-sess"
    await gw.chat_service.ensure_adk_session(sid)
    lease = await gw.chat_service.acquire_turn_lease(sid)
    chunks = [
        c
        async for c in gw.chat_service.stream_text_turn(
            ctx=TurnRequestContext(
                session_id=sid, session_ref_hash="a" * 64, client_ip_hash="b" * 64
            ),
            user_text="What are your hours?",
            lease=lease,
        )
    ]

    assert primary.calls == 1
    assert fallback.calls == 1
    assert any('"degraded":true' in c for c in chunks)
    degraded_events = [kw for ev, kw in recorded if ev == "chat_turn_degraded_fallback"]
    assert len(degraded_events) == 1
    assert degraded_events[0]["error_type"] == "_ResourceExhaustedError"
    outcomes = [kw for ev, kw in recorded if ev == "chat_turn_outcome"]
    assert len(outcomes) == 1
    assert outcomes[0]["result"] == "error"
    assert outcomes[0]["degraded"] is True
