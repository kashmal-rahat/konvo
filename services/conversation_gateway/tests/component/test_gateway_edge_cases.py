"""Additional edge-case component & unit tests for conversation-gateway coverage."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from google.adk.events import Event, EventActions
from pydantic import SecretStr

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.degraded import DegradedResponder
from conversation_gateway.http.app import create_app
from conversation_gateway.security.recaptcha import GoogleRecaptchaEnterpriseVerifier
from riverbend_agent.client import (
    NoopAccessTokenProvider,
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
        delta2: dict[str, Any] = {}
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
async def test_healthz_readyz_and_csrf_rejection() -> None:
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
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.get("/readyz")).status_code == 200

        db_healthy = False
        r_down = await client.get("/readyz")
        assert r_down.status_code == 503

        # Missing or foreign Origin rejected with 403 (never patient verification_failed)
        csrf_bad = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": "https://attacker.example"},
        )
        assert csrf_bad.status_code == 403
        assert csrf_bad.json()["code"] == ErrorCode.VALIDATION_ERROR.value


@pytest.mark.unit
async def test_production_startup_and_readyz_fail_without_credentials() -> None:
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
    )
    with pytest.raises(RuntimeError, match="credentials"):
        create_app(prod_settings, credential_checker=lambda: False)

    # Start with credentials present, then credentials become unavailable -> /readyz fails 503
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
        assert (await client.get("/readyz")).status_code == 200
        creds_ok = False
        assert (await client.get("/readyz")).status_code == 503


@pytest.mark.unit
@respx.mock
async def test_google_recaptcha_enterprise_verifier_paths() -> None:
    url = "https://recaptchaenterprise.googleapis.com/v1/projects/proj-x/assessments"
    verifier = GoogleRecaptchaEnterpriseVerifier(
        project_id="proj-x",
        site_key="site-k",
        min_score=0.5,
        token_provider=NoopAccessTokenProvider(),
    )
    try:
        assert (await verifier.verify(None, expected_action="create_chat_session")).allowed is False

        respx.post(url).mock(
            return_value=httpx.Response(
                200,
                json={
                    "tokenProperties": {"valid": True, "action": "create_chat_session"},
                    "riskAnalysis": {"score": 0.85},
                },
            )
        )
        ok = await verifier.verify("tok-1", expected_action="create_chat_session")
        assert ok.allowed is True
        assert ok.score == 0.85

        respx.post(url).mock(
            return_value=httpx.Response(
                200,
                json={
                    "tokenProperties": {"valid": True, "action": "create_chat_session"},
                    "riskAnalysis": {"score": 0.2},
                },
            )
        )
        low = await verifier.verify("tok-2", expected_action="create_chat_session")
        assert low.allowed is False
        assert low.reason == "low_score"

        respx.post(url).mock(
            return_value=httpx.Response(
                200,
                json={
                    "tokenProperties": {"valid": True, "action": "wrong_action"},
                    "riskAnalysis": {"score": 0.9},
                },
            )
        )
        mismatch = await verifier.verify("tok-3", expected_action="create_chat_session")
        assert mismatch.allowed is False
        assert mismatch.reason == "action_mismatch"

        respx.post(url).mock(return_value=httpx.Response(500, text="boom"))
        err = await verifier.verify("tok-4", expected_action="create_chat_session")
        assert err.allowed is False
        assert err.reason == "assessment_http_error"
    finally:
        await verifier.aclose()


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
        enable_recaptcha=True,
        recaptcha_site_key="site-key-123",
    )
    app = create_app(prod_settings, credential_checker=lambda: True)
    gw = app.state.container
    assert isinstance(gw.chat_service._agent.model, CircuitBreakerLlm)
    assert isinstance(gw.recaptcha_verifier, GoogleRecaptchaEnterpriseVerifier)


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
