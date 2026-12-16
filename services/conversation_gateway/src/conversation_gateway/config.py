"""Fail-safe pydantic-settings configuration for conversation-gateway."""

from __future__ import annotations

import json
import os
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from riverbend_agent.config import (
    DEFAULT_SCREENING_HEDGE_AFTER_SECONDS,
    AgentSettings,
    ThinkingLevelName,
)
from riverbend_agent.policy.screening import DEFAULT_SCREENING_BUDGET_SECONDS
from riverbend_contracts import DEFAULT_BOOKING_HORIZON_DAYS


class LlmMode(StrEnum):
    """Supported LLM execution modes (stub allowed ONLY in explicit local non-Cloud-Run mode)."""

    LIVE = "live"
    STUB = "stub"


class VoiceSpeechMode(StrEnum):
    """Voice STT/TTS mode (fake allowed ONLY with APP_ENV=local, LLM_MODE=stub, no K_SERVICE)."""

    LIVE = "live"
    FAKE = "fake"


class ClientIpMode(StrEnum):
    """Authentic client IP extraction strategy for X-Forwarded-For."""

    DIRECT_CLOUD_RUN = "direct_cloud_run"
    EXTERNAL_LB = "external_lb"
    LOCAL_PEER = "local_peer"


def _default_seed_data_path() -> str:
    # services/conversation_gateway/src/conversation_gateway/config.py -> repo root is parents[4]
    candidate = Path(__file__).resolve().parents[4] / "config" / "seed" / "riverbend-seed-data.json"
    if candidate.exists():
        return str(candidate)
    return "/app/config/seed/riverbend-seed-data.json"


class GatewaySettings(BaseSettings):
    """Fail-safe runtime configuration for conversation-gateway (zero hard-coded GCP values)."""

    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    service_name: str = Field(default="conversation-gateway", min_length=1)
    release: str = Field(default="0.1.0", min_length=1)
    adk_app_name: str = Field(default="riverbend_gateway", min_length=1)

    # Code ALWAYS defaults to non-local production posture.
    app_env: str = Field(default="production")
    k_service: str | None = Field(default=None, validation_alias="K_SERVICE")
    llm_mode: LlmMode = Field(default=LlmMode.LIVE)

    # GCP & Model configuration (parameterized, never hard-coded)
    google_cloud_project: str | None = None
    google_cloud_location: str | None = None
    gcp_region: str | None = None
    google_genai_use_enterprise: bool = Field(default=True)
    google_api_key: SecretStr | None = Field(default=None, validation_alias="GOOGLE_API_KEY")
    gemini_api_key: SecretStr | None = Field(default=None, validation_alias="GEMINI_API_KEY")

    agent_model: str = Field(default="gemini-4-hydrogen", min_length=1)
    agent_fallback_model: str = Field(default="gemini-3.8-flash", min_length=1)
    screen_model: str = Field(default="gemini-3.5-flash-lite", min_length=1)
    thinking_level: ThinkingLevelName = Field(default="LOW")
    gemini_priority_paygo: bool = Field(default=False)
    model_armor_template_id: str | None = None

    # Database (Cloud SQL IAM auth in GCP; SESSION_DATABASE_URL / DATABASE_URL locally)
    session_database_url: str | None = None
    database_url: str | None = None
    cloud_sql_instance: str | None = None
    db_iam_user: str | None = None
    session_db_name: str = Field(default="agent_sessions", min_length=1)
    db_statement_timeout_ms: int = Field(default=5000, ge=500, le=30_000)

    # Downstream scheduling-api
    scheduling_api_url: str = Field(default="http://localhost:8001", min_length=1)
    id_token_audience: str | None = None

    # Cryptographic keys (Secret Manager in GCP)
    hash_hmac_key: SecretStr
    session_cookie_key: SecretStr

    # Session, lease, timeout & rate-limit settings
    client_ip_mode: ClientIpMode = Field(default=ClientIpMode.DIRECT_CLOUD_RUN)
    cors_allowed_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)
    cookie_secure: bool = Field(default=True)
    idle_timeout_seconds: int = Field(default=900, ge=60, le=3600)
    session_retention_days: int = Field(default=30, ge=1, le=365)

    session_lock_ttl_seconds: float = Field(default=45.0, gt=5.0, le=120.0)
    session_lock_retry_seconds: float = Field(default=0.2, gt=0.005, le=2.0)
    session_lock_wait_timeout_seconds: float = Field(default=2.0, gt=0.05, le=10.0)

    turn_timeout_seconds: float = Field(default=30.0, gt=0.05, le=40.0)
    commit_grace_timeout_seconds: float = Field(default=5.0, gt=0.1, le=10.0)
    commit_reconcile_poll_seconds: float = Field(default=0.2, gt=0.005, le=2.0)
    tool_timeout_seconds: float = Field(default=3.0, gt=0.1, le=30.0)
    screening_timeout_seconds: float = Field(
        default=DEFAULT_SCREENING_BUDGET_SECONDS, gt=0.05, le=5.0
    )
    screening_hedge_after_seconds: float = Field(
        default=DEFAULT_SCREENING_HEDGE_AFTER_SECONDS, gt=0.0, lt=5.0
    )
    first_token_timeout_seconds: float = Field(default=8.0, gt=0.1, le=30.0)
    circuit_breaker_capacity_open_seconds: float = Field(default=60.0, gt=0.0, le=600.0)

    rate_limit_sessions_per_minute: int = Field(default=30, ge=1, le=1000)
    rate_limit_messages_per_minute: int = Field(default=60, ge=1, le=2000)

    # Shared chat access code gate (ADR-011: required by default; disabled must be explicit)
    chat_access_mode: Literal["required", "disabled"] = Field(default="required")
    chat_access_code: SecretStr | None = Field(default=None)

    # Voice gateway & cascade settings (ADR-012, docs/history/voice-plan/README.md §5.6)
    voice_enabled: bool = Field(default=False)
    voice_speech_mode: VoiceSpeechMode = Field(default=VoiceSpeechMode.LIVE)
    voice_max_call_seconds: int = Field(default=600, ge=1, le=3600)
    voice_max_calls_per_instance: int = Field(default=4, ge=1, le=100)
    voice_max_calls_per_session_per_day: int = Field(default=3, ge=1, le=100)
    voice_max_minutes_per_session_per_day: int = Field(default=20, ge=1, le=1440)
    voice_max_minutes_per_day: int = Field(default=300, ge=1, le=100_000)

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

    # Same-origin static widget serving and static clinic catalog (degraded mode)
    widget_dist_dir: str | None = None
    seed_data_path: str = Field(default_factory=_default_seed_data_path)

    # Clinic clock & observability
    clinic_time_zone: str = Field(default="America/Denver", min_length=1)
    clinic_clock_override: str | None = None
    # Booking window shown to the model; same env name and default as scheduling-api.
    max_booking_horizon_days: int = Field(default=DEFAULT_BOOKING_HORIZON_DAYS, ge=1, le=365)
    log_level: str = Field(default="INFO")
    otel_exporter: Literal["none", "console", "otlp"] = Field(default="none")
    otel_otlp_traces_endpoint: str = Field(
        default="https://telemetry.googleapis.com/v1/traces",
        min_length=1,
    )
    port: int = Field(default=8000, ge=1, le=65535)

    @field_validator(
        "k_service",
        "google_cloud_project",
        "google_cloud_location",
        "gcp_region",
        "model_armor_template_id",
        "session_database_url",
        "database_url",
        "cloud_sql_instance",
        "db_iam_user",
        "id_token_audience",
        "widget_dist_dir",
        "clinic_clock_override",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("google_api_key", "gemini_api_key", "chat_access_code", mode="before")
    @classmethod
    def _empty_secret_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("chat_access_mode", mode="before")
    @classmethod
    def _normalize_chat_access_mode(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    decoded = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    msg = "CORS_ALLOWED_ORIGINS must be a valid JSON array or comma-separated list."
                    raise ValueError(msg) from exc
                parsed = [str(item).strip().rstrip("/") for item in decoded if str(item).strip()]
            else:
                parsed = [item.strip().rstrip("/") for item in stripped.split(",") if item.strip()]
            if any(item == "*" for item in parsed):
                msg = "Wildcard '*' is forbidden in CORS_ALLOWED_ORIGINS with credentials."
                raise ValueError(msg)
            return parsed
        if isinstance(value, list):
            parsed_list = [str(item).strip().rstrip("/") for item in value if str(item).strip()]
            if any(item == "*" for item in parsed_list):
                msg = "Wildcard '*' is forbidden in CORS_ALLOWED_ORIGINS with credentials."
                raise ValueError(msg)
            return parsed_list
        return value

    @field_validator("thinking_level", mode="before")
    @classmethod
    def _validate_thinking_level(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip().upper()
            if normalized == "MINIMAL":
                msg = "thinking_level=MINIMAL is forbidden on Gemini 4 Hydrogen."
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

    @field_validator("hash_hmac_key", "session_cookie_key")
    @classmethod
    def _require_non_empty_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            msg = "Cryptographic secret must not be empty."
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
    def _enforce_fail_safe_guards(self) -> GatewaySettings:  # noqa: C901, PLR0915
        if self.llm_mode == LlmMode.STUB and not self.is_local:
            msg = (
                "LLM_MODE=stub is strictly forbidden outside explicit APP_ENV=local "
                "or whenever Cloud Run K_SERVICE is set."
            )
            raise ValueError(msg)

        # Lease must strictly outlive turn budget + commit grace + 5 s state-persistence budget.
        min_required_ttl = self.turn_timeout_seconds + self.commit_grace_timeout_seconds + 5.0
        if min_required_ttl >= self.session_lock_ttl_seconds:
            msg = (
                "session_lock_ttl_seconds must strictly exceed "
                "turn_timeout_seconds + commit_grace_timeout_seconds + 5 s."
            )
            raise ValueError(msg)

        if not (0.0 < self.screening_hedge_after_seconds < self.screening_timeout_seconds):
            msg = (
                "SCREENING_HEDGE_AFTER_SECONDS must be strictly between 0 and "
                "SCREENING_TIMEOUT_SECONDS."
            )
            raise ValueError(msg)

        if not self.is_local:
            if not self.google_genai_use_enterprise:
                msg = (
                    "GOOGLE_GENAI_USE_ENTERPRISE must be true outside APP_ENV=local "
                    "or when K_SERVICE is set (HIPAA BAA requires Vertex AI / Agent Platform)."
                )
                raise ValueError(msg)
            if self.google_api_key is not None and self.google_api_key.get_secret_value().strip():
                msg = (
                    "GOOGLE_API_KEY is forbidden outside APP_ENV=local or when K_SERVICE is set "
                    "(patient data must never route to the non-BAA Gemini Developer API)."
                )
                raise ValueError(msg)
            if self.gemini_api_key is not None and self.gemini_api_key.get_secret_value().strip():
                msg = (
                    "GEMINI_API_KEY is forbidden outside APP_ENV=local or when K_SERVICE is set "
                    "(patient data must never route to the non-BAA Gemini Developer API)."
                )
                raise ValueError(msg)
            if not self.cookie_secure:
                msg = "cookie_secure must be true outside APP_ENV=local or when K_SERVICE is set."
                raise ValueError(msg)
            if not self.scheduling_api_url.startswith("https://"):
                msg = (
                    "SCHEDULING_API_URL must use https:// outside APP_ENV=local "
                    "or when K_SERVICE is set."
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
            if self.client_ip_mode == ClientIpMode.LOCAL_PEER:
                msg = (
                    "CLIENT_IP_MODE=local_peer is forbidden outside APP_ENV=local "
                    "or when K_SERVICE is set."
                )
                raise ValueError(msg)
            if self.clinic_clock_override is not None:
                msg = (
                    "CLINIC_CLOCK_OVERRIDE is forbidden outside APP_ENV=local "
                    "or when K_SERVICE is set."
                )
                raise ValueError(msg)
            missing: list[str] = []
            if not self.id_token_audience:
                missing.append("ID_TOKEN_AUDIENCE")
            if not self.google_cloud_project:
                missing.append("GOOGLE_CLOUD_PROJECT")
            if not self.google_cloud_location:
                missing.append("GOOGLE_CLOUD_LOCATION")
            if not self.gcp_region:
                missing.append("GCP_REGION")
            if not self.model_armor_template_id:
                missing.append("MODEL_ARMOR_TEMPLATE_ID")
            if missing:
                joined = ", ".join(missing)
                msg = f"{joined} required outside APP_ENV=local or when K_SERVICE is set."
                raise ValueError(msg)
            if self.chat_access_mode == "required":
                from conversation_gateway.security.access_code import (
                    MIN_ACCESS_CODE_LENGTH,
                    normalize_access_code,
                )

                raw_access_code = (
                    self.chat_access_code.get_secret_value()
                    if self.chat_access_code is not None
                    else ""
                )
                if len(normalize_access_code(raw_access_code)) < MIN_ACCESS_CODE_LENGTH:
                    msg = (
                        "CHAT_ACCESS_CODE is required and must be at least 12 characters "
                        "after normalisation when CHAT_ACCESS_MODE=required outside "
                        "APP_ENV=local or when K_SERVICE is set."
                    )
                    raise ValueError(msg)

        if self.clinic_clock_override is not None:
            parsed = self.parsed_clock_override()
            if parsed is None or parsed.tzinfo is None:
                msg = "CLINIC_CLOCK_OVERRIDE must be a timezone-aware ISO-8601 timestamp."
                raise ValueError(msg)

        return self

    @model_validator(mode="after")
    def _enforce_voice_guards(self) -> GatewaySettings:
        if self.voice_reply_deadline_seconds <= self.screening_timeout_seconds:
            msg = "VOICE_REPLY_DEADLINE_SECONDS must be greater than SCREENING_TIMEOUT_SECONDS."
            raise ValueError(msg)
        if self.voice_speech_mode == VoiceSpeechMode.FAKE and (
            not self.is_local or self.llm_mode != LlmMode.STUB
        ):
            msg = (
                "VOICE_SPEECH_MODE=fake is strictly forbidden outside explicit APP_ENV=local "
                "with LLM_MODE=stub or whenever Cloud Run K_SERVICE is set."
            )
            raise ValueError(msg)
        if (
            self.voice_enabled
            and self.llm_mode == LlmMode.STUB
            and self.voice_speech_mode != VoiceSpeechMode.FAKE
        ):
            msg = (
                "VOICE_ENABLED=true is not allowed with LLM_MODE=stub "
                "unless VOICE_SPEECH_MODE=fake."
            )
            raise ValueError(msg)
        return self

    @property
    def is_local(self) -> bool:
        """Return True ONLY when APP_ENV=local explicitly AND Cloud Run K_SERVICE is unset."""
        return self.app_env.strip().lower() == "local" and self.k_service is None

    @property
    def effective_session_database_url(self) -> str | None:
        """Return explicit local session DB URL if configured."""
        return self.session_database_url or self.database_url

    def parsed_clock_override(self) -> datetime | None:
        """Parse CLINIC_CLOCK_OVERRIDE into a timezone-aware datetime, or None."""
        if self.clinic_clock_override is None:
            return None
        parsed = datetime.fromisoformat(self.clinic_clock_override)
        if parsed.tzinfo is None:
            msg = "CLINIC_CLOCK_OVERRIDE must include a timezone offset."
            raise ValueError(msg)
        return parsed

    def to_agent_settings(self) -> AgentSettings:
        """Project gateway configuration into riverbend_agent.AgentSettings."""
        return AgentSettings(
            app_env=self.app_env,
            k_service=self.k_service,
            agent_model=self.agent_model,
            agent_fallback_model=self.agent_fallback_model,
            screen_model=self.screen_model,
            thinking_level=self.thinking_level,
            gemini_priority_paygo=self.gemini_priority_paygo,
            google_cloud_project=self.google_cloud_project,
            google_cloud_location=self.google_cloud_location,
            gcp_region=self.gcp_region,
            model_armor_template_id=self.model_armor_template_id,
            scheduling_api_url=self.scheduling_api_url,
            id_token_audience=self.id_token_audience,
            hash_hmac_key=self.hash_hmac_key,
            clinic_time_zone=self.clinic_time_zone,
            clinic_clock_override=self.clinic_clock_override,
            max_booking_horizon_days=self.max_booking_horizon_days,
            tool_timeout_seconds=self.tool_timeout_seconds,
            screening_timeout_seconds=self.screening_timeout_seconds,
            screening_hedge_after_seconds=self.screening_hedge_after_seconds,
            first_token_timeout_seconds=self.first_token_timeout_seconds,
            turn_timeout_seconds=self.turn_timeout_seconds,
            commit_grace_timeout_seconds=self.commit_grace_timeout_seconds,
            commit_reconcile_poll_seconds=self.commit_reconcile_poll_seconds,
            circuit_breaker_capacity_open_seconds=self.circuit_breaker_capacity_open_seconds,
            voice_text_model=self.voice_text_model,
            voice_fallback_model=self.voice_fallback_model,
            voice_stt_model=self.voice_stt_model,
            voice_tts_model=self.voice_tts_model,
            voice_text_location=self.voice_text_location,
            voice_stt_location=self.voice_stt_location,
            voice_tts_location=self.voice_tts_location,
            voice_tts_voice=self.voice_tts_voice,
            voice_first_token_timeout_seconds=self.voice_first_token_timeout_seconds,
            voice_fallback_first_token_timeout_seconds=self.voice_fallback_first_token_timeout_seconds,
            voice_reply_deadline_seconds=self.voice_reply_deadline_seconds,
            voice_circuit_open_seconds=self.voice_circuit_open_seconds,
            voice_max_turns=self.voice_max_turns,
            voice_resume_seconds=self.voice_resume_seconds,
            voice_silence_prompt_seconds=self.voice_silence_prompt_seconds,
            voice_silence_end_seconds=self.voice_silence_end_seconds,
            voice_phrase_bank_min_interval_seconds=self.voice_phrase_bank_min_interval_seconds,
        )

    def apply_runtime_env_controls(self) -> None:
        """Enforce OTel content-capture off and Agent Platform enterprise routing in process env."""
        os.environ["ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"] = "false"
        os.environ["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] = "NO_CONTENT"
        if self.google_genai_use_enterprise:
            os.environ["GOOGLE_GENAI_USE_ENTERPRISE"] = "TRUE"
            if self.google_cloud_project:
                os.environ.setdefault("GOOGLE_CLOUD_PROJECT", self.google_cloud_project)
            if self.google_cloud_location:
                os.environ.setdefault("GOOGLE_CLOUD_LOCATION", self.google_cloud_location)
