"""Async HTTP client for scheduling-api with ID-token auth, traceparent, and safe retries."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import date
from datetime import time as dt_time
from typing import Any
from uuid import UUID

import httpx
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, TypeAdapter, ValidationError

from riverbend_agent.client.auth import (
    GoogleIdTokenProvider,
    IdTokenProvider,
    NoopIdTokenProvider,
)
from riverbend_agent.client.errors import (
    SchedulingApiError,
    SchedulingApiResponseError,
    SchedulingApiTimeoutError,
    SchedulingApiTransportError,
)
from riverbend_agent.config import AgentSettings
from riverbend_contracts import (
    AppointmentResponse,
    AppointmentType,
    AppointmentTypeId,
    AppointmentWithToken,
    AvailabilityResponse,
    BookAppointmentRequest,
    ClinicInfoResponse,
    CreateHandoffRequest,
    ErrorCode,
    HandoffResponse,
    InsuranceCheckResponse,
    ProblemDetail,
    ReplaceAppointmentRequest,
    ReplaceAppointmentResponse,
    RescheduleAppointmentRequest,
    SearchAppointmentsRequest,
    SearchAppointmentsResponse,
)

_APPOINTMENT_TYPES_ADAPTER = TypeAdapter(list[AppointmentType])
_TRACE_PROPAGATOR = TraceContextTextMapPropagator()
_BASE_BACKOFF_SECONDS = 0.05
_RNG = secrets.SystemRandom()


def _default_jitter() -> float:
    return _RNG.uniform(0.5, 1.0)


def _parse_retry_after(headers: httpx.Headers) -> int | None:
    raw = headers.get("retry-after")
    if raw is None:
        return None
    stripped = raw.strip()
    if stripped.isdigit():
        return int(stripped)
    return None


def _parse_problem_error(response: httpx.Response) -> SchedulingApiError:
    """Convert a non-2xx HTTP response into a safe SchedulingApiError without leaking raw HTML."""
    retry_after = _parse_retry_after(response.headers)
    try:
        payload = response.json()
        problem = ProblemDetail.model_validate(payload)
    except (ValueError, ValidationError):
        status = response.status_code
        if status in {502, 503, 504}:
            code = ErrorCode.SERVICE_UNAVAILABLE
            detail = "The scheduling service is temporarily unavailable."
        elif status >= 500:
            code = ErrorCode.INTERNAL_ERROR
            detail = "The scheduling service encountered an internal error."
        elif status in {401, 403}:
            # Non-problem+json 401/403 (e.g., Cloud Run IAM) is service auth, never verification_*.
            code = ErrorCode.UNAUTHENTICATED
            detail = "Service authentication or authorization failed."
        elif status == 404:
            code = ErrorCode.NOT_FOUND
            detail = "The requested scheduling resource was not found."
        elif status == 429:
            code = ErrorCode.RATE_LIMITED
            detail = "Too many requests to the scheduling service."
        else:
            code = ErrorCode.VALIDATION_ERROR
            detail = f"Scheduling service returned HTTP {status}."
        return SchedulingApiError(
            status_code=status,
            code=code,
            detail=detail,
            retry_after_seconds=retry_after,
        )

    return SchedulingApiError(
        status_code=response.status_code,
        code=problem.code,
        detail=problem.detail,
        retry_after_seconds=retry_after,
        trace_id=problem.trace_id,
        errors=problem.errors,
    )


def _validate_model_response[ModelT: BaseModel](
    response: httpx.Response,
    model_cls: type[ModelT],
) -> ModelT:
    """Parse and validate a 2xx JSON payload into a Pydantic model, or raise ResponseError."""
    try:
        payload = response.json()
        return model_cls.model_validate(payload)
    except (ValueError, ValidationError) as exc:
        raise SchedulingApiResponseError(
            "Scheduling API returned a malformed response payload."
        ) from exc


def _validate_appointment_types_response(response: httpx.Response) -> list[AppointmentType]:
    """Parse and validate a 2xx JSON list of AppointmentType models, or raise ResponseError."""
    try:
        payload = response.json()
        return _APPOINTMENT_TYPES_ADAPTER.validate_python(payload)
    except (ValueError, ValidationError) as exc:
        raise SchedulingApiResponseError(
            "Scheduling API returned a malformed appointment-types payload."
        ) from exc


class SchedulingApiClient:
    """Async httpx client for Riverbend scheduling-api."""

    def __init__(
        self,
        *,
        base_url: str,
        id_token_provider: IdTokenProvider,
        id_token_audience: str | None = None,
        timeout_seconds: float = 3.0,
        read_max_retries: int = 2,
        mutation_max_retries: int = 1,
        http_client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        jitter_fn: Callable[[], float] = _default_jitter,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._id_token_provider = id_token_provider
        self._id_token_audience = id_token_audience or self._base_url
        self._timeout_seconds = timeout_seconds
        self._read_max_retries = read_max_retries
        self._mutation_max_retries = mutation_max_retries
        self._sleep_fn = sleep_fn
        self._monotonic_fn = monotonic_fn
        self._jitter_fn = jitter_fn

        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(timeout_seconds),
            )
            self._owns_client = True

    @classmethod
    def from_settings(
        cls,
        settings: AgentSettings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> SchedulingApiClient:
        """Build a configured SchedulingApiClient from AgentSettings."""
        provider: IdTokenProvider = (
            GoogleIdTokenProvider() if settings.use_id_token_auth else NoopIdTokenProvider()
        )
        return cls(
            base_url=settings.scheduling_api_url,
            id_token_provider=provider,
            id_token_audience=settings.effective_id_token_audience,
            timeout_seconds=settings.tool_timeout_seconds,
            read_max_retries=settings.read_max_retries,
            mutation_max_retries=settings.mutation_max_retries,
            http_client=http_client,
        )

    async def __aenter__(self) -> SchedulingApiClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying httpx.AsyncClient if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    async def _build_headers(
        self,
        *,
        deadline: float,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
        verification_token: str | None = None,
        expected_version: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        # Propagate W3C traceparent/tracestate from the active OTel span.
        _TRACE_PROPAGATOR.inject(headers)

        remaining = deadline - self._monotonic_fn()
        if remaining <= 0:
            raise SchedulingApiTimeoutError("Scheduling API request exceeded timeout budget.")

        # Send Google OIDC ID token in Authorization: Bearer (never X-Serverless-Authorization).
        try:
            async with asyncio.timeout(remaining):
                bearer = await self._id_token_provider.get_token(self._id_token_audience)
        except TimeoutError as exc:
            raise SchedulingApiTimeoutError(
                "Service ID-token acquisition exceeded timeout budget."
            ) from exc
        except Exception as exc:
            raise SchedulingApiError(
                status_code=401,
                code=ErrorCode.UNAUTHENTICATED,
                detail="Service ID-token acquisition failed.",
            ) from exc
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"

        if client_ip_hash:
            headers["X-Client-Ip-Hash"] = client_ip_hash
        if session_ref_hash:
            headers["X-Session-Ref-Hash"] = session_ref_hash
        if verification_token:
            headers["X-Appointment-Token"] = verification_token
        if expected_version is not None:
            headers["If-Match"] = f'"{expected_version}"'
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        is_mutation: bool,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
        verification_token: str | None = None,
        expected_version: int | None = None,
        idempotency_key: str | None = None,
        allow_retry: bool = True,
    ) -> httpx.Response:
        if is_mutation and allow_retry:
            if not idempotency_key or not idempotency_key.strip():
                msg = "Idempotency-Key is required for retryable mutations."
                raise ValueError(msg)
            max_retries = self._mutation_max_retries
        elif not is_mutation and allow_retry:
            max_retries = self._read_max_retries
        else:
            max_retries = 0

        deadline = self._monotonic_fn() + self._timeout_seconds
        headers = await self._build_headers(
            deadline=deadline,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
            verification_token=verification_token,
            expected_version=expected_version,
            idempotency_key=idempotency_key.strip() if idempotency_key is not None else None,
        )

        for attempt in range(max_retries + 1):
            remaining = deadline - self._monotonic_fn()
            if remaining <= 0:
                raise SchedulingApiTimeoutError("Scheduling API request exceeded timeout budget.")

            try:
                async with asyncio.timeout(remaining):
                    response = await self._client.request(
                        method,
                        path,
                        params=params,
                        json=json_body,
                        headers=headers,
                        timeout=httpx.Timeout(remaining),
                    )
            except (httpx.TimeoutException, TimeoutError) as exc:
                if attempt >= max_retries:
                    raise SchedulingApiTimeoutError("Scheduling API request timed out.") from exc
                await self._backoff(attempt=attempt, deadline=deadline)
                continue
            except httpx.TransportError as exc:
                if attempt >= max_retries:
                    raise SchedulingApiTransportError(
                        "Unable to reach the scheduling API."
                    ) from exc
                await self._backoff(attempt=attempt, deadline=deadline)
                continue

            if 200 <= response.status_code < 300:
                return response

            api_error = _parse_problem_error(response)
            should_retry = (
                api_error.is_retryable_mutation if is_mutation else api_error.is_retryable_read
            )
            if should_retry and attempt < max_retries:
                await self._backoff(
                    attempt=attempt,
                    deadline=deadline,
                    retry_after_seconds=api_error.retry_after_seconds,
                    original_error=api_error,
                )
                continue
            raise api_error

        raise SchedulingApiTimeoutError("Scheduling API request exhausted retry attempts.")

    async def _backoff(
        self,
        *,
        attempt: int,
        deadline: float,
        retry_after_seconds: int | None = None,
        original_error: SchedulingApiError | None = None,
    ) -> None:
        remaining = deadline - self._monotonic_fn()
        if remaining <= 0:
            if original_error is not None:
                raise original_error
            raise SchedulingApiTimeoutError("Scheduling API request exceeded timeout budget.")
        if retry_after_seconds is not None:
            if retry_after_seconds >= remaining:
                if original_error is not None:
                    raise original_error
                raise SchedulingApiTimeoutError(
                    "Scheduling API Retry-After exceeds remaining timeout budget."
                )
            delay = min(float(retry_after_seconds), remaining)
        else:
            delay = min(_BASE_BACKOFF_SECONDS * (2**attempt) * self._jitter_fn(), remaining)
        await self._sleep_fn(delay)

    async def list_appointment_types(
        self,
        *,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> list[AppointmentType]:
        """GET /v1/appointment-types."""
        response = await self._request(
            "GET",
            "/v1/appointment-types",
            is_mutation=False,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_appointment_types_response(response)

    async def get_clinic_info(
        self,
        *,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> ClinicInfoResponse:
        """GET /v1/clinic-info."""
        response = await self._request(
            "GET",
            "/v1/clinic-info",
            is_mutation=False,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, ClinicInfoResponse)

    async def check_insurance(
        self,
        plan: str,
        *,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> InsuranceCheckResponse:
        """GET /v1/insurance?plan=..."""
        response = await self._request(
            "GET",
            "/v1/insurance",
            is_mutation=False,
            params={"plan": plan},
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, InsuranceCheckResponse)

    async def create_handoff(
        self,
        request: CreateHandoffRequest,
        *,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> HandoffResponse:
        """POST /v1/handoffs (non-idempotent; never blindly retried)."""
        response = await self._request(
            "POST",
            "/v1/handoffs",
            is_mutation=True,
            allow_retry=False,
            json_body=request.model_dump(mode="json", exclude_none=True),
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, HandoffResponse)

    async def find_availability(
        self,
        *,
        type_id: AppointmentTypeId,
        date_from: date,
        date_to: date,
        time_from: dt_time | None = None,
        time_to: dt_time | None = None,
        preferred_time: dt_time | None = None,
        limit: int = 6,
        cursor: str | None = None,
        for_appointment_id: UUID | None = None,
        verification_token: str | None = None,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AvailabilityResponse:
        """GET /v1/availability."""
        params: dict[str, Any] = {
            "type": type_id.value,
            "from": date_from.isoformat(),
            "to": date_to.isoformat(),
            "limit": limit,
        }
        if time_from is not None:
            params["time_from"] = time_from.strftime("%H:%M")
        if time_to is not None:
            params["time_to"] = time_to.strftime("%H:%M")
        if preferred_time is not None:
            params["preferred_time"] = preferred_time.strftime("%H:%M")
        if cursor is not None:
            params["cursor"] = cursor
        if for_appointment_id is not None:
            params["for_appointment_id"] = str(for_appointment_id)

        response = await self._request(
            "GET",
            "/v1/availability",
            is_mutation=False,
            params=params,
            verification_token=verification_token,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, AvailabilityResponse)

    async def search_appointments(
        self,
        request: SearchAppointmentsRequest,
        *,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> SearchAppointmentsResponse:
        """POST /v1/appointments:search (read-only patient lookup)."""
        response = await self._request(
            "POST",
            "/v1/appointments:search",
            is_mutation=False,
            json_body=request.model_dump(mode="json", exclude_none=True),
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, SearchAppointmentsResponse)

    async def get_appointment(
        self,
        appointment_id: UUID,
        *,
        verification_token: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AppointmentResponse:
        """GET /v1/appointments/{appointment_id}."""
        response = await self._request(
            "GET",
            f"/v1/appointments/{appointment_id}",
            is_mutation=False,
            verification_token=verification_token,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, AppointmentResponse)

    async def book_appointment(
        self,
        request: BookAppointmentRequest,
        *,
        idempotency_key: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AppointmentWithToken:
        """POST /v1/appointments (idempotent)."""
        response = await self._request(
            "POST",
            "/v1/appointments",
            is_mutation=True,
            json_body=request.model_dump(mode="json"),
            idempotency_key=idempotency_key,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, AppointmentWithToken)

    async def reschedule_appointment(
        self,
        appointment_id: UUID,
        request: RescheduleAppointmentRequest,
        *,
        verification_token: str,
        expected_version: int,
        idempotency_key: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AppointmentResponse:
        """PATCH /v1/appointments/{appointment_id} (same type enforced; idempotent)."""
        response = await self._request(
            "PATCH",
            f"/v1/appointments/{appointment_id}",
            is_mutation=True,
            json_body=request.model_dump(mode="json"),
            verification_token=verification_token,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, AppointmentResponse)

    async def cancel_appointment(
        self,
        appointment_id: UUID,
        *,
        verification_token: str,
        expected_version: int,
        idempotency_key: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AppointmentResponse:
        """POST /v1/appointments/{appointment_id}:cancel (idempotent)."""
        response = await self._request(
            "POST",
            f"/v1/appointments/{appointment_id}:cancel",
            is_mutation=True,
            verification_token=verification_token,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, AppointmentResponse)

    async def confirm_appointment(
        self,
        appointment_id: UUID,
        *,
        verification_token: str,
        expected_version: int,
        idempotency_key: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> AppointmentResponse:
        """POST /v1/appointments/{appointment_id}:confirm (idempotent)."""
        response = await self._request(
            "POST",
            f"/v1/appointments/{appointment_id}:confirm",
            is_mutation=True,
            verification_token=verification_token,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, AppointmentResponse)

    async def replace_appointment(
        self,
        appointment_id: UUID,
        request: ReplaceAppointmentRequest,
        *,
        verification_token: str,
        expected_version: int,
        idempotency_key: str,
        client_ip_hash: str | None = None,
        session_ref_hash: str | None = None,
    ) -> ReplaceAppointmentResponse:
        """POST /v1/appointments/{appointment_id}:replace (atomic cancel + rebook; idempotent)."""
        response = await self._request(
            "POST",
            f"/v1/appointments/{appointment_id}:replace",
            is_mutation=True,
            json_body=request.model_dump(mode="json"),
            verification_token=verification_token,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            client_ip_hash=client_ip_hash,
            session_ref_hash=session_ref_hash,
        )
        return _validate_model_response(response, ReplaceAppointmentResponse)
