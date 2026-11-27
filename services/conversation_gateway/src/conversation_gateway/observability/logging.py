"""PII-scrubbing structlog and uvicorn JSON logging configuration for conversation-gateway."""

from __future__ import annotations

import json
import logging
from collections.abc import MutableMapping
from datetime import UTC, datetime
from typing import Any

import structlog

from conversation_gateway.observability.telemetry import current_trace_id
from riverbend_agent.policy.redaction import redact_pii_for_logs

_REDACTED = "[REDACTED]"

_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "patient",
        "patient_name",
        "patient_name_key",
        "name",
        "patient_dob",
        "dob",
        "date_of_birth",
        "confirmation_code",
        "access_code",
        "chat_access_code",
        "code",
        "text",
        "message",
        "user_message",
        "prompt",
        "completion",
        "cookie",
        "set_cookie",
        "authorization",
        "x_appointment_token",
        "password",
        "secret",
        "token",
        "session_cookie_key",
        "hash_hmac_key",
        "google_api_key",
        "gemini_api_key",
    }
)

_SENSITIVE_KEY_SUFFIXES: tuple[str, ...] = (
    "_token",
    "_secret",
    "_password",
    "_api_key",
    "_access_code",
    "_cookie_key",
)

_SAFE_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "event",
        "level",
        "severity",
        "logger",
        "timestamp",
        "service",
        "release",
        "trace_id",
        "span_id",
        "session_ref",
        "session_ref_hash",
        "client_ip_hash",
        "result",
        "instruction_hash",
        "model_id",
        "http_method",
        "http_route",
        "status_code",
        "error_code",
        "error_type",
        "duration_ms",
        "turn_mode",
        "degraded",
    }
)


def _normalize_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


def _scrub_value(key: str | None, value: object) -> object:
    if key is not None:
        norm = _normalize_key(key)
        if norm in _SENSITIVE_KEYS or norm.endswith(_SENSITIVE_KEY_SUFFIXES):
            return _REDACTED
        if norm in _SAFE_METADATA_KEYS:
            return value
    if isinstance(value, dict):
        return {k: _scrub_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_value(None, item) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_value(None, item) for item in value)
    if isinstance(value, str):
        return redact_pii_for_logs(value)
    return value


def scrub_pii_processor(
    _logger: object,
    _method_name: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Structlog processor that redacts PII/message keys and scrubs DOB/code/token patterns."""
    cleaned: dict[str, Any] = {}
    for key, value in event_dict.items():
        cleaned[key] = _scrub_value(str(key), value)
    return cleaned


def _inject_trace_context(
    _logger: object,
    _method_name: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    trace_id = current_trace_id()
    if trace_id is not None and "trace_id" not in event_dict:
        event_dict["trace_id"] = trace_id
    return event_dict


def configure_logging(*, log_level: str, service_name: str, release: str) -> None:
    """Configure structured JSON logging and route stdlib framework logs through PII scrubbing."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)
    pii_formatter = PiiScrubbingJsonFormatter(service_name=service_name, release=release)
    has_pii_handler = any(
        isinstance(handler.formatter, PiiScrubbingJsonFormatter) for handler in root_logger.handlers
    )
    if not has_pii_handler:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(pii_formatter)
        root_logger.addHandler(stream_handler)
    else:
        for existing_handler in root_logger.handlers:
            if isinstance(existing_handler.formatter, PiiScrubbingJsonFormatter):
                existing_handler.setFormatter(pii_formatter)

    def _inject_service_metadata(
        _logger: object,
        _method_name: str,
        event_dict: MutableMapping[str, Any],
    ) -> MutableMapping[str, Any]:
        event_dict.setdefault("service", service_name)
        event_dict.setdefault("release", release)
        return event_dict

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _inject_service_metadata,
            _inject_trace_context,
            scrub_pii_processor,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )


class PiiScrubbingJsonFormatter(logging.Formatter):
    """Stdlib JSON formatter for uvicorn that scrubs PII and never emits raw tracebacks."""

    def __init__(self, *, service_name: str, release: str) -> None:
        super().__init__()
        self._service_name = service_name
        self._release = release

    def format(self, record: logging.LogRecord) -> str:
        """Render one JSON log line; on exceptions emit only error_type, never raw tracebacks."""
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "service": self._service_name,
            "release": self._release,
            "event": redact_pii_for_logs(record.getMessage()),
        }
        trace_id = current_trace_id()
        if trace_id is not None:
            payload["trace_id"] = trace_id
        if record.exc_info is not None:
            exc_type = record.exc_info[0]
            payload["error_type"] = exc_type.__name__ if exc_type is not None else "Exception"
            record.exc_info = None
            record.exc_text = None
        return json.dumps(payload, ensure_ascii=True)


def build_uvicorn_log_config(
    *,
    log_level: str,
    service_name: str,
    release: str,
) -> dict[str, Any]:
    """Build dictConfig routing uvicorn, uvicorn.error, and uvicorn.access through PII JSON logs."""
    level_name = log_level.upper()
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "pii_json": {
                "()": PiiScrubbingJsonFormatter,
                "service_name": service_name,
                "release": release,
            }
        },
        "handlers": {
            "default": {
                "class": "logging.StreamHandler",
                "formatter": "pii_json",
                "stream": "ext://sys.stderr",
            }
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": level_name, "propagate": False},
            "uvicorn.error": {"handlers": ["default"], "level": level_name, "propagate": False},
            "uvicorn.access": {"handlers": ["default"], "level": level_name, "propagate": False},
        },
    }
