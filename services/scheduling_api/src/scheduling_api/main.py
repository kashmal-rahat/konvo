"""Production ASGI entrypoint factory and distroless-friendly uvicorn launcher."""

from __future__ import annotations

import os

import uvicorn
from fastapi import FastAPI

from scheduling_api.adapters.http.app import create_app
from scheduling_api.adapters.http.logging import build_uvicorn_log_config


def create_production_app() -> FastAPI:
    """Construct the FastAPI app from environment configuration (uvicorn --factory)."""
    return create_app()


def run_server() -> None:
    """Launch uvicorn with PII-scrubbing JSON log config (no shell required in distroless)."""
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
