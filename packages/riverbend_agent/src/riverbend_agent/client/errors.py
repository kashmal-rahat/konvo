"""Typed exceptions for SchedulingApiClient HTTP and RFC 9457 problem responses."""

from __future__ import annotations

from riverbend_contracts import ErrorCode, FieldError

_RETRYABLE_SERVER_STATUSES = frozenset({500, 502, 503, 504})


class SchedulingApiError(Exception):
    """Structured error parsed from a scheduling-api RFC 9457 problem response."""

    def __init__(
        self,
        *,
        status_code: int,
        code: ErrorCode,
        detail: str,
        retry_after_seconds: int | None = None,
        trace_id: str | None = None,
        errors: list[FieldError] | None = None,
    ) -> None:
        super().__init__(f"{status_code} {code.value}: {detail}")
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.retry_after_seconds = retry_after_seconds
        self.trace_id = trace_id
        self.errors = errors

    @property
    def is_retryable_read(self) -> bool:
        """Return True if a read operation receiving this error may safely retry."""
        return self.status_code in _RETRYABLE_SERVER_STATUSES

    @property
    def is_retryable_mutation(self) -> bool:
        """Return True if an idempotent mutation receiving this error may safely retry."""
        if self.status_code in _RETRYABLE_SERVER_STATUSES:
            return True
        return self.status_code == 409 and self.code == ErrorCode.IDEMPOTENCY_IN_PROGRESS


class SchedulingApiTransportError(Exception):
    """Raised when an HTTP transport or network error prevents reaching scheduling-api."""


class SchedulingApiTimeoutError(SchedulingApiTransportError):
    """Raised when a scheduling-api call exceeds its per-tool timeout budget."""


class SchedulingApiResponseError(SchedulingApiTransportError):
    """Raised when a 2xx scheduling-api response has invalid JSON or fails schema validation."""
