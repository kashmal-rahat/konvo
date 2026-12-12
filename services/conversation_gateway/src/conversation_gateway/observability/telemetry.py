"""OpenTelemetry FastAPI instrumentation, W3C traceparent, and span-attribute allow-listing."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlparse

import google.auth
from fastapi import FastAPI
from google.auth.transport.requests import AuthorizedSession
from opentelemetry import propagate, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from conversation_gateway.config import GatewaySettings

# Strict allow-list: zero message content, zero patient PII, zero query strings,
# zero gen_ai.prompt / gen_ai.completion attributes.
ALLOWED_SPAN_ATTRIBUTES: frozenset[str] = frozenset(
    {
        "http.method",
        "http.request.method",
        "http.route",
        "http.status_code",
        "http.response.status_code",
        "http.scheme",
        "url.scheme",
        "url.path",
        "server.address",
        "server.port",
        "net.host.name",
        "net.host.port",
        "error.type",
        "otel.status_code",
        "riverbend.error_code",
        "riverbend.model_id",
        "riverbend.instruction_hash",
        "riverbend.session_ref_hash",
        "riverbend.turn_mode",
        "riverbend.degraded",
        "service.name",
        "service.version",
    }
)


class AllowListSpanExporter(SpanExporter):
    """Defense-in-depth SpanExporter stripping all non-allow-listed span attributes and events."""

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Filter every span's attributes against ALLOWED_SPAN_ATTRIBUTES before export."""
        filtered: list[ReadableSpan] = []
        for span in spans:
            raw_attrs = span.attributes or {}
            safe_attrs = {k: v for k, v in raw_attrs.items() if k in ALLOWED_SPAN_ATTRIBUTES}
            filtered.append(
                ReadableSpan(
                    name=span.name,
                    context=span.context,
                    parent=span.parent,
                    resource=span.resource,
                    attributes=safe_attrs,
                    events=(),
                    links=span.links,
                    kind=span.kind,
                    status=span.status,
                    start_time=span.start_time,
                    end_time=span.end_time,
                    instrumentation_scope=span.instrumentation_scope,
                )
            )
        return self._inner.export(filtered)

    def shutdown(self) -> None:
        """Shut down the wrapped exporter."""
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        """Flush the wrapped exporter."""
        return self._inner.force_flush(timeout_millis)


def current_trace_id() -> str | None:
    """Return the active W3C 32-char hex trace_id if a valid span is active, else None."""
    span = trace.get_current_span()
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid or ctx.trace_id == 0:
        return None
    return f"{ctx.trace_id:032x}"


def _is_google_telemetry_endpoint(endpoint: str) -> bool:
    parsed = urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    return parsed.scheme.lower() == "https" and (
        host == "telemetry.googleapis.com" or host.endswith(".googleapis.com")
    )


def _build_otlp_exporter(
    settings: GatewaySettings,
) -> tuple[OTLPSpanExporter, str | None]:
    endpoint = settings.otel_otlp_traces_endpoint
    project_id = settings.google_cloud_project
    session: AuthorizedSession | None = None
    if _is_google_telemetry_endpoint(endpoint):
        credentials, detected_project = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        if not project_id and isinstance(detected_project, str) and detected_project:
            project_id = detected_project
        session = AuthorizedSession(credentials)  # type: ignore[no-untyped-call]
    return OTLPSpanExporter(endpoint=endpoint, session=session), project_id


def configure_telemetry(
    app: FastAPI,
    settings: GatewaySettings,
    *,
    tracer_provider: TracerProvider | None = None,
) -> TracerProvider:
    """Enforce OTel content capture off, W3C TraceContext, and FastAPI instrumentation."""
    settings.apply_runtime_env_controls()
    propagate.set_global_textmap(TraceContextTextMapPropagator())

    if tracer_provider is None:
        resource_attrs: dict[str, str] = {
            "service.name": settings.service_name,
            "service.version": settings.release,
        }
        otlp_exporter: OTLPSpanExporter | None = None
        if settings.otel_exporter == "otlp":
            otlp_exporter, resolved_project = _build_otlp_exporter(settings)
            if resolved_project:
                resource_attrs["gcp.project_id"] = resolved_project
        elif settings.google_cloud_project:
            resource_attrs["gcp.project_id"] = settings.google_cloud_project

        resource = Resource.create(resource_attrs)
        tracer_provider = TracerProvider(resource=resource)
        if settings.otel_exporter == "console":
            tracer_provider.add_span_processor(
                SimpleSpanProcessor(AllowListSpanExporter(ConsoleSpanExporter()))
            )
        elif otlp_exporter is not None:
            tracer_provider.add_span_processor(
                BatchSpanProcessor(AllowListSpanExporter(otlp_exporter))
            )
            trace.set_tracer_provider(tracer_provider)

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=tracer_provider,
        excluded_urls="health/live,health/ready",
        exclude_spans=["receive", "send"],
    )
    return tracer_provider
