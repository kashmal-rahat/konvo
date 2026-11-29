"""Parameterized pydantic-settings configuration for scheduling-api."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from riverbend_contracts import DEFAULT_BOOKING_HORIZON_DAYS


def _default_seed_path() -> Path:
    """Locate config/seed/riverbend-seed-data.json relative to repo or container root."""
    candidates = (
        Path("/app/config/seed/riverbend-seed-data.json"),
        Path(__file__).resolve().parents[4] / "config" / "seed" / "riverbend-seed-data.json",
        Path.cwd() / "config" / "seed" / "riverbend-seed-data.json",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[1]


class SchedulingApiSettings(BaseSettings):
    """Fail-safe runtime configuration for scheduling-api (zero hard-coded GCP values)."""

    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    app_env: str = Field(default="production")
    k_service: str | None = Field(default=None, validation_alias="K_SERVICE")

    seed_data_path: Path = Field(default_factory=_default_seed_path)

    database_url: str | None = None
    cloud_sql_instance: str | None = None
    db_iam_user: str | None = None
    scheduling_db_name: str = "scheduling"
    db_statement_timeout_ms: int = Field(default=1000, ge=100, le=30_000)

    slot_token_hmac_key: SecretStr
    appointment_token_hmac_key: SecretStr
    hash_hmac_key: SecretStr

    min_lead_minutes: int = Field(default=60, ge=0)
    # Same env name and default as riverbend_agent: set MAX_BOOKING_HORIZON_DAYS on both services.
    max_booking_horizon_days: int = Field(default=DEFAULT_BOOKING_HORIZON_DAYS, ge=1, le=365)

    trusted_gateway_sa_email: str | None = None
    id_token_audience: str | None = None
    trust_local_gateway_headers: bool = False

    clinic_clock_override: str | None = None

    log_level: str = "INFO"
    google_cloud_project: str | None = None
    otel_exporter: Literal["none", "console", "otlp"] = "none"
    otel_otlp_traces_endpoint: str = "https://telemetry.googleapis.com/v1/traces"
    service_name: str = "scheduling-api"
    release: str = "dev"

    @field_validator(
        "k_service",
        "database_url",
        "cloud_sql_instance",
        "db_iam_user",
        "trusted_gateway_sa_email",
        "id_token_audience",
        "clinic_clock_override",
        "google_cloud_project",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "slot_token_hmac_key",
        "appointment_token_hmac_key",
        "hash_hmac_key",
    )
    @classmethod
    def _require_non_empty_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            msg = "Cryptographic signing key must not be empty."
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _enforce_fail_safe_runtime_guards(self) -> SchedulingApiSettings:
        if not self.is_local:
            if self.clinic_clock_override is not None:
                msg = (
                    "CLINIC_CLOCK_OVERRIDE is forbidden outside APP_ENV=local "
                    "or when K_SERVICE is set."
                )
                raise ValueError(msg)
            if self.trust_local_gateway_headers:
                msg = (
                    "TRUST_LOCAL_GATEWAY_HEADERS is forbidden outside APP_ENV=local "
                    "or when K_SERVICE is set."
                )
                raise ValueError(msg)
            if not self.trusted_gateway_sa_email or not self.id_token_audience:
                msg = (
                    "TRUSTED_GATEWAY_SA_EMAIL and ID_TOKEN_AUDIENCE are required "
                    "outside APP_ENV=local or when K_SERVICE is set."
                )
                raise ValueError(msg)
            if self.otel_exporter == "otlp" and not self.otel_otlp_traces_endpoint.startswith(
                "https://"
            ):
                msg = (
                    "OTEL_OTLP_TRACES_ENDPOINT must use https:// outside APP_ENV=local "
                    "or when K_SERVICE is set."
                )
                raise ValueError(msg)
        if self.clinic_clock_override is not None:
            parsed = self.parsed_clock_override()
            if parsed is None or parsed.tzinfo is None:
                msg = "CLINIC_CLOCK_OVERRIDE must be a timezone-aware ISO-8601 timestamp."
                raise ValueError(msg)
        return self

    @property
    def is_local(self) -> bool:
        """Return True only when APP_ENV=local explicitly AND Cloud Run K_SERVICE is unset."""
        return self.app_env.strip().lower() == "local" and self.k_service is None

    @property
    def require_gateway_auth(self) -> bool:
        """Require verified Google OIDC ID tokens outside local or whenever SA email is set."""
        return (not self.is_local) or bool(self.trusted_gateway_sa_email)

    def parsed_clock_override(self) -> datetime | None:
        """Parse CLINIC_CLOCK_OVERRIDE into a timezone-aware datetime, or None."""
        if self.clinic_clock_override is None:
            return None
        parsed = datetime.fromisoformat(self.clinic_clock_override)
        if parsed.tzinfo is None:
            msg = "CLINIC_CLOCK_OVERRIDE must include a timezone offset."
            raise ValueError(msg)
        return parsed
