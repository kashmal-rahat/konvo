"""Parameterized pydantic-settings configuration for riverbend_agent."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from riverbend_agent.policy.screening import DEFAULT_SCREENING_BUDGET_SECONDS
from riverbend_contracts import DEFAULT_BOOKING_HORIZON_DAYS

ThinkingLevelName = Literal["LOW", "MEDIUM", "HIGH"]
# V7 owner decision 2026-12-15: hedge at 0.4 s (was 1.2 s), so both requests have most of the
# budget; typical live classifier requests took about 1.6 s.
DEFAULT_SCREENING_HEDGE_AFTER_SECONDS = 0.4


class AgentSettings(BaseSettings):
    """Fail-safe runtime configuration for riverbend_agent (zero hard-coded GCP values)."""

    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    app_env: str = Field(default="production")
    k_service: str | None = Field(default=None, validation_alias="K_SERVICE")

    agent_model: str = Field(default="gemini-4-hydrogen", min_length=1)
    agent_fallback_model: str = Field(default="gemini-3.8-flash", min_length=1)
    screen_model: str = Field(default="gemini-3.5-flash-lite", min_length=1)
    thinking_level: ThinkingLevelName = Field(default="LOW")
    gemini_priority_paygo: bool = Field(default=False)

    google_cloud_project: str | None = None
    google_cloud_location: str | None = None
    # Location for the safety classifier's hedge and retry requests (same model), so a slowdown
    # at GOOGLE_CLOUD_LOCATION can fail over (V7 owner decision 2026-12-15). Empty turns it off.
    screen_fallback_location: str | None = Field(default="us")
    gcp_region: str | None = None
    model_armor_template_id: str | None = None

    scheduling_api_url: str = Field(default="http://localhost:8001", min_length=1)
    id_token_audience: str | None = None

    hash_hmac_key: SecretStr

    clinic_time_zone: str = Field(default="America/Denver", min_length=1)
    clinic_clock_override: str | None = None
    # Booking window shown to the model; same env name and default as scheduling-api.
    max_booking_horizon_days: int = Field(default=DEFAULT_BOOKING_HORIZON_DAYS, ge=1, le=365)

    tool_timeout_seconds: float = Field(default=3.0, gt=0.0, le=30.0)
    screening_timeout_seconds: float = Field(
        default=DEFAULT_SCREENING_BUDGET_SECONDS, gt=0.0, le=5.0
    )
    screening_hedge_after_seconds: float = Field(
        default=DEFAULT_SCREENING_HEDGE_AFTER_SECONDS, gt=0.0, lt=5.0
    )
    first_token_timeout_seconds: float = Field(default=8.0, gt=0.0, le=30.0)
    turn_timeout_seconds: float = Field(default=30.0, gt=0.0, le=40.0)
    commit_grace_timeout_seconds: float = Field(default=5.0, gt=0.0, le=10.0)
    commit_reconcile_poll_seconds: float = Field(default=0.2, gt=0.0, le=2.0)

    circuit_breaker_failure_threshold: int = Field(default=5, ge=1, le=20)
    circuit_breaker_window_seconds: float = Field(default=60.0, gt=0.0, le=600.0)
    circuit_breaker_open_seconds: float = Field(default=120.0, gt=0.0, le=600.0)
    circuit_breaker_capacity_open_seconds: float = Field(default=60.0, gt=0.0, le=600.0)

    max_turns_per_session: int = Field(default=40, ge=1, le=200)
    max_llm_calls_per_turn: int = Field(default=8, ge=1, le=25)

    read_max_retries: int = Field(default=2, ge=0, le=5)
    mutation_max_retries: int = Field(default=1, ge=0, le=3)
    pending_action_ttl_minutes: int = Field(default=10, ge=1, le=30)
    max_verification_failures_before_handoff: int = Field(default=3, ge=1, le=10)

    # Voice cascade settings (ADR-012, docs/history/voice-plan/README.md §5.6)
    voice_text_model: str = Field(default="gemini-3.5-flash-lite", min_length=1)
    voice_fallback_model: str = Field(default="gemini-3.5-flash-lite", min_length=1)
    voice_stt_model: str = Field(default="gemini-3.5-transcribe-live", min_length=1)
    voice_tts_model: str = Field(default="gemini-3.8-flash-lite-tts", min_length=1)
    voice_text_location: str = Field(default="global", min_length=1)
    voice_stt_location: str = Field(default="global", min_length=1)
    voice_tts_location: str = Field(default="global", min_length=1)
    voice_tts_voice: str = Field(default="Kore", min_length=1)
    voice_first_token_timeout_seconds: float = Field(default=3.0, gt=0.0, le=30.0)
    voice_fallback_first_token_timeout_seconds: float = Field(default=6.0, gt=0.0, le=30.0)
    voice_reply_deadline_seconds: float = Field(default=9.0, gt=0.0, le=30.0)
    voice_circuit_open_seconds: float = Field(default=15.0, gt=0.0, le=600.0)
    voice_max_turns: int = Field(default=80, ge=1, le=500)
    voice_resume_seconds: float = Field(default=2.5, gt=0.0, le=30.0)
    voice_silence_prompt_seconds: float = Field(default=8.0, gt=0.0, le=60.0)
    voice_silence_end_seconds: float = Field(default=8.0, gt=0.0, le=60.0)
    voice_phrase_bank_min_interval_seconds: float = Field(default=4.0, ge=0.0, le=60.0)

    @field_validator(
        "k_service",
        "google_cloud_project",
        "google_cloud_location",
        "screen_fallback_location",
        "gcp_region",
        "model_armor_template_id",
        "id_token_audience",
        "clinic_clock_override",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("thinking_level", mode="before")
    @classmethod
    def _validate_thinking_level(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip().upper()
            if normalized == "MINIMAL":
                msg = (
                    "thinking_level=MINIMAL is forbidden "
                    "(Gemini 4 Hydrogen returns HTTP 400 for MINIMAL; use LOW, MEDIUM, or HIGH)."
                )
                raise ValueError(msg)
            return normalized
        return value

    @field_validator("scheduling_api_url")
    @classmethod
    def _validate_api_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            msg = "SCHEDULING_API_URL must start with http:// or https://."
            raise ValueError(msg)
        return cleaned

    @field_validator("hash_hmac_key")
    @classmethod
    def _require_non_empty_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            msg = "HASH_HMAC_KEY must not be empty."
            raise ValueError(msg)
        return value

    @field_validator("clinic_time_zone")
    @classmethod
    def _validate_time_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            msg = f"Unknown IANA time zone: {value!r}"
            raise ValueError(msg) from exc
        return value

    @model_validator(mode="after")
    def _validate_voice_reply_deadline(self) -> AgentSettings:
        if self.voice_reply_deadline_seconds <= self.screening_timeout_seconds:
            msg = "VOICE_REPLY_DEADLINE_SECONDS must be greater than SCREENING_TIMEOUT_SECONDS."
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _enforce_fail_safe_runtime_guards(self) -> AgentSettings:  # noqa: C901
        if not (0.0 < self.screening_hedge_after_seconds < self.screening_timeout_seconds):
            msg = (
                "SCREENING_HEDGE_AFTER_SECONDS must be strictly between 0 and "
                "SCREENING_TIMEOUT_SECONDS."
            )
            raise ValueError(msg)
        if not self.is_local:
            if not self.scheduling_api_url.startswith("https://"):
                msg = (
                    "SCHEDULING_API_URL must use https:// outside APP_ENV=local "
                    "or when K_SERVICE is set."
                )
                raise ValueError(msg)
            if self.clinic_clock_override is not None:
                msg = (
                    "CLINIC_CLOCK_OVERRIDE is forbidden outside APP_ENV=local "
                    "or when K_SERVICE is set."
                )
                raise ValueError(msg)
            if not self.id_token_audience:
                msg = (
                    "ID_TOKEN_AUDIENCE is required outside APP_ENV=local or when K_SERVICE is set."
                )
                raise ValueError(msg)
            missing_gcp: list[str] = []
            if not self.google_cloud_project:
                missing_gcp.append("GOOGLE_CLOUD_PROJECT")
            if not self.google_cloud_location:
                missing_gcp.append("GOOGLE_CLOUD_LOCATION")
            if not self.gcp_region:
                missing_gcp.append("GCP_REGION")
            if not self.model_armor_template_id:
                missing_gcp.append("MODEL_ARMOR_TEMPLATE_ID")
            if missing_gcp:
                joined = ", ".join(missing_gcp)
                msg = (
                    f"{joined} required outside APP_ENV=local or when K_SERVICE is set "
                    "(never silently fall back to no-op screening/Model Armor)."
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
    def use_id_token_auth(self) -> bool:
        """Use Google OIDC ID tokens outside local or whenever ID_TOKEN_AUDIENCE is configured."""
        return (not self.is_local) or bool(self.id_token_audience)

    @property
    def effective_id_token_audience(self) -> str:
        """Return the configured ID-token audience, defaulting to SCHEDULING_API_URL."""
        return self.id_token_audience or self.scheduling_api_url

    def parsed_clock_override(self) -> datetime | None:
        """Parse CLINIC_CLOCK_OVERRIDE into a timezone-aware datetime, or None."""
        if self.clinic_clock_override is None:
            return None
        parsed = datetime.fromisoformat(self.clinic_clock_override)
        if parsed.tzinfo is None:
            msg = "CLINIC_CLOCK_OVERRIDE must include a timezone offset."
            raise ValueError(msg)
        return parsed
