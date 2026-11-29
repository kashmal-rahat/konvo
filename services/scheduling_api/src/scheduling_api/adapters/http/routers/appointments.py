"""Appointment CRUD and AIP-136 custom-method routes (:search, :cancel, :confirm, :replace)."""

from __future__ import annotations

from datetime import UTC, timedelta
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse

from riverbend_contracts import (
    PROBLEM_JSON_MEDIA_TYPE,
    AppointmentResponse,
    AppointmentWithToken,
    BookAppointmentRequest,
    ProblemDetail,
    ReplaceAppointmentRequest,
    ReplaceAppointmentResponse,
    RescheduleAppointmentRequest,
    SearchAppointmentsRequest,
    SearchAppointmentsResponse,
)
from scheduling_api.adapters.http.auth import CallerContext
from scheduling_api.adapters.http.dependencies import (
    AppContainer,
    get_caller_context,
    get_container,
    to_appointment_summary,
)
from scheduling_api.adapters.http.idempotency import (
    execute_idempotent,
    format_etag,
    parse_if_match,
)
from scheduling_api.domain.errors import AppointmentNotFoundError, VerificationFailedError
from scheduling_api.domain.models import IdempotencyCompletion, IdempotencyRecord
from scheduling_api.domain.normalization import normalize_patient_name

router = APIRouter(prefix="/v1", tags=["Appointments"])

# How long after expiry a genuine X-Appointment-Token may still replay a completed idempotent
# write. Covers the gateway's 5 s commit grace and reconciliation retries with a wide margin
# while keeping any fresh token a replay returns close to the original response (F-03).
REPLAY_TOKEN_EXPIRY_GRACE = timedelta(seconds=30)


def _problem_responses(*statuses: int) -> dict[int | str, dict[str, Any]]:
    descriptions = {
        400: "Bad request (missing Idempotency-Key or X-Session-Ref-Hash header, or invalid body)",
        401: "Gateway authentication failed",
        403: "Patient verification failed or expired",
        404: "Appointment not found",
        409: "Conflict (slot unavailable, patient conflict, invalid state, or in progress)",
        412: "Precondition failed (stale or invalid If-Match ETag)",
        422: "Validation or scheduling rule violation",
        429: "Verification temporarily locked out",
        503: "Service temporarily busy or unavailable",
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


def _require_non_empty_token(raw_token: str) -> str:
    cleaned = raw_token.strip()
    if not cleaned:
        raise VerificationFailedError("X-Appointment-Token header must not be empty.")
    return cleaned


def _verify_appointment_token(
    *,
    container: AppContainer,
    appointment_id: UUID,
    raw_token: str,
) -> str:
    """Route-level token check for mutating routes.

    Signature and appointment binding are always enforced. A token up to
    ``REPLAY_TOKEN_EXPIRY_GRACE`` past expiry is let through so that a reconciliation retry
    can replay an idempotent write that already completed (F-03). It cannot start a new write:
    each use case re-verifies the token with no grace before writing, and a new execution with
    an expired token is rejected with verification_expired and its lease released.
    """
    token = _require_non_empty_token(raw_token)
    container.appointment_signer.verify(
        token,
        expected_appointment_id=appointment_id,
        now=container.clock.now(),
        expiry_grace=REPLAY_TOKEN_EXPIRY_GRACE,
    )
    return token


# Note on route registration order:
# Specific AIP-136 custom-method paths (:search, :cancel, :confirm, :replace) MUST be registered
# before generic /appointments/{appointment_id} so Starlette never matches "<uuid>:cancel" as
# {appointment_id} and always returns RFC 9110 405 + accurate Allow headers on wrong methods.


@router.post(
    "/appointments:search",
    response_model=SearchAppointmentsResponse,
    responses=_problem_responses(400, 401, 422, 429, 503),
    summary="Look up appointments by confirmation code or patient name and DOB",
)
async def search_appointments(
    body: SearchAppointmentsRequest,
    caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> SearchAppointmentsResponse:
    """Verify a patient and return matching appointments with scoped verification tokens."""
    if body.code is not None:
        matches = await container.search_appointments.by_code(
            code=body.code,
            client_key_hash=caller.client_key_hash,
        )
    else:
        if body.name is None or body.dob is None:  # pragma: no cover - enforced by model_validator
            raise VerificationFailedError("Provide either code or both name and dob.")
        matches = await container.search_appointments.by_patient(
            name=body.name,
            dob=body.dob,
            client_key_hash=caller.client_key_hash,
            include_recent=body.include_recent,
        )

    return SearchAppointmentsResponse(
        results=[
            AppointmentWithToken(
                appointment=to_appointment_summary(
                    item.appointment, catalog=container.catalog, clock=container.clock
                ),
                verification_token=item.verification_token,
                verification_token_expires_at=item.verification_token_expires_at,
            )
            for item in matches
        ]
    )


@router.post(
    "/appointments/{appointment_id}:cancel",
    response_model=AppointmentResponse,
    responses=_problem_responses(400, 401, 403, 404, 409, 412, 422),
    summary="Cancel an upcoming appointment",
)
async def cancel_appointment(
    appointment_id: UUID,
    request: Request,
    x_appointment_token: str = Header(
        ...,
        alias="X-Appointment-Token",
        min_length=1,
        max_length=1024,
        description="Opaque HMAC-signed appointment verification token.",
    ),
    if_match: str = Header(
        ...,
        alias="If-Match",
        min_length=3,
        description='Current strong ETag of the appointment (for example, "1").',
    ),
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=1,
        max_length=128,
        description="Unique idempotency key for safe retries.",
    ),
    caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> Response:
    """Soft-cancel a future appointment and return its final state."""
    token = _verify_appointment_token(
        container=container, appointment_id=appointment_id, raw_token=x_appointment_token
    )
    expected_version = parse_if_match(if_match)
    canonical_payload = {
        "appointment_id": str(appointment_id),
        "expected_version": expected_version,
    }

    async def _execute(completion: IdempotencyCompletion) -> Response:
        cancelled = await container.cancel_appointment.execute(
            appointment_id=appointment_id,
            verification_token=token,
            expected_version=expected_version,
            actor=caller.caller,
            idempotency_completion=completion,
        )
        dto = AppointmentResponse(
            appointment=to_appointment_summary(
                cancelled, catalog=container.catalog, clock=container.clock
            )
        )
        return JSONResponse(
            status_code=200,
            content=dto.model_dump(mode="json"),
            headers={"ETag": format_etag(cancelled.version)},
        )

    async def _replay(record: IdempotencyRecord) -> Response:
        return await _replay_single_appointment(container=container, record=record)

    return await execute_idempotent(
        request=request,
        caller=caller,
        route="POST /v1/appointments/{id}:cancel",
        raw_idempotency_key=idempotency_key,
        request_payload=canonical_payload,
        success_status=200,
        event_type="cancelled",
        store=container.idempotency_store,
        hasher=container.hasher,
        clock=container.clock,
        execute_action=_execute,
        replay_completed=_replay,
    )


@router.post(
    "/appointments/{appointment_id}:confirm",
    response_model=AppointmentResponse,
    responses=_problem_responses(400, 401, 403, 404, 409, 412, 422),
    summary="Confirm attendance for an upcoming appointment",
)
async def confirm_appointment(
    appointment_id: UUID,
    request: Request,
    x_appointment_token: str = Header(
        ...,
        alias="X-Appointment-Token",
        min_length=1,
        max_length=1024,
        description="Opaque HMAC-signed appointment verification token.",
    ),
    if_match: str = Header(
        ...,
        alias="If-Match",
        min_length=3,
        description='Current strong ETag of the appointment (for example, "1").',
    ),
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=1,
        max_length=128,
        description="Unique idempotency key for safe retries.",
    ),
    caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> Response:
    """Transition a future booked appointment to confirmed."""
    token = _verify_appointment_token(
        container=container, appointment_id=appointment_id, raw_token=x_appointment_token
    )
    expected_version = parse_if_match(if_match)
    canonical_payload = {
        "appointment_id": str(appointment_id),
        "expected_version": expected_version,
    }

    async def _execute(completion: IdempotencyCompletion) -> Response:
        confirmed = await container.confirm_appointment.execute(
            appointment_id=appointment_id,
            verification_token=token,
            expected_version=expected_version,
            actor=caller.caller,
            idempotency_completion=completion,
        )
        dto = AppointmentResponse(
            appointment=to_appointment_summary(
                confirmed, catalog=container.catalog, clock=container.clock
            )
        )
        return JSONResponse(
            status_code=200,
            content=dto.model_dump(mode="json"),
            headers={"ETag": format_etag(confirmed.version)},
        )

    async def _replay(record: IdempotencyRecord) -> Response:
        return await _replay_single_appointment(container=container, record=record)

    return await execute_idempotent(
        request=request,
        caller=caller,
        route="POST /v1/appointments/{id}:confirm",
        raw_idempotency_key=idempotency_key,
        request_payload=canonical_payload,
        success_status=200,
        event_type="confirmed",
        store=container.idempotency_store,
        hasher=container.hasher,
        clock=container.clock,
        execute_action=_execute,
        replay_completed=_replay,
    )


@router.post(
    "/appointments/{appointment_id}:replace",
    response_model=ReplaceAppointmentResponse,
    responses=_problem_responses(400, 401, 403, 404, 409, 412, 422),
    summary="Atomically cancel and rebook an appointment (supports changing type)",
)
async def replace_appointment(
    appointment_id: UUID,
    request: Request,
    body: ReplaceAppointmentRequest,
    x_appointment_token: str = Header(
        ...,
        alias="X-Appointment-Token",
        min_length=1,
        max_length=1024,
        description="Opaque HMAC-signed appointment verification token.",
    ),
    if_match: str = Header(
        ...,
        alias="If-Match",
        min_length=3,
        description='Current strong ETag of the appointment (for example, "1").',
    ),
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=1,
        max_length=128,
        description="Unique idempotency key for safe retries.",
    ),
    caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> Response:
    """Cancel the original appointment and book a replacement in one atomic transaction."""
    token = _verify_appointment_token(
        container=container, appointment_id=appointment_id, raw_token=x_appointment_token
    )
    expected_version = parse_if_match(if_match)
    canonical_payload = {
        "appointment_id": str(appointment_id),
        "slot_id": body.slot_id,
        "expected_version": expected_version,
    }

    async def _execute(completion: IdempotencyCompletion) -> Response:
        replaced = await container.replace_appointment.execute(
            appointment_id=appointment_id,
            slot_id=body.slot_id,
            verification_token=token,
            expected_version=expected_version,
            actor=caller.caller,
            idempotency_completion=completion,
        )
        dto = ReplaceAppointmentResponse(
            cancelled_appointment=to_appointment_summary(
                replaced.cancelled_appointment, catalog=container.catalog, clock=container.clock
            ),
            new_appointment=to_appointment_summary(
                replaced.new_appointment, catalog=container.catalog, clock=container.clock
            ),
            verification_token=replaced.verification_token,
            verification_token_expires_at=replaced.verification_token_expires_at,
        )
        return JSONResponse(
            status_code=200,
            content=dto.model_dump(mode="json"),
            headers={
                "ETag": format_etag(replaced.new_appointment.version),
                "Location": f"/v1/appointments/{replaced.new_appointment.id}",
            },
        )

    async def _replay(record: IdempotencyRecord) -> Response:
        if record.appointment_id is None or record.replaced_appointment_id is None:
            raise AppointmentNotFoundError("Appointment not found.")
        cancelled = await container.repo.get_by_id(record.replaced_appointment_id)
        new_appt = await container.repo.get_by_id(record.appointment_id)
        if cancelled is None or new_appt is None:
            raise AppointmentNotFoundError("Appointment not found.")
        now_utc = container.clock.now().astimezone(UTC)
        fresh_token, expires_at = container.appointment_signer.sign(
            appointment_id=new_appt.id, now=now_utc
        )
        dto = ReplaceAppointmentResponse(
            cancelled_appointment=to_appointment_summary(
                cancelled, catalog=container.catalog, clock=container.clock
            ),
            new_appointment=to_appointment_summary(
                new_appt, catalog=container.catalog, clock=container.clock
            ),
            verification_token=fresh_token,
            verification_token_expires_at=expires_at,
        )
        return JSONResponse(
            status_code=record.http_status or 200,
            content=dto.model_dump(mode="json"),
            headers={
                "ETag": format_etag(new_appt.version),
                "Location": f"/v1/appointments/{new_appt.id}",
            },
        )

    return await execute_idempotent(
        request=request,
        caller=caller,
        route="POST /v1/appointments/{id}:replace",
        raw_idempotency_key=idempotency_key,
        request_payload=canonical_payload,
        success_status=200,
        event_type="replaced",
        store=container.idempotency_store,
        hasher=container.hasher,
        clock=container.clock,
        execute_action=_execute,
        replay_completed=_replay,
    )


@router.post(
    "/appointments",
    status_code=201,
    response_model=AppointmentWithToken,
    responses=_problem_responses(400, 401, 403, 409, 422),
    summary="Book a new outpatient appointment",
)
async def book_appointment(
    request: Request,
    body: BookAppointmentRequest,
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=1,
        max_length=128,
        description="Unique idempotency key for safe retries.",
    ),
    caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> Response:
    """Book an appointment from an unscoped signed slot_id and return a verification token."""
    clean_name = " ".join(body.patient.name.split())
    canonical_payload = {
        "slot_id": body.slot_id,
        "patient_name": clean_name,
        "patient_name_key": normalize_patient_name(clean_name),
        "patient_dob": body.patient.dob.isoformat(),
    }

    async def _execute(completion: IdempotencyCompletion) -> Response:
        result = await container.book_appointment.execute(
            slot_id=body.slot_id,
            patient_name=body.patient.name,
            patient_dob=body.patient.dob,
            actor=caller.caller,
            idempotency_completion=completion,
        )
        dto = AppointmentWithToken(
            appointment=to_appointment_summary(
                result.appointment, catalog=container.catalog, clock=container.clock
            ),
            verification_token=result.verification_token,
            verification_token_expires_at=result.verification_token_expires_at,
        )
        return JSONResponse(
            status_code=201,
            content=dto.model_dump(mode="json"),
            headers={
                "ETag": format_etag(result.appointment.version),
                "Location": f"/v1/appointments/{result.appointment.id}",
            },
        )

    async def _replay(record: IdempotencyRecord) -> Response:
        if record.appointment_id is None:
            raise AppointmentNotFoundError("Appointment not found.")
        current = await container.repo.get_by_id(record.appointment_id)
        if current is None:
            raise AppointmentNotFoundError("Appointment not found.")
        now_utc = container.clock.now().astimezone(UTC)
        token, expires_at = container.appointment_signer.sign(
            appointment_id=current.id, now=now_utc
        )
        dto = AppointmentWithToken(
            appointment=to_appointment_summary(
                current, catalog=container.catalog, clock=container.clock
            ),
            verification_token=token,
            verification_token_expires_at=expires_at,
        )
        return JSONResponse(
            status_code=record.http_status or 201,
            content=dto.model_dump(mode="json"),
            headers={
                "ETag": format_etag(current.version),
                "Location": f"/v1/appointments/{current.id}",
            },
        )

    return await execute_idempotent(
        request=request,
        caller=caller,
        route="POST /v1/appointments",
        raw_idempotency_key=idempotency_key,
        request_payload=canonical_payload,
        success_status=201,
        event_type="booked",
        store=container.idempotency_store,
        hasher=container.hasher,
        clock=container.clock,
        execute_action=_execute,
        replay_completed=_replay,
    )


@router.get(
    "/appointments/{appointment_id:uuid}",
    response_model=AppointmentResponse,
    responses=_problem_responses(401, 403, 404, 422),
    summary="Fetch a single appointment by ID",
)
async def get_appointment(
    appointment_id: UUID,
    response: Response,
    x_appointment_token: str = Header(
        ...,
        alias="X-Appointment-Token",
        min_length=1,
        max_length=1024,
        description="Opaque HMAC-signed appointment verification token.",
    ),
    _caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> AppointmentResponse:
    """Return a single verified appointment with its current ETag."""
    token = _require_non_empty_token(x_appointment_token)
    appointment = await container.get_appointment.execute(
        appointment_id=appointment_id,
        verification_token=token,
    )
    response.headers["ETag"] = format_etag(appointment.version)
    return AppointmentResponse(
        appointment=to_appointment_summary(
            appointment, catalog=container.catalog, clock=container.clock
        )
    )


@router.patch(
    "/appointments/{appointment_id:uuid}",
    response_model=AppointmentResponse,
    responses=_problem_responses(400, 401, 403, 404, 409, 412, 422),
    summary="Reschedule an appointment (same appointment type enforced)",
)
async def reschedule_appointment(
    appointment_id: UUID,
    request: Request,
    body: RescheduleAppointmentRequest,
    x_appointment_token: str = Header(
        ...,
        alias="X-Appointment-Token",
        min_length=1,
        max_length=1024,
        description="Opaque HMAC-signed appointment verification token.",
    ),
    if_match: str = Header(
        ...,
        alias="If-Match",
        min_length=3,
        description='Current strong ETag of the appointment (for example, "1").',
    ),
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=1,
        max_length=128,
        description="Unique idempotency key for safe retries.",
    ),
    caller: CallerContext = Depends(get_caller_context),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> Response:
    """Reschedule an appointment to a new slot of the same appointment type."""
    token = _verify_appointment_token(
        container=container, appointment_id=appointment_id, raw_token=x_appointment_token
    )
    expected_version = parse_if_match(if_match)
    canonical_payload = {
        "appointment_id": str(appointment_id),
        "slot_id": body.slot_id,
        "expected_version": expected_version,
    }

    async def _execute(completion: IdempotencyCompletion) -> Response:
        updated = await container.reschedule_appointment.execute(
            appointment_id=appointment_id,
            slot_id=body.slot_id,
            verification_token=token,
            expected_version=expected_version,
            actor=caller.caller,
            idempotency_completion=completion,
        )
        dto = AppointmentResponse(
            appointment=to_appointment_summary(
                updated, catalog=container.catalog, clock=container.clock
            )
        )
        return JSONResponse(
            status_code=200,
            content=dto.model_dump(mode="json"),
            headers={"ETag": format_etag(updated.version)},
        )

    async def _replay(record: IdempotencyRecord) -> Response:
        return await _replay_single_appointment(container=container, record=record)

    return await execute_idempotent(
        request=request,
        caller=caller,
        route="PATCH /v1/appointments/{id}",
        raw_idempotency_key=idempotency_key,
        request_payload=canonical_payload,
        success_status=200,
        event_type="rescheduled",
        store=container.idempotency_store,
        hasher=container.hasher,
        clock=container.clock,
        execute_action=_execute,
        replay_completed=_replay,
    )


async def _replay_single_appointment(
    *,
    container: AppContainer,
    record: IdempotencyRecord,
) -> Response:
    if record.appointment_id is None:
        raise AppointmentNotFoundError("Appointment not found.")
    current = await container.repo.get_by_id(record.appointment_id)
    if current is None:
        raise AppointmentNotFoundError("Appointment not found.")
    dto = AppointmentResponse(
        appointment=to_appointment_summary(
            current, catalog=container.catalog, clock=container.clock
        )
    )
    return JSONResponse(
        status_code=record.http_status or 200,
        content=dto.model_dump(mode="json"),
        headers={"ETag": format_etag(current.version)},
    )
