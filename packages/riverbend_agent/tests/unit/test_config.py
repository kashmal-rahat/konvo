"""Unit tests for riverbend_agent.config and riverbend_agent.clock."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr, ValidationError

from riverbend_agent.clock import FixedClock, SystemClock
from riverbend_agent.config import AgentSettings


def test_settings_default_to_non_local_production() -> None:
    """APP_ENV defaults to production and requires ID_TOKEN_AUDIENCE outside local."""
    with pytest.raises(ValidationError, match="ID_TOKEN_AUDIENCE"):
        AgentSettings(
            _env_file=None,
            scheduling_api_url="https://scheduling-api.example.run.app",
            hash_hmac_key=SecretStr("secret-key-for-test"),
        )


def test_settings_production_valid_with_required_gcp_security_config() -> None:
    """Production settings succeed when HTTPS, ID_TOKEN_AUDIENCE, and GCP screening vars are set."""
    settings = AgentSettings(
        _env_file=None,
        scheduling_api_url="https://scheduling-api.example.run.app/",
        id_token_audience="https://scheduling-api.example.run.app",
        google_cloud_project="proj-example",
        google_cloud_location="us",
        gcp_region="us-central1",
        model_armor_template_id="riverbend-prompt-shield",
        hash_hmac_key=SecretStr("secret-key-for-test"),
    )
    assert settings.app_env == "production"
    assert not settings.is_local
    assert settings.use_id_token_auth
    assert settings.scheduling_api_url == "https://scheduling-api.example.run.app"
    assert settings.effective_id_token_audience == "https://scheduling-api.example.run.app"


@pytest.mark.parametrize(
    ("omit_field", "expected_env"),
    [
        ("google_cloud_project", "GOOGLE_CLOUD_PROJECT"),
        ("google_cloud_location", "GOOGLE_CLOUD_LOCATION"),
        ("gcp_region", "GCP_REGION"),
        ("model_armor_template_id", "MODEL_ARMOR_TEMPLATE_ID"),
    ],
)
def test_production_requires_gcp_screening_and_model_armor_config(
    omit_field: str,
    expected_env: str,
) -> None:
    """Outside APP_ENV=local (or when K_SERVICE is set), screening/Model Armor vars are required."""
    base: dict[str, object] = {
        "scheduling_api_url": "https://scheduling-api.example.run.app",
        "id_token_audience": "https://scheduling-api.example.run.app",
        "google_cloud_project": "proj-example",
        "google_cloud_location": "us",
        "gcp_region": "us-central1",
        "model_armor_template_id": "riverbend-prompt-shield",
        "hash_hmac_key": SecretStr("secret-key-for-test"),
    }
    del base[omit_field]
    with pytest.raises(ValidationError, match=expected_env):
        AgentSettings(_env_file=None, **base)  # type: ignore[arg-type]

    # Also enforced when APP_ENV=local but Cloud Run K_SERVICE is set
    with pytest.raises(ValidationError, match=expected_env):
        AgentSettings(
            _env_file=None,
            app_env="local",
            k_service="conversation-gateway",
            **base,  # type: ignore[arg-type]
        )


def test_k_service_overrides_local_env() -> None:
    """Whenever Cloud Run K_SERVICE is set, settings treat runtime as non-local."""
    with pytest.raises(ValidationError, match="CLINIC_CLOCK_OVERRIDE"):
        AgentSettings(
            _env_file=None,
            app_env="local",
            k_service="conversation-gateway",
            scheduling_api_url="https://scheduling-api.example.run.app",
            id_token_audience="https://scheduling-api.example.run.app",
            clinic_clock_override="2026-12-01T09:00:00-07:00",
            hash_hmac_key=SecretStr("secret-key-for-test"),
        )


def test_thinking_level_rejects_minimal() -> None:
    """Gemini 4 Hydrogen returns HTTP 400 for MINIMAL thinking level; config must refuse it."""
    with pytest.raises(ValidationError, match="MINIMAL"):
        AgentSettings(
            _env_file=None,
            app_env="local",
            thinking_level="MINIMAL",  # type: ignore[arg-type]
            hash_hmac_key=SecretStr("secret-key-for-test"),
        )


def test_thinking_level_normalizes_lowercase() -> None:
    """Lowercase thinking levels like 'low' normalize cleanly to 'LOW'."""
    settings = AgentSettings(
        _env_file=None,
        app_env="local",
        thinking_level="low",  # type: ignore[arg-type]
        hash_hmac_key=SecretStr("secret-key-for-test"),
    )
    assert settings.thinking_level == "LOW"


def test_invalid_timezone_and_empty_hmac_key_rejected() -> None:
    """Unknown IANA timezone and blank HASH_HMAC_KEY must fail validation."""
    with pytest.raises(ValidationError, match="time zone"):
        AgentSettings(
            _env_file=None,
            app_env="local",
            clinic_time_zone="Mars/Olympus_Mons",
            hash_hmac_key=SecretStr("secret-key-for-test"),
        )
    with pytest.raises(ValidationError, match="empty"):
        AgentSettings(
            _env_file=None,
            app_env="local",
            hash_hmac_key=SecretStr("   "),
        )


def test_naive_clock_override_rejected() -> None:
    """CLINIC_CLOCK_OVERRIDE must include a timezone offset."""
    with pytest.raises(ValidationError, match="timezone"):
        AgentSettings(
            _env_file=None,
            app_env="local",
            clinic_clock_override="2026-12-01T09:00:00",
            hash_hmac_key=SecretStr("secret-key-for-test"),
        )


def test_valid_local_clock_override_parses() -> None:
    """Timezone-aware CLINIC_CLOCK_OVERRIDE parses cleanly in local mode."""
    settings = AgentSettings(
        _env_file=None,
        app_env="local",
        clinic_clock_override="2026-12-01T09:00:00-07:00",
        hash_hmac_key=SecretStr("secret-key-for-test"),
    )
    parsed = settings.parsed_clock_override()
    assert parsed is not None
    assert parsed.tzinfo is not None


def test_production_requires_https_scheduling_api_url() -> None:
    """Outside APP_ENV=local (or when K_SERVICE is set), SCHEDULING_API_URL must use https://."""
    with pytest.raises(ValidationError, match="https://"):
        AgentSettings(
            _env_file=None,
            app_env="production",
            scheduling_api_url="http://scheduling-api.internal",
            id_token_audience="https://scheduling-api.example.run.app",
            hash_hmac_key=SecretStr("secret-key-for-test"),
        )
    with pytest.raises(ValidationError, match="https://"):
        AgentSettings(
            _env_file=None,
            app_env="local",
            k_service="conversation-gateway",
            scheduling_api_url="http://scheduling-api.internal",
            id_token_audience="https://scheduling-api.example.run.app",
            hash_hmac_key=SecretStr("secret-key-for-test"),
        )


def test_clocks_enforce_timezone_awareness() -> None:
    """SystemClock returns UTC; FixedClock rejects naive datetimes and supports set/advance."""
    sys_now = SystemClock().now()
    assert sys_now.tzinfo is not None

    with pytest.raises(ValueError, match="timezone-aware"):
        FixedClock(datetime(2026, 12, 1, 9, 0))  # noqa: DTZ001

    fixed = FixedClock(datetime(2026, 12, 1, 16, 0, tzinfo=UTC))
    fixed.advance(timedelta(minutes=15))
    assert fixed.now() == datetime(2026, 12, 1, 16, 15, tzinfo=UTC)

    new_moment = datetime(2027, 3, 14, 15, 0, tzinfo=UTC)
    fixed.set(new_moment)
    assert fixed.now() == new_moment

    with pytest.raises(ValueError, match="timezone-aware"):
        fixed.set(datetime(2027, 3, 14, 15, 0))  # noqa: DTZ001


def test_capacity_open_seconds_and_priority_paygo_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New resilience & Priority PayGo settings have safe defaults and bounds."""
    monkeypatch.delenv("GEMINI_PRIORITY_PAYGO", raising=False)
    monkeypatch.delenv("CIRCUIT_BREAKER_CAPACITY_OPEN_SECONDS", raising=False)
    default_cfg = AgentSettings(
        _env_file=None,
        app_env="local",
        hash_hmac_key=SecretStr("secret-key-for-test"),
    )
    assert default_cfg.circuit_breaker_capacity_open_seconds == 60.0
    assert default_cfg.gemini_priority_paygo is False

    monkeypatch.setenv("GEMINI_PRIORITY_PAYGO", "true")
    monkeypatch.setenv("CIRCUIT_BREAKER_CAPACITY_OPEN_SECONDS", "45.0")
    env_cfg = AgentSettings(
        _env_file=None,
        app_env="local",
        hash_hmac_key=SecretStr("secret-key-for-test"),
    )
    assert env_cfg.gemini_priority_paygo is True
    assert env_cfg.circuit_breaker_capacity_open_seconds == 45.0

    for bad_seconds in (0.0, -5.0, 600.1):
        with pytest.raises(ValidationError):
            AgentSettings(
                _env_file=None,
                app_env="local",
                circuit_breaker_capacity_open_seconds=bad_seconds,
                hash_hmac_key=SecretStr("secret-key-for-test"),
            )


def test_booking_horizon_defaults_to_shared_value_and_reads_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MAX_BOOKING_HORIZON_DAYS defaults to the contracts value and uses the API's env name."""
    from riverbend_contracts import DEFAULT_BOOKING_HORIZON_DAYS

    base = {
        "_env_file": None,
        "app_env": "local",
        "hash_hmac_key": SecretStr("secret-key-for-test"),
    }
    monkeypatch.delenv("MAX_BOOKING_HORIZON_DAYS", raising=False)
    assert AgentSettings(**base).max_booking_horizon_days == DEFAULT_BOOKING_HORIZON_DAYS  # type: ignore[arg-type]

    monkeypatch.setenv("MAX_BOOKING_HORIZON_DAYS", "45")
    assert AgentSettings(**base).max_booking_horizon_days == 45  # type: ignore[arg-type]

    for bad in ("0", "366"):
        monkeypatch.setenv("MAX_BOOKING_HORIZON_DAYS", bad)
        with pytest.raises(ValidationError):
            AgentSettings(**base)  # type: ignore[arg-type]


def test_screening_budget_defaults_to_the_policy_default() -> None:
    from riverbend_agent.policy.screening import DEFAULT_SCREENING_BUDGET_SECONDS

    settings = AgentSettings(_env_file=None, app_env="local", hash_hmac_key=SecretStr("k" * 32))
    # V7 owner decision 2026-12-15: 4 s budget, hedge at 0.4 s (was 3 s and 1.2 s).
    assert settings.screening_timeout_seconds == DEFAULT_SCREENING_BUDGET_SECONDS == 4.0
    assert settings.screening_hedge_after_seconds == 0.4


def test_screening_hedge_setting_validated_against_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCREENING_HEDGE_AFTER_SECONDS must satisfy 0 < hedge < screening_timeout_seconds."""
    monkeypatch.setenv("SCREENING_HEDGE_AFTER_SECONDS", "1.5")
    settings = AgentSettings(_env_file=None, app_env="local", hash_hmac_key=SecretStr("k" * 32))
    assert settings.screening_hedge_after_seconds == 1.5

    for bad_hedge in (0.0, -0.5, 3.0, 3.5):
        with pytest.raises(ValidationError):
            AgentSettings(
                _env_file=None,
                app_env="local",
                screening_timeout_seconds=3.0,
                screening_hedge_after_seconds=bad_hedge,
                hash_hmac_key=SecretStr("k" * 32),
            )
