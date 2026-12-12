"""Uvicorn entrypoint for conversation-gateway."""

from __future__ import annotations

import json
import sys

import uvicorn
from pydantic import ValidationError

from conversation_gateway.config import GatewaySettings
from conversation_gateway.http.app import create_app
from conversation_gateway.observability.logging import build_uvicorn_log_config


def _log_startup_error(exc: Exception) -> None:
    """Emit error type, field names, and model-validator messages (never secret values)."""
    payload: dict[str, object] = {
        "level": "error",
        "event": "startup_configuration_invalid",
        "service": "conversation-gateway",
        "error_type": type(exc).__name__,
    }
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        payload["fields"] = [
            ".".join(str(loc) for loc in err.get("loc", ())) for err in errors if err.get("loc")
        ]
        model_messages = [str(err.get("msg", "")) for err in errors if not err.get("loc")]
        if model_messages:
            payload["messages"] = model_messages
    sys.stderr.write(json.dumps(payload, ensure_ascii=True) + "\n")


def main() -> None:
    """Start conversation-gateway with PII-scrubbing uvicorn logging and Postgres sessions."""
    try:
        settings = GatewaySettings()
        app = create_app(settings, use_postgres=True)
    except (ValidationError, RuntimeError) as exc:
        _log_startup_error(exc)
        raise SystemExit(1) from None

    log_config = build_uvicorn_log_config(
        log_level=settings.log_level,
        service_name=settings.service_name,
        release=settings.release,
    )
    uvicorn.run(
        app,
        host="0.0.0.0",  # noqa: S104 — required inside container runtime
        port=settings.port,
        log_config=log_config,
        access_log=True,
        ws_max_size=8192,
        ws_per_message_deflate=False,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
