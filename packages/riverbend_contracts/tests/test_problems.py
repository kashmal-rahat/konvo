"""Unit tests for RFC 9457 ProblemDetail and stable error codes."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from riverbend_contracts import (
    PROBLEM_JSON_MEDIA_TYPE,
    PROBLEM_TYPE_PREFIX,
    ErrorCode,
    FieldError,
    ProblemDetail,
)


@pytest.mark.unit
def test_problem_media_type_is_rfc_9457() -> None:
    assert PROBLEM_JSON_MEDIA_TYPE == "application/problem+json"
    assert PROBLEM_TYPE_PREFIX == "/problems/"


@pytest.mark.unit
def test_required_error_codes_present_and_stable() -> None:
    expected = {
        "slot_unavailable",
        "slot_in_past",
        "insufficient_lead_time",
        "outside_office_hours",
        "clinic_closed",
        "type_change_not_allowed",
        "slot_scope_mismatch",
        "invalid_slot_id",
        "slot_expired",
        "patient_conflict",
        "verification_failed",
        "verification_expired",
        "verification_locked",
        "invalid_state",
        "precondition_failed",
        "idempotency_key_required",
        "idempotency_in_progress",
        "idempotency_key_reused",
        "appointment_not_found",
        "invalid_date_range",
        "validation_error",
        "turn_in_progress",
        "session_expired",
        "rate_limited",
        "service_unavailable",
        "internal_error",
    }
    actual = {member.value for member in ErrorCode}
    assert expected.issubset(actual)


@pytest.mark.unit
def test_problem_detail_factory_and_json_round_trip() -> None:
    problem = ProblemDetail.from_error(
        code=ErrorCode.SLOT_UNAVAILABLE,
        status=409,
        title="Slot unavailable",
        detail="The requested appointment slot is no longer available.",
        instance="/v1/appointments",
        trace_id="0af7651916cd43dd8448eb211c80319c",
    )

    assert problem.type == "/problems/slot_unavailable"
    assert problem.status == 409
    assert problem.code is ErrorCode.SLOT_UNAVAILABLE

    payload = json.loads(problem.model_dump_json(exclude_none=True))
    assert payload == {
        "type": "/problems/slot_unavailable",
        "title": "Slot unavailable",
        "status": 409,
        "detail": "The requested appointment slot is no longer available.",
        "instance": "/v1/appointments",
        "code": "slot_unavailable",
        "trace_id": "0af7651916cd43dd8448eb211c80319c",
    }

    restored = ProblemDetail.model_validate(payload)
    assert restored == problem


@pytest.mark.unit
def test_problem_detail_with_field_errors() -> None:
    problem = ProblemDetail.from_error(
        code=ErrorCode.VALIDATION_ERROR,
        status=422,
        title="Validation failed",
        detail="One or more fields are invalid.",
        errors=[FieldError(field="slot_id", message="Field required")],
    )
    assert problem.errors is not None
    assert len(problem.errors) == 1
    assert problem.errors[0].field == "slot_id"


@pytest.mark.unit
@pytest.mark.parametrize("bad_status", [200, 399, 600])
def test_problem_detail_rejects_non_error_http_status(bad_status: int) -> None:
    with pytest.raises(ValidationError):
        ProblemDetail.from_error(
            code=ErrorCode.INTERNAL_ERROR,
            status=bad_status,
            title="Bad status",
            detail="Status must be 4xx or 5xx.",
        )


@pytest.mark.unit
def test_problem_detail_ignores_unknown_extension_members_per_rfc_9457() -> None:
    """RFC 9457 §3.2: consumers must ignore unrecognized extension members."""
    problem = ProblemDetail.model_validate(
        {
            "type": "/problems/internal_error",
            "title": "Error",
            "status": 500,
            "detail": "Unexpected failure",
            "code": "internal_error",
            "patient_name": "should-be-dropped",
            "retry_after": 60,
        }
    )
    dumped = problem.model_dump(exclude_none=True)
    assert "patient_name" not in dumped
    assert "retry_after" not in dumped
    assert problem.model_extra is None
