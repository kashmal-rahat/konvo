"""Observability (PII-scrubbing structured logging and allow-listed OpenTelemetry)."""

from conversation_gateway.observability.logging import (
    PiiScrubbingJsonFormatter,
    build_uvicorn_log_config,
    configure_logging,
    scrub_pii_processor,
)
from conversation_gateway.observability.telemetry import (
    ALLOWED_SPAN_ATTRIBUTES,
    AllowListSpanExporter,
    configure_telemetry,
    current_trace_id,
)

__all__ = [
    "ALLOWED_SPAN_ATTRIBUTES",
    "AllowListSpanExporter",
    "PiiScrubbingJsonFormatter",
    "build_uvicorn_log_config",
    "configure_logging",
    "configure_telemetry",
    "current_trace_id",
    "scrub_pii_processor",
]
