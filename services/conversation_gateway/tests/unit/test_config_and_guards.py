"""Unit tests for fail-safe GatewaySettings, credential/BAA guards, and startup validation."""

from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.security.credentials import validate_startup_guards
from riverbend_contracts import DEFAULT_BOOKING_HORIZON_DAYS


def _prod_base_kwargs() -> dict[str, object]:
    return {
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


def _local_stub_kwargs() -> dict[str, object]:
    return {
        "app_env": "local",
        "llm_mode": "stub",
        "scheduling_api_url": "http://localhost:8001",
        "hash_hmac_key": "test-hash-hmac-key",
        "session_cookie_key": "test-session-cookie-key",
        "client_ip_mode": "local_peer",
    }


@pytest.mark.unit
def test_app_env_defaults_to_non_local_and_rejects_stub() -> None:
    kwargs = _prod_base_kwargs()
    kwargs.pop("app_env")
    settings = GatewaySettings(**kwargs)  # type: ignore[arg-type]
    assert settings.app_env == "production"
    assert not settings.is_local

    with pytest.raises(ValidationError, match="LLM_MODE=stub"):
        GatewaySettings(
            llm_mode=LlmMode.STUB,
            hash_hmac_key=SecretStr("test-hash-hmac-key"),
            session_cookie_key=SecretStr("test-session-cookie-key"),
        )


@pytest.mark.unit
def test_k_service_set_refuses_stub_even_with_app_env_local() -> None:
    kwargs = _local_stub_kwargs()
    kwargs["k_service"] = "conversation-gateway"
    with pytest.raises(ValidationError, match="LLM_MODE=stub"):
        GatewaySettings(**kwargs)  # type: ignore[arg-type]


@pytest.mark.unit
def test_explicit_local_allows_stub_when_k_service_unset() -> None:
    settings = GatewaySettings(**_local_stub_kwargs())  # type: ignore[arg-type]
    assert settings.is_local is True
    assert settings.llm_mode == LlmMode.STUB
    assert settings.client_ip_mode == ClientIpMode.LOCAL_PEER


@pytest.mark.unit
def test_production_refuses_non_enterprise_or_google_api_key() -> None:
    kwargs = _prod_base_kwargs()
    kwargs["google_genai_use_enterprise"] = False
    with pytest.raises(ValidationError, match="GOOGLE_GENAI_USE_ENTERPRISE"):
        GatewaySettings(**kwargs)  # type: ignore[arg-type]

    kwargs2 = _prod_base_kwargs()
    kwargs2["google_api_key"] = "AIza-fake-dev-key"
    with pytest.raises(ValidationError, match="GOOGLE_API_KEY"):
        GatewaySettings(**kwargs2)  # type: ignore[arg-type]


@pytest.mark.unit
def test_production_requires_gcp_fields_https_and_non_local_ip_mode() -> None:
    kwargs = _prod_base_kwargs()
    kwargs["google_cloud_project"] = None
    with pytest.raises(ValidationError, match="GOOGLE_CLOUD_PROJECT"):
        GatewaySettings(**kwargs)  # type: ignore[arg-type]

    kwargs2 = _prod_base_kwargs()
    kwargs2["scheduling_api_url"] = "http://scheduling-api.internal.example"
    with pytest.raises(ValidationError, match="https://"):
        GatewaySettings(**kwargs2)  # type: ignore[arg-type]

    kwargs3 = _prod_base_kwargs()
    kwargs3["client_ip_mode"] = "local_peer"
    with pytest.raises(ValidationError, match="CLIENT_IP_MODE"):
        GatewaySettings(**kwargs3)  # type: ignore[arg-type]


@pytest.mark.unit
def test_validate_startup_guards_fails_when_credentials_missing_outside_local() -> None:
    settings = GatewaySettings(**_prod_base_kwargs())  # type: ignore[arg-type]

    ok, reason = validate_startup_guards(
        settings,
        credential_checker=lambda: False,
        environ={},
    )
    assert ok is False
    assert reason is not None
    assert "credentials" in reason.lower()

    ok_key, reason_key = validate_startup_guards(
        settings,
        credential_checker=lambda: True,
        environ={"GOOGLE_API_KEY": "leaked-env-key"},
    )
    assert ok_key is False
    assert reason_key is not None
    assert "GOOGLE_API_KEY" in reason_key

    ok_good, reason_good = validate_startup_guards(
        settings,
        credential_checker=lambda: True,
        environ={},
    )
    assert ok_good is True
    assert reason_good is None


@pytest.mark.unit
def test_wildcard_cors_origin_rejected() -> None:
    kwargs = _prod_base_kwargs()
    kwargs["cors_allowed_origins"] = ["*"]
    with pytest.raises(ValidationError, match="Wildcard"):
        GatewaySettings(**kwargs)  # type: ignore[arg-type]

    kwargs2 = _prod_base_kwargs()
    kwargs2["cors_allowed_origins"] = "https://chat.example, *"
    with pytest.raises(ValidationError, match="Wildcard"):
        GatewaySettings(**kwargs2)  # type: ignore[arg-type]


@pytest.mark.unit
def test_validate_startup_guards_allows_local_stub_without_gcp_credentials() -> None:
    settings = GatewaySettings(**_local_stub_kwargs())  # type: ignore[arg-type]
    ok, reason = validate_startup_guards(
        settings,
        credential_checker=lambda: False,
        environ={},
    )
    assert ok is True
    assert reason is None


@pytest.mark.unit
def test_cors_allowed_origins_env_parses_csv_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("LLM_MODE", "stub")
    monkeypatch.setenv("HASH_HMAC_KEY", "test-hash-key")
    monkeypatch.setenv("SESSION_COOKIE_KEY", "test-cookie-key")
    monkeypatch.setenv(
        "CORS_ALLOWED_ORIGINS",
        "http://localhost:8000, http://127.0.0.1:8000/",
    )
    s_csv = GatewaySettings()
    assert s_csv.cors_allowed_origins == ["http://localhost:8000", "http://127.0.0.1:8000"]

    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", '["http://localhost:5173/"]')
    s_json = GatewaySettings()
    assert s_json.cors_allowed_origins == ["http://localhost:5173"]

    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "[not-valid-json")
    with pytest.raises(ValidationError, match="CORS_ALLOWED_ORIGINS"):
        GatewaySettings()


@pytest.mark.unit
def test_gateway_settings_project_priority_paygo_and_capacity_open_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("LLM_MODE", "stub")
    monkeypatch.setenv("HASH_HMAC_KEY", "test-hash-key")
    monkeypatch.setenv("SESSION_COOKIE_KEY", "test-cookie-key")
    monkeypatch.setenv("GEMINI_PRIORITY_PAYGO", "true")
    monkeypatch.setenv("CIRCUIT_BREAKER_CAPACITY_OPEN_SECONDS", "45.0")
    monkeypatch.setenv("MAX_BOOKING_HORIZON_DAYS", "30")

    gw_settings = GatewaySettings()
    assert gw_settings.gemini_priority_paygo is True
    assert gw_settings.circuit_breaker_capacity_open_seconds == 45.0
    assert gw_settings.max_booking_horizon_days == 30
    agent_settings = gw_settings.to_agent_settings()
    assert agent_settings.gemini_priority_paygo is True
    assert agent_settings.circuit_breaker_capacity_open_seconds == 45.0
    assert agent_settings.max_booking_horizon_days == 30

    monkeypatch.delenv("MAX_BOOKING_HORIZON_DAYS")
    assert GatewaySettings().max_booking_horizon_days == DEFAULT_BOOKING_HORIZON_DAYS
    # Screening budget default comes from the policy constant (M9 smoke finding).
    assert GatewaySettings().screening_timeout_seconds == 3.0
    assert GatewaySettings().to_agent_settings().screening_timeout_seconds == 3.0
    assert GatewaySettings().screening_hedge_after_seconds == 1.2
    assert GatewaySettings().to_agent_settings().screening_hedge_after_seconds == 1.2

    monkeypatch.setenv("SCREENING_HEDGE_AFTER_SECONDS", "0.9")
    assert GatewaySettings().to_agent_settings().screening_hedge_after_seconds == 0.9

    monkeypatch.setenv("SCREENING_HEDGE_AFTER_SECONDS", "3.0")
    with pytest.raises(ValidationError, match="SCREENING_HEDGE_AFTER_SECONDS"):
        GatewaySettings()


@pytest.mark.unit
def test_voice_settings_defaults_and_agent_projection() -> None:
    """V4.2: GatewaySettings exposes §5.6 voice settings and projects agent ones."""
    kwargs = _prod_base_kwargs()
    settings = GatewaySettings(**kwargs)  # type: ignore[arg-type]
    assert settings.voice_enabled is False
    assert settings.voice_max_call_seconds == 600
    assert settings.voice_max_calls_per_instance == 4
    assert settings.voice_max_calls_per_session_per_day == 3
    assert settings.voice_max_minutes_per_session_per_day == 20
    assert settings.voice_max_minutes_per_day == 300

    assert settings.voice_text_model == "gemini-3.5-flash-lite"
    assert settings.voice_fallback_model == "gemini-3.5-flash-lite"
    assert settings.voice_stt_model == "gemini-3.5-transcribe-live"
    assert settings.voice_tts_model == "gemini-3.8-flash-lite-tts"
    assert settings.voice_text_location == "global"
    assert settings.voice_stt_location == "global"
    assert settings.voice_tts_location == "global"
    assert settings.voice_tts_voice == "Kore"
    assert settings.voice_first_token_timeout_seconds == 3.0
    assert settings.voice_fallback_first_token_timeout_seconds == 6.0
    assert settings.voice_reply_deadline_seconds == 9.0
    assert settings.voice_circuit_open_seconds == 15.0
    assert settings.voice_max_turns == 80
    assert settings.voice_resume_seconds == 2.5
    assert settings.voice_silence_prompt_seconds == 8.0
    assert settings.voice_silence_end_seconds == 8.0

    custom = GatewaySettings(
        **{
            **kwargs,
            "voice_enabled": True,
            "voice_text_model": "custom-voice-text",
            "voice_fallback_model": "custom-voice-fallback",
            "voice_stt_model": "custom-stt",
            "voice_tts_model": "custom-tts",
            "voice_text_location": "us",
            "voice_stt_location": "us",
            "voice_tts_location": "us",
            "voice_tts_voice": "Aoede",
            "voice_first_token_timeout_seconds": 4.0,
            "voice_fallback_first_token_timeout_seconds": 7.0,
            "voice_reply_deadline_seconds": 10.0,
            "voice_circuit_open_seconds": 20.0,
            "voice_max_turns": 60,
            "voice_resume_seconds": 3.0,
            "voice_silence_prompt_seconds": 9.0,
            "voice_silence_end_seconds": 11.0,
        }  # type: ignore[arg-type]
    )
    projected = custom.to_agent_settings()
    assert projected.voice_text_model == "custom-voice-text"
    assert projected.voice_fallback_model == "custom-voice-fallback"
    assert projected.voice_stt_model == "custom-stt"
    assert projected.voice_tts_model == "custom-tts"
    assert projected.voice_text_location == "us"
    assert projected.voice_stt_location == "us"
    assert projected.voice_tts_location == "us"
    assert projected.voice_tts_voice == "Aoede"
    assert projected.voice_first_token_timeout_seconds == 4.0
    assert projected.voice_fallback_first_token_timeout_seconds == 7.0
    assert projected.voice_reply_deadline_seconds == 10.0
    assert projected.voice_circuit_open_seconds == 20.0
    assert projected.voice_max_turns == 60
    assert projected.voice_resume_seconds == 3.0
    assert projected.voice_silence_prompt_seconds == 9.0
    assert projected.voice_silence_end_seconds == 11.0


@pytest.mark.unit
def test_voice_enabled_refuses_stub_and_missing_screeners_outside_local() -> None:
    """V4.2 §1: Refuse to start when voice is on with LLM_MODE=stub or missing screeners."""
    stub_kwargs = _local_stub_kwargs()
    stub_kwargs["voice_enabled"] = True
    with pytest.raises(ValidationError, match="VOICE_ENABLED"):
        GatewaySettings(**stub_kwargs)  # type: ignore[arg-type]

    # Mutated settings are also caught by validate_startup_guards.
    local_stub = GatewaySettings(**_local_stub_kwargs())  # type: ignore[arg-type]
    local_stub.voice_enabled = True
    ok, reason = validate_startup_guards(local_stub, credential_checker=lambda: True, environ={})
    assert ok is False
    assert reason is not None
    assert "VOICE_ENABLED" in reason

    # Outside local, missing Model Armor or classifier settings are refused.
    for missing_field in ("model_armor_template_id", "google_cloud_location", "gcp_region"):
        prod_kwargs = _prod_base_kwargs()
        prod_kwargs["voice_enabled"] = True
        prod_kwargs[missing_field] = None
        with pytest.raises(ValidationError, match=missing_field.upper()):
            GatewaySettings(**prod_kwargs)  # type: ignore[arg-type]

    # Voice reply deadline must still exceed screening timeout.
    deadline_kwargs = _prod_base_kwargs()
    deadline_kwargs["voice_enabled"] = True
    deadline_kwargs["voice_reply_deadline_seconds"] = 3.0
    deadline_kwargs["screening_timeout_seconds"] = 3.0
    with pytest.raises(ValidationError, match="VOICE_REPLY_DEADLINE_SECONDS"):
        GatewaySettings(**deadline_kwargs)  # type: ignore[arg-type]


@pytest.mark.unit
def test_gateway_main_passes_voice_websocket_uvicorn_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V4.2 §6: main() passes ws_max_size=8192 and ws_per_message_deflate=False to uvicorn."""
    from fastapi import FastAPI

    from conversation_gateway import main as gw_main

    uvicorn_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        gw_main,
        "GatewaySettings",
        lambda: GatewaySettings(**_local_stub_kwargs()),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(gw_main, "create_app", lambda settings, use_postgres: FastAPI())
    monkeypatch.setattr(
        "conversation_gateway.main.uvicorn.run",
        lambda app, **kw: uvicorn_calls.append(kw),
    )

    gw_main.main()
    assert len(uvicorn_calls) == 1
    assert uvicorn_calls[0]["ws_max_size"] == 8192
    assert uvicorn_calls[0]["ws_per_message_deflate"] is False
