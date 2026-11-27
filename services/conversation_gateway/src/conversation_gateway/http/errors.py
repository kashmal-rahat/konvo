"""RFC 9457 application/problem+json error types and FastAPI exception handlers."""

from __future__ import annotations

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry import trace
from starlette.exceptions import HTTPException as StarletteHTTPException

from conversation_gateway.observability.telemetry import current_trace_id
from riverbend_agent.policy.redaction import redact_pii_for_logs
from riverbend_contracts import (
    PROBLEM_JSON_MEDIA_TYPE,
    ErrorCode,
    FieldError,
    ProblemDetail,
)

logger = structlog.get_logger(__name__)


class GatewayHttpError(Exception):
    """Structured HTTP error serialized as RFC 9457 ProblemDetail."""

    def __init__(
        self,
        *,
        status_code: int,
        code: ErrorCode,
        title: str,
        detail: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.title = title
        self.detail = detail
        self.headers = headers or {}


def problem_response(
    *,
    status_code: int,
    code: ErrorCode,
    title: str,
    detail: str,
    instance: str,
    errors: list[FieldError] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build an RFC 9457 application/problem+json JSONResponse."""
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attribute("riverbend.error_code", code.value)

    problem = ProblemDetail.from_error(
        code=code,
        status=status_code,
        title=title,
        detail=detail,
        instance=instance,
        trace_id=current_trace_id(),
        errors=errors,
    )
    return JSONResponse(
        status_code=status_code,
        content=problem.model_dump(mode="json", exclude_none=True),
        media_type=PROBLEM_JSON_MEDIA_TYPE,
        headers=headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register RFC 9457 handlers that never leak PII or raw stack traces."""

    @app.exception_handler(GatewayHttpError)
    async def _handle_gateway_error(request: Request, exc: GatewayHttpError) -> JSONResponse:
        return problem_response(
            status_code=exc.status_code,
            code=exc.code,
            title=exc.title,
            detail=exc.detail,
            instance=request.url.path,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        fields: list[FieldError] = []
        for err in exc.errors():
            loc_parts = [str(loc) for loc in err.get("loc", ())]
            field_path = ".".join(loc_parts)
            if "access_code" in loc_parts:
                safe_msg = "Invalid access code."
            else:
                safe_msg = redact_pii_for_logs(str(err.get("msg", "Invalid value")))
            fields.append(FieldError(field=field_path, message=safe_msg))
        return problem_response(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR,
            title="Validation Error",
            detail="Request validation failed.",
            instance=request.url.path,
            errors=fields,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if exc.status_code == 404:
            code = ErrorCode.NOT_FOUND
            title = "Not Found"
        elif exc.status_code == 405:
            code = ErrorCode.METHOD_NOT_ALLOWED
            title = "Method Not Allowed"
        else:
            code = ErrorCode.VALIDATION_ERROR
            title = "HTTP Error"
        return problem_response(
            status_code=exc.status_code,
            code=code,
            title=title,
            detail=str(exc.detail),
            instance=request.url.path,
            headers=dict(exc.headers) if exc.headers else None,
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        # Log ONLY exception type — never raw message or traceback that could carry PII.
        logger.error("unhandled_gateway_exception", error_type=type(exc).__name__)
        return problem_response(
            status_code=500,
            code=ErrorCode.INTERNAL_ERROR,
            title="Internal Server Error",
            detail="An unexpected error occurred.",
            instance=request.url.path,
        )
