"""Production ASGI entrypoint factory and distroless-friendly uvicorn launcher."""

from __future__ import annotations

import json
import os
import sys

import uvicorn
from fastapi import FastAPI
from pydantic import ValidationError

from scheduling_api.adapters.http.app import create_app
from scheduling_api.adapters.http.logging import build_uvicorn_log_config
from scheduling_api.config import SchedulingApiSettings


def _log_startup_validation_error(exc: ValidationError) -> None:
    """Emit error type, field names, and model-validator messages (never secret values)."""
    errors = exc.errors()
    fields = [".".join(str(loc) for loc in err.get("loc", ())) for err in errors if err.get("loc")]
    payload: dict[str, object] = {
        "level": "error",
        "event": "startup_configuration_invalid",
        "service": "scheduling-api",
        "error_type": type(exc).__name__,
        "fields": fields,
    }
    model_messages = [str(err.get("msg", "")) for err in errors if not err.get("loc")]
    if model_messages:
        payload["messages"] = model_messages
    sys.stderr.write(json.dumps(payload, ensure_ascii=True) + "\n")


def create_production_app() -> FastAPI:
    """Construct the FastAPI app from environment configuration (uvicorn --factory)."""
    try:
        settings = SchedulingApiSettings()
    except ValidationError as exc:
        _log_startup_validation_error(exc)
        raise SystemExit(1) from None
    return create_app(settings)


def run_server() -> None:
    """Launch uvicorn with PII-scrubbing JSON log config (no shell required in distroless)."""
    # Validate settings upfront before uvicorn starts so secret values never reach tracebacks.
    try:
        SchedulingApiSettings()
    except ValidationError as exc:
        _log_startup_validation_error(exc)
        raise SystemExit(1) from None

    host = os.environ.get("HOST", "0.0.0.0")  # noqa: S104 - container bind address
    port = int(os.environ.get("PORT", "8080"))
    log_level = os.environ.get("LOG_LEVEL", "INFO")
    service_name = os.environ.get("SERVICE_NAME", "scheduling-api")
    release = os.environ.get("RELEASE", "dev")
    log_config = build_uvicorn_log_config(
        log_level=log_level,
        service_name=service_name,
        release=release,
    )
    uvicorn.run(
        "scheduling_api.main:create_production_app",
        factory=True,
        host=host,
        port=port,
        proxy_headers=True,
        log_config=log_config,
    )


if __name__ == "__main__":  # pragma: no cover
    run_server()
