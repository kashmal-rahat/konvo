"""RFC 9457 Problem Details models for HTTP API error responses."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from riverbend_contracts.enums import ErrorCode

PROBLEM_JSON_MEDIA_TYPE = "application/problem+json"
PROBLEM_TYPE_PREFIX = "/problems/"


class FieldError(BaseModel):
    """Non-PII field-level validation error detail."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    field: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=500)


class ProblemDetail(BaseModel):
    """RFC 9457 Problem Details payload with stable machine-readable error code.

    Uses extra="ignore" per RFC 9457 §3.2 so consumers ignore unrecognized
    extension members rather than failing to parse error responses.
    """

    model_config = ConfigDict(extra="ignore")

    type: str = Field(min_length=1)
    title: str = Field(min_length=1)
    status: int = Field(ge=400, le=599)
    detail: str = Field(min_length=1)
    code: ErrorCode
    instance: str | None = None
    trace_id: str | None = None
    errors: list[FieldError] | None = None

    @classmethod
    def from_error(
        cls,
        *,
        code: ErrorCode,
        status: int,
        title: str,
        detail: str,
        instance: str | None = None,
        trace_id: str | None = None,
        errors: list[FieldError] | None = None,
    ) -> ProblemDetail:
        """Build a canonical ProblemDetail with a stable relative problem URI."""
        return cls(
            type=f"{PROBLEM_TYPE_PREFIX}{code.value}",
            title=title,
            status=status,
            detail=detail,
            code=code,
            instance=instance,
            trace_id=trace_id,
            errors=errors,
        )
