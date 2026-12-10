"""RFC 9457 Problem Details error mapping and FastAPI exception handlers."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from riverbend_contracts import PROBLEM_JSON_MEDIA_TYPE, ErrorCode, FieldError, ProblemDetail
from scheduling_api.adapters.http.logging import scrub_pii_text
from scheduling_api.adapters.http.telemetry import current_trace_id
from scheduling_api.domain.errors import (
    SchedulingDomainError,
    VerificationBusyError,
    VerificationLockedError,
)

_logger = structlog.get_logger(__name__)

ERROR_STATUS_MAP: dict[ErrorCode, tuple[int, str]] = {
    ErrorCode.SLOT_UNAVAILABLE: (409, "Slot unavailable"),
    ErrorCode.SLOT_IN_PAST: (422, "Slot in the past"),
    ErrorCode.INSUFFICIENT_LEAD_TIME: (422, "Insufficient lead time"),
    ErrorCode.OUTSIDE_OFFICE_HOURS: (422, "Outside office hours"),
    ErrorCode.CLINIC_CLOSED: (422, "Clinic closed"),
    ErrorCode.TYPE_CHANGE_NOT_ALLOWED: (422, "Appointment type change not allowed"),
    ErrorCode.SLOT_SCOPE_MISMATCH: (422, "Slot scope mismatch"),
    ErrorCode.INVALID_SLOT_ID: (422, "Invalid slot identifier"),
    ErrorCode.SLOT_EXPIRED: (422, "Slot identifier expired"),
    ErrorCode.PATIENT_CONFLICT: (409, "Patient scheduling conflict"),
    ErrorCode.VERIFICATION_FAILED: (403, "Verification failed"),
    ErrorCode.VERIFICATION_EXPIRED: (403, "Verification expired"),
    ErrorCode.VERIFICATION_LOCKED: (429, "Verification temporarily locked"),
    ErrorCode.INVALID_STATE: (409, "Invalid appointment state"),
    ErrorCode.PRECONDITION_FAILED: (412, "Precondition failed"),
    ErrorCode.IDEMPOTENCY_KEY_REQUIRED: (400, "Idempotency-Key header required"),
    ErrorCode.IDEMPOTENCY_IN_PROGRESS: (409, "Request already in progress"),
    ErrorCode.IDEMPOTENCY_KEY_REUSED: (422, "Idempotency key reused with different payload"),
    ErrorCode.APPOINTMENT_NOT_FOUND: (404, "Appointment not found"),
    ErrorCode.NOT_FOUND: (404, "Not found"),
    ErrorCode.METHOD_NOT_ALLOWED: (405, "Method not allowed"),
    ErrorCode.UNAUTHENTICATED: (401, "Authentication required"),
    ErrorCode.INVALID_DATE_RANGE: (422, "Invalid date range"),
    ErrorCode.VALIDATION_ERROR: (422, "Validation error"),
    ErrorCode.TURN_IN_PROGRESS: (409, "Turn already in progress"),
    ErrorCode.SESSION_EXPIRED: (401, "Session expired"),
    ErrorCode.RATE_LIMITED: (429, "Rate limit exceeded"),
    ErrorCode.SERVICE_UNAVAILABLE: (503, "Service unavailable"),
    ErrorCode.INTERNAL_ERROR: (500, "Internal server error"),
}


class IdempotencyKeyRequiredError(Exception):
    """Raised when a mutating route is called without a non-empty Idempotency-Key header."""

    def __init__(
        self, detail: str = "Idempotency-Key header is required for this operation."
    ) -> None:
        super().__init__(detail)
        self.detail = detail


class GatewayAuthenticationError(Exception):
    """Raised when service-to-service gateway OIDC authentication fails (401 unauthenticated)."""

    def __init__(self, detail: str = "Gateway authentication failed.") -> None:
        super().__init__(detail)
        self.detail = detail


class BadRequestHttpError(Exception):
    """Raised when a required protocol header is missing for a caller (400 validation_error)."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def http_status_and_title(code: ErrorCode) -> tuple[int, str]:
    """Resolve an ErrorCode to its canonical HTTP status code and RFC 9457 title."""
    return ERROR_STATUS_MAP[code]


def problem_response(
    *,
    code: ErrorCode,
    detail: str,
    request: Request | None = None,
    status_override: int | None = None,
    title_override: str | None = None,
    errors: list[FieldError] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build an RFC 9457 application/problem+json response with zero PII leakage."""
    default_status, default_title = http_status_and_title(code)
    status = status_override if status_override is not None else default_status
    title = title_override if title_override is not None else default_title
    instance = request.url.path if request is not None else None
    problem = ProblemDetail.from_error(
        code=code,
        status=status,
        title=title,
        detail=scrub_pii_text(detail),
        instance=instance,
        trace_id=current_trace_id(),
        errors=errors,
    )
    return JSONResponse(
        status_code=status,
        content=problem.model_dump(mode="json", exclude_none=True),
        media_type=PROBLEM_JSON_MEDIA_TYPE,
        headers=headers,
    )


def _missing_required_header_code(
    validation_errors: Sequence[Any],
) -> tuple[ErrorCode, str] | None:
    """Map missing or structurally invalid protocol headers to their exact RFC 9457 error codes."""
    missing_headers: set[str] = set()
    invalid_headers: dict[str, set[str]] = {}
    for err in validation_errors:
        if not isinstance(err, dict):
            continue
        loc = err.get("loc")
        if not (isinstance(loc, (list, tuple)) and len(loc) >= 2 and loc[0] == "header"):
            continue
        header_name = str(loc[1]).lower()
        err_type = str(err.get("type", ""))
        if err_type == "missing":
            missing_headers.add(header_name)
        else:
            invalid_headers.setdefault(header_name, set()).add(err_type)

    if "x-appointment-token" in missing_headers or (
        "x-appointment-token" in invalid_headers
        and "string_too_short" in invalid_headers["x-appointment-token"]
    ):
        return (
            ErrorCode.VERIFICATION_FAILED,
            "X-Appointment-Token header is required for this appointment.",
        )
    if "idempotency-key" in missing_headers or (
        "idempotency-key" in invalid_headers
        and "string_too_short" in invalid_headers["idempotency-key"]
    ):
        return (
            ErrorCode.IDEMPOTENCY_KEY_REQUIRED,
            "Idempotency-Key header is required for this operation.",
        )
    if "if-match" in missing_headers or "if-match" in invalid_headers:
        return (
            ErrorCode.PRECONDITION_FAILED,
            'If-Match header must be a quoted strong appointment ETag (for example, "1").',
        )
    return None


_HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "options", "head"})


def _allowed_methods_for_request(app: FastAPI, request: Request) -> list[str]:
    """Collect the exact declared HTTP methods for the matched OpenAPI path (RFC 9110 Allow)."""
    route_obj = request.scope.get("route")
    path_format = getattr(route_obj, "path_format", None)
    if not isinstance(path_format, str):
        return []
    path_item = app.openapi().get("paths", {}).get(path_format, {})
    if not isinstance(path_item, dict):
        return []
    return sorted(method.upper() for method in path_item if method.lower() in _HTTP_METHODS)


def _sanitize_field_errors(validation_errors: Sequence[Any]) -> list[FieldError]:
    """Convert Pydantic/FastAPI validation errors to non-PII FieldError items."""
    items: list[FieldError] = []
    for err in validation_errors:
        if not isinstance(err, dict):
            continue
        loc = err.get("loc", ())
        if isinstance(loc, (list, tuple)) and loc:
            field_path = ".".join(str(part) for part in loc)
        else:
            field_path = "request"
        raw_msg = str(err.get("msg", "Invalid value."))
        safe_msg = scrub_pii_text(raw_msg)[:500] or "Invalid value."
        items.append(FieldError(field=field_path[:200], message=safe_msg))
    return items


def register_exception_handlers(app: FastAPI) -> None:  # noqa: C901
    """Register RFC 9457 exception handlers on the FastAPI application."""

    @app.exception_handler(SchedulingDomainError)
    async def _handle_domain_error(
        request: Request,
        exc: SchedulingDomainError,
    ) -> JSONResponse:
        headers: dict[str, str] | None = None
        if isinstance(exc, (VerificationLockedError, VerificationBusyError)):
            retry_after = max(1, exc.retry_after_seconds)
            headers = {"Retry-After": str(retry_after)}
        return problem_response(
            code=exc.code,
            detail=exc.detail,
            request=request,
            headers=headers,
        )

    @app.exception_handler(IdempotencyKeyRequiredError)
    async def _handle_missing_idempotency_key(
        request: Request,
        exc: IdempotencyKeyRequiredError,
    ) -> JSONResponse:
        return problem_response(
            code=ErrorCode.IDEMPOTENCY_KEY_REQUIRED,
            detail=exc.detail,
            request=request,
        )

    @app.exception_handler(GatewayAuthenticationError)
    async def _handle_gateway_auth_error(
        request: Request,
        exc: GatewayAuthenticationError,
    ) -> JSONResponse:
        return problem_response(
            code=ErrorCode.UNAUTHENTICATED,
            detail=exc.detail,
            request=request,
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(BadRequestHttpError)
    async def _handle_bad_request_error(
        request: Request,
        exc: BadRequestHttpError,
    ) -> JSONResponse:
        return problem_response(
            code=ErrorCode.VALIDATION_ERROR,
            detail=exc.detail,
            request=request,
            status_override=400,
            title_override="Bad request",
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        raw_errors = exc.errors()
        header_match = _missing_required_header_code(raw_errors)
        if header_match is not None:
            code, detail = header_match
            return problem_response(code=code, detail=detail, request=request)

        field_errors = _sanitize_field_errors(raw_errors)
        return problem_response(
            code=ErrorCode.VALIDATION_ERROR,
            detail="Request validation failed.",
            request=request,
            errors=field_errors or None,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        code = ErrorCode.VALIDATION_ERROR
        title = "Request error"
        if exc.status_code == 404:
            title = "Not found"
            code = ErrorCode.NOT_FOUND
        elif exc.status_code == 405:
            title = "Method not allowed"
            code = ErrorCode.METHOD_NOT_ALLOWED
        elif exc.status_code == 403:
            code = ErrorCode.VERIFICATION_FAILED
            title = "Forbidden"
        elif exc.status_code >= 500:
            code = ErrorCode.INTERNAL_ERROR
            title = "Internal server error"
        detail = str(exc.detail) if exc.detail else title
        headers = dict(exc.headers) if exc.headers else {}
        if exc.status_code == 405:
            allowed = _allowed_methods_for_request(app, request)
            if allowed:
                headers = {k: v for k, v in headers.items() if k.lower() != "allow"}
                headers["Allow"] = ", ".join(allowed)
        return problem_response(
            code=code,
            detail=detail,
            request=request,
            status_override=exc.status_code,
            title_override=title,
            headers=headers or None,
        )

    @app.exception_handler(Exception)
    async def _handle_unhandled_exception(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        _logger.error(
            "unhandled_api_error",
            error_type=type(exc).__name__,
            http_method=request.method,
            http_route=request.url.path,
            trace_id=current_trace_id(),
        )
        return problem_response(
            code=ErrorCode.INTERNAL_ERROR,
            detail="An unexpected internal error occurred.",
            request=request,
        )
