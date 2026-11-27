"""Unit tests for M8.5 shared chat access code normalisation, verification, lockout & guards."""

from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.observability.logging import scrub_pii_processor
from conversation_gateway.security.access_code import (
    MIN_ACCESS_CODE_LENGTH,
    AccessCodeVerifier,
    InMemoryAccessCodeLockout,
    normalize_access_code,
)
from conversation_gateway.security.credentials import validate_startup_guards
from conversation_gateway.security.hashing import GatewayHasher, HmacPurpose
from riverbend_contracts import ChatSessionCreateRequest


def _prod_kwargs(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "app_env": "production",
        "llm_mode": "live",
        "google_genai_use_enterprise": True,
        "google_api_key": None,
        "google_cloud_project": "example-project",
        "google_cloud_location": "us",
        "gcp_region": "us-central1",
        "model_armor_template_id": "riverbend-armor",
        "scheduling_api_url": "https://scheduling-api.internal.example",
        "id_token_audience": "https://scheduling-api.internal.example",
        "hash_hmac_key": "test-hash-hmac-key",
        "session_cookie_key": "test-session-cookie-key",
        "client_ip_mode": "direct_cloud_run",
        "cors_allowed_origins": ["https://chat.riverbend.example"],
        "chat_access_code": "TEST-CODE-0000-0000",
    }
    base.update(overrides)
    return base


@pytest.mark.unit
def test_normalize_access_code_trims_strips_hyphens_spaces_uppercases_and_crockford_maps() -> None:
    assert normalize_access_code("  abcd-efgh-ijkl  ") == "ABCDEFGH1JK1"
    assert normalize_access_code("a b c d - o O i I l L 9 8") == "ABCD00111198"
    assert normalize_access_code("   ---   ") == ""
    assert MIN_ACCESS_CODE_LENGTH == 12


@pytest.mark.unit
def test_access_code_verifier_uses_domain_separated_hmac_and_crockford_equivalence() -> None:
    hasher = GatewayHasher(b"master-hmac-key")
    assert HmacPurpose.ACCESS_CODE.value == "access_code"
    assert hasher.derive_subkey(HmacPurpose.ACCESS_CODE) != hasher.derive_subkey(
        HmacPurpose.LOCKOUT_CODE
    )

    verifier = AccessCodeVerifier(hasher=hasher, secret_code="abcd-efgh-1010")
    assert verifier.verify("ABCDEFGH1010") is True
    assert verifier.verify("  abcd efgh iOlO  ") is True
    assert verifier.verify("abcd-efgh-1011") is False
    assert verifier.verify("") is False
    assert verifier.verify("   ---   ") is False

    empty_verifier = AccessCodeVerifier(hasher=hasher, secret_code=None)
    assert empty_verifier.verify("ABCDEFGH1010") is False
    assert empty_verifier.verify("") is False


@pytest.mark.unit
def test_access_code_lockout_five_failures_locks_for_fifteen_minutes_on_monotonic_clock() -> None:
    now = 100.0

    def fake_monotonic() -> float:
        return now

    lockout = InMemoryAccessCodeLockout(
        max_failures=5,
        window_seconds=900.0,
        lockout_seconds=900.0,
        monotonic_fn=fake_monotonic,
    )
    ip_a = "ip-hash-a"
    ip_b = "ip-hash-b"

    # First 4 failures do not lock out
    for i in range(4):
        now = 100.0 + i * 10.0
        assert lockout.check(ip_a).allowed is True
        lockout.record_failure(ip_a)
        assert lockout.check(ip_a).allowed is True

    # 5th failure within 15 minutes engages 15-minute lockout
    now = 140.0
    lockout.record_failure(ip_a)
    decision = lockout.check(ip_a)
    assert decision.allowed is False
    assert decision.retry_after_seconds == 900

    # Other IP is unaffected
    assert lockout.check(ip_b).allowed is True

    # Mid-lockout retry_after counts down
    now = 440.0
    mid = lockout.check(ip_a)
    assert mid.allowed is False
    assert mid.retry_after_seconds == 600

    # After 15 minutes from lock start (140 + 900 = 1040), lockout expires cleanly
    now = 1040.0
    assert lockout.check(ip_a).allowed is True


@pytest.mark.unit
def test_access_code_lockout_prunes_failures_outside_window() -> None:
    now = 0.0
    lockout = InMemoryAccessCodeLockout(
        max_failures=5,
        window_seconds=900.0,
        lockout_seconds=900.0,
        monotonic_fn=lambda: now,
    )
    for step in range(4):
        now = float(step * 10)
        lockout.record_failure("ip-window")

    # Advance past 15-minute window so earlier 4 failures expire
    now = 950.0
    lockout.record_failure("ip-window")
    assert lockout.check("ip-window").allowed is True


@pytest.mark.unit
def test_chat_access_mode_defaults_to_required_and_startup_refuses_missing_or_short_code() -> None:
    settings = GatewaySettings(**_prod_kwargs())  # type: ignore[arg-type]
    assert settings.chat_access_mode == "required"

    # Missing code outside local refused at settings validation without leaking input
    missing_kwargs = _prod_kwargs()
    missing_kwargs.pop("chat_access_code")
    with pytest.raises(ValidationError, match="CHAT_ACCESS_CODE"):
        GatewaySettings(**missing_kwargs)  # type: ignore[arg-type]

    # Short code (< 12 after normalisation, even if >= 12 raw with hyphens) refused without leaking
    short_secret = "AB-CD-EF-GH-12"  # 10 chars after removing hyphens
    with pytest.raises(ValidationError) as exc_short:
        GatewaySettings(**_prod_kwargs(chat_access_code=short_secret))  # type: ignore[arg-type]
    assert "CHAT_ACCESS_CODE" in str(exc_short.value)
    assert short_secret not in str(exc_short.value)

    # Explicit disabled mode allowed outside local only when explicitly set
    disabled_kwargs = _prod_kwargs(chat_access_mode="disabled", chat_access_code=None)
    disabled = GatewaySettings(**disabled_kwargs)  # type: ignore[arg-type]
    assert disabled.chat_access_mode == "disabled"
    ok_disabled, reason_disabled = validate_startup_guards(
        disabled, credential_checker=lambda: True, environ={}
    )
    assert ok_disabled is True
    assert reason_disabled is None


@pytest.mark.unit
def test_startup_guards_refuse_missing_or_short_access_code_outside_local() -> None:
    # Local settings with K_SERVICE injected via env must refuse missing access code
    local_settings = GatewaySettings(
        app_env="local",
        llm_mode=LlmMode.LIVE,
        scheduling_api_url="http://localhost:8001",
        hash_hmac_key=SecretStr("test-hash-key"),
        session_cookie_key=SecretStr("test-cookie-key"),
        client_ip_mode=ClientIpMode.LOCAL_PEER,
        chat_access_mode="required",
        chat_access_code=None,
    )
    ok_local, reason_local = validate_startup_guards(
        local_settings, credential_checker=lambda: True, environ={}
    )
    assert ok_local is True
    assert reason_local is None

    ok_ksvc, reason_ksvc = validate_startup_guards(
        local_settings,
        credential_checker=lambda: True,
        environ={"K_SERVICE": "conversation-gateway"},
    )
    assert ok_ksvc is False
    assert reason_ksvc is not None
    assert "CHAT_ACCESS_CODE" in reason_ksvc

    # Stub mode in APP_ENV=local must also be refused when K_SERVICE is set in env
    local_stub = GatewaySettings(
        app_env="local",
        llm_mode=LlmMode.STUB,
        scheduling_api_url="http://localhost:8001",
        hash_hmac_key=SecretStr("test-hash-key"),
        session_cookie_key=SecretStr("test-cookie-key"),
        client_ip_mode=ClientIpMode.LOCAL_PEER,
        chat_access_mode="disabled",
    )
    ok_stub_ksvc, reason_stub_ksvc = validate_startup_guards(
        local_stub,
        credential_checker=lambda: True,
        environ={"K_SERVICE": "conversation-gateway"},
    )
    assert ok_stub_ksvc is False
    assert reason_stub_ksvc is not None
    assert "LLM_MODE=stub" in reason_stub_ksvc

    # Simulated mutated/constructed prod settings with short secret fails guard (names field only)
    prod_short = GatewaySettings(**_prod_kwargs())  # type: ignore[arg-type]
    prod_short.chat_access_code = SecretStr("SHORT-1234")
    ok_short, reason_short = validate_startup_guards(
        prod_short, credential_checker=lambda: True, environ={}
    )
    assert ok_short is False
    assert reason_short is not None
    assert "CHAT_ACCESS_CODE" in reason_short
    assert "SHORT-1234" not in reason_short


@pytest.mark.unit
def test_log_scrubber_redacts_access_code_and_generic_token_headers() -> None:
    event = {
        "event": "test_event",
        "access_code": "TEST-CODE-0000-0000",
        "chat_access_code": "TEST-CODE-0000-0000",
        "x_custom_token": "secret-header-token",
        "X-Api-Secret": "super-secret",
        "client_ip_hash": "a" * 64,
        "result": "invalid",
    }
    cleaned = scrub_pii_processor(None, "info", event)
    assert cleaned["access_code"] == "[REDACTED]"
    assert cleaned["chat_access_code"] == "[REDACTED]"
    assert cleaned["x_custom_token"] == "[REDACTED]"
    assert cleaned["X-Api-Secret"] == "[REDACTED]"
    assert cleaned["client_ip_hash"] == "a" * 64
    assert cleaned["result"] == "invalid"


@pytest.mark.unit
def test_access_code_lockout_evicts_oversized_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    import conversation_gateway.security.access_code as ac_mod

    monkeypatch.setattr(ac_mod, "_MAX_TRACKED_KEYS", 2)
    now = 0.0
    lockout = InMemoryAccessCodeLockout(
        max_failures=1,
        window_seconds=10.0,
        lockout_seconds=10.0,
        monotonic_fn=lambda: now,
    )
    lockout.record_failure("ip-1")
    lockout.record_failure("ip-2")
    # Still active -> evicts oldest key when 3rd arrives
    lockout.record_failure("ip-3")
    assert lockout.check("ip-1").allowed is True
    assert lockout.check("ip-3").allowed is False

    # Advance past lockout/window -> stale entries pruned before adding new key
    now = 25.0
    lockout.record_failure("ip-4")
    assert lockout.check("ip-4").allowed is False
    assert lockout.check("ip-2").allowed is True


@pytest.mark.unit
async def test_request_validation_error_handler_sanitizes_access_code_field() -> None:
    import httpx
    from fastapi import FastAPI

    from conversation_gateway.http.errors import register_exception_handlers

    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/test-validate")
    async def _validate(body: ChatSessionCreateRequest) -> dict[str, bool]:
        return {"ok": bool(body.access_code)}

    @app.get("/test-other")
    async def _other(count: int) -> dict[str, int]:
        return {"count": count}

    secret_too_long = "SECRET-ECHO-CHECK-" + ("X" * 60)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post("/test-validate", json={"access_code": secret_too_long})
        assert resp.status_code == 422
        assert secret_too_long not in resp.text
        assert "SECRET-ECHO-CHECK" not in resp.text
        assert resp.json()["errors"][0]["message"] == "Invalid access code."

        other_resp = await client.get("/test-other?count=not-an-int")
        assert other_resp.status_code == 422
        assert other_resp.json()["errors"][0]["field"] == "query.count"

        # Also cover non-string chat_access_mode rejection cleanly
        with pytest.raises(ValidationError):
            GatewaySettings(**_prod_kwargs(chat_access_mode=123))  # type: ignore[arg-type]
