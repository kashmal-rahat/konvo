"""Liveness (/healthz) and readiness (/readyz) probe routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from riverbend_contracts import PROBLEM_JSON_MEDIA_TYPE, ErrorCode, HealthResponse, ProblemDetail
from scheduling_api.adapters.http.dependencies import AppContainer, get_container
from scheduling_api.adapters.http.errors import problem_response

router = APIRouter(tags=["Health"])


@router.get(
    "/healthz",
    response_model=HealthResponse,
    summary="Liveness probe",
)
async def healthz(
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> HealthResponse:
    """Return 200 ok when the HTTP process is alive."""
    return HealthResponse(status="ok", service=container.settings.service_name)


@router.get(
    "/readyz",
    response_model=HealthResponse,
    responses={
        503: {
            "description": "Service dependencies unavailable",
            "model": ProblemDetail,
            "content": {
                PROBLEM_JSON_MEDIA_TYPE: {
                    "schema": {"$ref": "#/components/schemas/ProblemDetail"},
                }
            },
        }
    },
    summary="Readiness probe",
)
async def readyz(
    request: Request,
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> HealthResponse | JSONResponse:
    """Verify database and catalog readiness; return 503 problem+json if degraded."""
    healthy = await container.health_check()
    if not healthy:
        return problem_response(
            code=ErrorCode.SERVICE_UNAVAILABLE,
            detail="Scheduling service dependencies are not ready.",
            request=request,
        )
    return HealthResponse(status="ok", service=container.settings.service_name)
