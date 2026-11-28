"""FastAPI application factory for scheduling-api."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, Request, Response
from opentelemetry.sdk.trace import TracerProvider

from scheduling_api.adapters.http.dependencies import (
    AppContainer,
    build_postgres_container,
)
from scheduling_api.adapters.http.errors import register_exception_handlers
from scheduling_api.adapters.http.logging import configure_logging
from scheduling_api.adapters.http.openapi_export import build_normalized_openapi
from scheduling_api.adapters.http.routers import appointments, availability, catalog, health
from scheduling_api.adapters.http.telemetry import configure_telemetry, current_trace_id
from scheduling_api.config import SchedulingApiSettings

_logger = structlog.get_logger(__name__)

_API_DESCRIPTION = (
    "Riverbend General Hospital outpatient scheduling API (source of truth). "
    "Enforces double-booking prevention, immutable appointment types on reschedule, "
    "HMAC-signed slots and verification tokens, server-side lockouts, optimistic concurrency "
    "(ETag / If-Match), idempotent mutations (Idempotency-Key), and RFC 9457 problem responses."
)


def create_app(
    settings: SchedulingApiSettings | None = None,
    *,
    container: AppContainer | None = None,
    tracer_provider: TracerProvider | None = None,
) -> FastAPI:
    """Create and configure the scheduling-api FastAPI application."""
    resolved_settings = settings or SchedulingApiSettings()
    configure_logging(
        log_level=resolved_settings.log_level,
        service_name=resolved_settings.service_name,
        release=resolved_settings.release,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned_container: AppContainer | None = None
        if container is not None:
            app.state.container = container
        else:
            owned_container = await build_postgres_container(settings=resolved_settings)
            app.state.container = owned_container
        try:
            yield
        finally:
            if owned_container is not None:
                await owned_container.close()
            tp: TracerProvider | None = getattr(app.state, "tracer_provider", None)
            if tp is not None:
                tp.shutdown()

    app = FastAPI(
        title="Riverbend Scheduling API",
        version="1.0.0",
        description=_API_DESCRIPTION,
        lifespan=lifespan,
    )
    if container is not None:
        app.state.container = container

    register_exception_handlers(app)

    @app.middleware("http")
    async def _security_headers_and_access_log(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        started = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)

        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.url.path.startswith("/v1/"):
            response.headers.setdefault("Cache-Control", "no-store")

        trace_id = current_trace_id()
        route_obj = request.scope.get("route")
        route_template = getattr(route_obj, "path", request.url.path)
        session_ref_hash = getattr(request.state, "session_ref_hash", None)

        _logger.info(
            "http_request",
            http_method=request.method,
            http_route=route_template,
            status_code=response.status_code,
            duration_ms=duration_ms,
            trace_id=trace_id,
            session_ref_hash=session_ref_hash,
        )
        return response

    app.include_router(health.router)
    app.include_router(catalog.router)
    app.include_router(availability.router)
    app.include_router(appointments.router)

    def _custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = build_normalized_openapi(app)
        return app.openapi_schema

    app.openapi = _custom_openapi  # type: ignore[method-assign]

    app.state.tracer_provider = configure_telemetry(
        app, resolved_settings, tracer_provider=tracer_provider
    )
    return app
