"""Availability search route (GET /v1/availability)."""

from __future__ import annotations

from datetime import date, time
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from pydantic import WithJsonSchema

from riverbend_contracts import (
    PROBLEM_JSON_MEDIA_TYPE,
    AppointmentTypeId,
    AvailabilityResponse,
    ProblemDetail,
)
from scheduling_api.adapters.http.auth import CallerContext
from scheduling_api.adapters.http.dependencies import (
    AppContainer,
    get_caller_context,
    get_container,
    to_availability_response,
)
from scheduling_api.domain.models import DEFAULT_AVAILABILITY_LIMIT, MAX_AVAILABILITY_LIMIT

router = APIRouter(prefix="/v1", tags=["Availability"])


def _problem_responses(*statuses: int) -> dict[int | str, dict[str, Any]]:
    descriptions = {
        401: "Gateway authentication failed",
        403: "Verification failed or expired",
        422: "Invalid query parameters or date range",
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


_LocalTimeParam = Annotated[
    time,
    WithJsonSchema(
        {
            "type": "string",
            "pattern": r"^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?$",
        }
    ),
]


@router.get(
    "/availability",
    response_model=AvailabilityResponse,
    responses=_problem_responses(401, 403, 422),
    summary="Find open appointment slots and per-day summaries",
)
async def find_availability(
    appointment_type: Annotated[
        AppointmentTypeId,
        Query(alias="type", description="Appointment type identifier."),
    ],
    date_from: Annotated[
        date,
        Query(
            alias="from",
            description="Inclusive start local date (YYYY-MM-DD in America/Denver).",
        ),
    ],
    date_to: Annotated[
        date,
        Query(
            alias="to",
            description="Inclusive end local date (YYYY-MM-DD in America/Denver).",
        ),
    ],
    time_from: Annotated[
        _LocalTimeParam | None,
        Query(description="Optional inclusive earliest local start time (HH:MM)."),
    ] = None,
    time_to: Annotated[
        _LocalTimeParam | None,
        Query(description="Optional inclusive latest local start time (HH:MM)."),
    ] = None,
    preferred_time: Annotated[
        _LocalTimeParam | None,
        Query(description="Optional local target time to rank closest open slots first."),
    ] = None,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_AVAILABILITY_LIMIT,
            description="Maximum number of slots to return per page (1..20).",
        ),
    ] = DEFAULT_AVAILABILITY_LIMIT,
    cursor: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=1024,
            description="Opaque HMAC-signed pagination cursor from a prior availability response.",
        ),
    ] = None,
    for_appointment_id: Annotated[
        UUID | None,
        Query(
            description=(
                "Optional appointment UUID being rescheduled or replaced; ignores that "
                "appointment's own booking and binds returned slot_ids to it. "
                "Requires X-Appointment-Token."
            ),
        ),
    ] = None,
    x_appointment_token: Annotated[
        str | None,
        Header(
            alias="X-Appointment-Token",
            description="Required when for_appointment_id is supplied.",
        ),
    ] = None,
    _caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> AvailabilityResponse:
    """Compute open slots in America/Denver time with HMAC-signed slot_id tokens."""
    page = await container.find_availability.execute(
        type_id=appointment_type,
        date_from=date_from,
        date_to=date_to,
        time_from=time_from,
        time_to=time_to,
        preferred_time=preferred_time,
        limit=limit,
        cursor=cursor,
        for_appointment_id=for_appointment_id,
        verification_token=x_appointment_token.strip() if x_appointment_token else None,
    )
    return to_availability_response(page)
