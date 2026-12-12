"""Fail-safe startup and readiness credential/BAA guards for conversation-gateway."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping

import google.auth

from conversation_gateway.config import GatewaySettings, LlmMode, VoiceSpeechMode
from conversation_gateway.security.access_code import (
    MIN_ACCESS_CODE_LENGTH,
    normalize_access_code,
)

CredentialChecker = Callable[[], bool]


def default_gcp_credential_checker() -> bool:
    """Return True if GCP Application Default Credentials are available."""
    try:
        creds, _project = google.auth.default()
    except Exception:
        return False
    return creds is not None


def _validate_stub_and_voice_guards(
    settings: GatewaySettings,
    *,
    outside_local: bool,
) -> tuple[bool, str | None] | None:
    if settings.voice_speech_mode == VoiceSpeechMode.FAKE and (
        outside_local or settings.llm_mode != LlmMode.STUB
    ):
        return (
            False,
            "VOICE_SPEECH_MODE=fake is forbidden outside explicit APP_ENV=local "
            "with LLM_MODE=stub or on Cloud Run.",
        )
    if settings.llm_mode == LlmMode.STUB:
        if outside_local:
            return (
                False,
                "LLM_MODE=stub is forbidden outside explicit APP_ENV=local or on Cloud Run.",
            )
        if settings.voice_enabled and settings.voice_speech_mode != VoiceSpeechMode.FAKE:
            return (
                False,
                "VOICE_ENABLED=true is not allowed with LLM_MODE=stub unless "
                "VOICE_SPEECH_MODE=fake.",
            )
        return True, None
    return None


def validate_startup_guards(
    settings: GatewaySettings,
    *,
    credential_checker: CredentialChecker | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str | None]:
    """Validate fail-safe startup and /health/ready guards (stub lock, access code, BAA, creds).

    Outside APP_ENV=local (or whenever K_SERVICE is set):
    - LLM_MODE=stub is unconditionally refused.
    - When CHAT_ACCESS_MODE=required, CHAT_ACCESS_CODE must be present and >= 12 normalised chars.
    - GOOGLE_GENAI_USE_ENTERPRISE must be true and GOOGLE_API_KEY / GEMINI_API_KEY must NOT be set.
    - GCP model credentials must be resolvable via ADC/WIF.
    """
    env = os.environ if environ is None else environ
    outside_local = (not settings.is_local) or bool(env.get("K_SERVICE"))

    stub_or_voice = _validate_stub_and_voice_guards(settings, outside_local=outside_local)
    if stub_or_voice is not None:
        return stub_or_voice

    if outside_local:
        if settings.chat_access_mode == "required":
            raw_code = (
                settings.chat_access_code.get_secret_value()
                if settings.chat_access_code is not None
                else ""
            )
            if len(normalize_access_code(raw_code)) < MIN_ACCESS_CODE_LENGTH:
                return (
                    False,
                    "CHAT_ACCESS_CODE is required and must be at least 12 characters after "
                    "normalisation when CHAT_ACCESS_MODE=required outside APP_ENV=local "
                    "or on Cloud Run.",
                )
        if not settings.google_genai_use_enterprise:
            return (
                False,
                "GOOGLE_GENAI_USE_ENTERPRISE must be true outside APP_ENV=local.",
            )
        if (
            settings.google_api_key is not None
            and settings.google_api_key.get_secret_value().strip()
        ) or (env.get("GOOGLE_API_KEY", "").strip()):
            return (
                False,
                "GOOGLE_API_KEY must not be set outside APP_ENV=local "
                "(HIPAA BAA requires Vertex AI).",
            )
        if (
            settings.gemini_api_key is not None
            and settings.gemini_api_key.get_secret_value().strip()
        ) or (env.get("GEMINI_API_KEY", "").strip()):
            return (
                False,
                "GEMINI_API_KEY must not be set outside APP_ENV=local "
                "(HIPAA BAA requires Vertex AI).",
            )
        checker = credential_checker or default_gcp_credential_checker
        try:
            has_creds = checker()
        except Exception:
            has_creds = False
        if not has_creds:
            return (
                False,
                "GCP model credentials are missing outside APP_ENV=local.",
            )

    return True, None
