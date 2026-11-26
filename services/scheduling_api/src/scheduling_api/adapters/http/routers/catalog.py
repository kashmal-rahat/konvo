"""Read-only clinic catalog, insurance check, and staff handoff routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from riverbend_contracts import (
    PROBLEM_JSON_MEDIA_TYPE,
    AppointmentType,
    ClinicInfoResponse,
    CreateHandoffRequest,
    HandoffResponse,
    InsuranceCheckResponse,
    ProblemDetail,
)
from scheduling_api.adapters.http.auth import CallerContext
from scheduling_api.adapters.http.dependencies import (
    AppContainer,
    get_caller_context,
    get_container,
    to_handoff_response,
    to_insurance_response,
)

router = APIRouter(prefix="/v1", tags=["Clinic & Catalog"])


def _problem_responses(*statuses: int) -> dict[int | str, dict[str, Any]]:
    descriptions = {
        400: "Bad request",
        401: "Gateway authentication failed",
        403: "Forbidden / verification failed",
        422: "Validation or domain rule error",
    }
    return {
        status: {
            "description": descriptions.get(status, "Error"),
            "model": ProblemDetail,
            "content": {
                PROBLEM_JSON_MEDIA_TYPE: {
                    "schema": {"$ref": "#/components/schemas/ProblemDetail"},
                }
            },
        }
        for status in statuses
    }


@router.get(
    "/appointment-types",
    response_model=list[AppointmentType],
    responses=_problem_responses(401),
    summary="List outpatient appointment types",
)
async def list_appointment_types(
    _caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> list[AppointmentType]:
    """Return the four canonical outpatient appointment types from seed data."""
    return [
        AppointmentType(
            id=spec.id,
            name=spec.name,
            duration_minutes=spec.duration_minutes,
        )
        for spec in container.catalog.get_appointment_types()
    ]


@router.get(
    "/insurance",
    response_model=InsuranceCheckResponse,
    responses=_problem_responses(401, 422),
    summary="Check accepted insurance plan status",
)
async def check_insurance(
    plan: str = Query(
        ...,
        min_length=1,
        max_length=200,
        description="Insurance plan or carrier name to check against accepted plans.",
    ),
    _caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> InsuranceCheckResponse:
    """Deterministically classify a plan as accepted, ambiguous, or not_accepted."""
    match = container.check_insurance.execute(plan)
    return to_insurance_response(match)


@router.get(
    "/clinic-info",
    response_model=ClinicInfoResponse,
    responses=_problem_responses(401),
    summary="Get hospital contact info, office hours, and FAQs",
)
async def get_clinic_info(
    _caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> ClinicInfoResponse:
    """Return hospital address, directions, parking, transit, phone, hours, and FAQs."""
    return container.get_clinic_info.execute()


@router.post(
    "/handoffs",
    status_code=201,
    response_model=HandoffResponse,
    responses=_problem_responses(400, 401, 422),
    summary="Record a staff handoff request",
)
async def create_handoff(
    body: CreateHandoffRequest,
    _caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> HandoffResponse:
    """Persist a handoff record and return clinic phone and office hours summary."""
    result = await container.create_handoff.execute(
        reason=body.reason,
        conversation_ref=body.conversation_ref,
    )
    return to_handoff_response(result)
