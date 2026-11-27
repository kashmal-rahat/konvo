"""OpenTelemetry FastAPI instrumentation, W3C traceparent, and span-attribute allow-listing."""

from __future__ import annotations

from collections.abc import Sequence

from fastapi import FastAPI
from opentelemetry import propagate, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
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
        resource = Resource.create(
            {
                "service.name": settings.service_name,
                "service.version": settings.release,
            }
        )
        tracer_provider = TracerProvider(resource=resource)
        if settings.otel_exporter == "console":
            tracer_provider.add_span_processor(
                SimpleSpanProcessor(AllowListSpanExporter(ConsoleSpanExporter()))
            )

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=tracer_provider,
        excluded_urls="healthz,readyz",
    )
    return tracer_provider
