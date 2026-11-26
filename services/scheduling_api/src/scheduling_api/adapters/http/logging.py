"""PII-scrubbing structlog configuration for scheduling-api."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import MutableMapping
from datetime import UTC, datetime
from typing import Any

import structlog

from scheduling_api.adapters.http.telemetry import current_trace_id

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
        "code",
        "verification_token",
        "x_appointment_token",
        "authorization",
        "password",
        "secret",
        "token",
        "slot_token_hmac_key",
        "appointment_token_hmac_key",
        "hash_hmac_key",
    }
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
        "session_ref_hash",
        "http_method",
        "http_route",
        "status_code",
        "error_code",
        "error_type",
        "duration_ms",
        "idempotency_status",
    }
)

_ISO_DATE_RE = re.compile(r"\b(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b")
_US_DATE_RE = re.compile(r"\b(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/(?:19|20)\d{2}\b")
_CROCKFORD_CODE_RE = re.compile(
    r"\b[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}\b"
    r"|\b(?=[0-9A-HJKMNP-TV-Z]{8}\b)(?=.*\d)(?=.*[A-HJKMNP-TV-Z])[0-9A-HJKMNP-TV-Z]{8}\b"
)


def scrub_pii_text(text: str) -> str:
    """Scrub date-of-birth and confirmation-code patterns from untrusted text."""
    scrubbed = _ISO_DATE_RE.sub(_REDACTED, text)
    scrubbed = _US_DATE_RE.sub(_REDACTED, scrubbed)
    return _CROCKFORD_CODE_RE.sub(_REDACTED, scrubbed)


def _normalize_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


def _scrub_value(key: str | None, value: object) -> object:
    if key is not None:
        norm = _normalize_key(key)
        if norm in _SENSITIVE_KEYS:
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
        return scrub_pii_text(value)
    return value


def scrub_pii_processor(
    _logger: object,
    _method_name: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Structlog processor that redacts PII keys and scrubs DOB/code patterns."""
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
    """Configure structured JSON logging with PII scrubbing and trace correlation."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(level=numeric_level, format="%(message)s")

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
    """Stdlib JSON formatter for uvicorn that scrubs PII and never emits tracebacks/exc messages."""

    def __init__(self, *, service_name: str, release: str) -> None:
        super().__init__()
        self._service_name = service_name
        self._release = release

    def format(self, record: logging.LogRecord) -> str:
        """Render a single JSON log line; on exceptions log only error_type, never traceback."""
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "service": self._service_name,
            "release": self._release,
            "event": scrub_pii_text(record.getMessage()),
        }
        trace_id = current_trace_id()
        if trace_id is not None:
            payload["trace_id"] = trace_id
        if record.exc_info is not None:
            exc_type = record.exc_info[0]
            payload["error_type"] = exc_type.__name__ if exc_type is not None else "Exception"
            # Never emit raw exception messages or traceback frames that may contain patient PII
            record.exc_info = None
            record.exc_text = None
        return json.dumps(payload, ensure_ascii=True)


def build_uvicorn_log_config(
    *,
    log_level: str,
    service_name: str,
    release: str,
) -> dict[str, Any]:
    """Build a dictConfig routing uvicorn.error and uvicorn.access through PII-safe JSON logging."""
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
