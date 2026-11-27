"""Fail-safe startup and readiness credential/BAA guards for conversation-gateway."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping

import google.auth

from conversation_gateway.config import GatewaySettings, LlmMode

CredentialChecker = Callable[[], bool]


def default_gcp_credential_checker() -> bool:
    """Return True if GCP Application Default Credentials are available."""
    try:
        creds, _project = google.auth.default()
    except Exception:
        return False
    return creds is not None


def validate_startup_guards(
    settings: GatewaySettings,
    *,
    credential_checker: CredentialChecker | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str | None]:
    """Validate fail-safe startup and /readyz guards (stub lock, BAA enterprise mode, credentials).

    Outside APP_ENV=local (or whenever K_SERVICE is set):
    - LLM_MODE=stub is unconditionally refused.
    - GOOGLE_GENAI_USE_ENTERPRISE must be true and GOOGLE_API_KEY must NOT be set.
    - GCP model credentials must be resolvable via ADC/WIF.
    """
    env = os.environ if environ is None else environ

    if settings.llm_mode == LlmMode.STUB:
        if not settings.is_local or env.get("K_SERVICE"):
            return (
                False,
                "LLM_MODE=stub is forbidden outside explicit APP_ENV=local or on Cloud Run.",
            )
        return True, None

    if not settings.is_local:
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
