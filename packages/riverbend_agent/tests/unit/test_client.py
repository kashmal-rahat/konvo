"""Unit tests for SchedulingApiClient using respx."""

from __future__ import annotations

import base64
import json
from datetime import date, time

import httpx
import pytest
import respx
from opentelemetry.sdk.trace import TracerProvider

from riverbend_agent.client import (
    GoogleIdTokenProvider,
    NoopIdTokenProvider,
    SchedulingApiClient,
    SchedulingApiError,
    SchedulingApiTimeoutError,
    SchedulingApiTransportError,
)
from riverbend_contracts import (
    AppointmentTypeId,
    BookAppointmentRequest,
    CreateHandoffRequest,
    ErrorCode,
    PatientInput,
    ReplaceAppointmentRequest,
    RescheduleAppointmentRequest,
    SearchAppointmentsRequest,
)

from .conftest import (
    APPT_ID_1,
    APPT_ID_2,
    BASE_URL,
    make_appointment_payload,
    make_slot_payload,
    make_token_expiry,
)


class StaticTokenProvider:
    """Test token provider returning a fixed bearer token and recording audiences."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.audiences: list[str] = []

    async def get_token(self, audience: str) -> str | None:
        self.audiences.append(audience)
        return self.token


async def _instant_sleep(_seconds: float) -> None:
    return None


@respx.mock
async def test_client_propagates_id_token_traceparent_and_gateway_headers() -> None:
    """ID token uses Authorization: Bearer (never X-Serverless-Authorization) + W3C traceparent."""
    token_provider = StaticTokenProvider("google-signed-oidc-jwt")
    route = respx.get(f"{BASE_URL}/v1/appointment-types").mock(
        return_value=httpx.Response(
            200,
            json=[{"id": "lab-work", "name": "Lab Work", "duration_minutes": 15}],
        )
    )

    provider = TracerProvider()
    tracer = provider.get_tracer("test")

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=token_provider,
        id_token_audience=BASE_URL,
        sleep_fn=_instant_sleep,
    ) as client:
        with tracer.start_as_current_span("agent-tool-test") as span:
            expected_trace_id = f"{span.get_span_context().trace_id:032x}"
            types = await client.list_appointment_types(
                client_ip_hash="1" * 64,
                session_ref_hash="2" * 64,
            )

    assert len(types) == 1
    assert types[0].id == AppointmentTypeId.LAB_WORK
    assert token_provider.audiences == [BASE_URL]

    sent_headers = route.calls[0].request.headers
    assert sent_headers["authorization"] == "Bearer google-signed-oidc-jwt"
    assert "x-serverless-authorization" not in sent_headers
    assert sent_headers["x-client-ip-hash"] == "1" * 64
    assert sent_headers["x-session-ref-hash"] == "2" * 64
    assert expected_trace_id in sent_headers["traceparent"]


@respx.mock
async def test_client_read_retries_twice_with_backoff_then_succeeds() -> None:
    """Read requests retry up to 2 times on 503/transport errors and succeed on attempt 3."""
    sleeps: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    route = respx.get(f"{BASE_URL}/v1/insurance").mock(
        side_effect=[
            httpx.ConnectError("transient connect error"),
            httpx.Response(
                503,
                json={
                    "type": "/problems/service_unavailable",
                    "title": "Service unavailable",
                    "status": 503,
                    "detail": "Temporarily unavailable",
                    "code": "service_unavailable",
                },
            ),
            httpx.Response(
                200,
                json={
                    "status": "accepted",
                    "query": "Aetna",
                    "matched_plan": "Aetna",
                    "candidates": [],
                    "notes": "Accepted.",
                },
            ),
        ]
    )

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        read_max_retries=2,
        sleep_fn=_record_sleep,
    ) as client:
        result = await client.check_insurance("Aetna")

    assert result.matched_plan == "Aetna"
    assert route.call_count == 3
    assert len(sleeps) == 2
    assert all(delay > 0 for delay in sleeps)


@respx.mock
async def test_client_does_not_retry_4xx_read_errors() -> None:
    """4xx errors like 403 verification_expired or 429 verification_locked are never retried."""
    route = respx.post(f"{BASE_URL}/v1/appointments:search").mock(
        return_value=httpx.Response(
            429,
            headers={"Retry-After": "900"},
            json={
                "type": "/problems/verification_locked",
                "title": "Verification locked",
                "status": 429,
                "detail": "Too many failed verification attempts.",
                "code": "verification_locked",
                "trace_id": "abc123",
            },
        )
    )

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        read_max_retries=2,
        sleep_fn=_instant_sleep,
    ) as client:
        with pytest.raises(SchedulingApiError) as exc_info:
            await client.search_appointments(SearchAppointmentsRequest(code="7KQ4M2XD"))

    assert route.call_count == 1
    assert exc_info.value.status_code == 429
    assert exc_info.value.code == ErrorCode.VERIFICATION_LOCKED
    assert exc_info.value.retry_after_seconds == 900
    assert exc_info.value.trace_id == "abc123"


@respx.mock
async def test_client_mutation_retries_only_with_identical_idempotency_key() -> None:
    """Mutations retry on 409 idempotency_in_progress / 503 with the exact same Idempotency-Key."""
    route = respx.post(f"{BASE_URL}/v1/appointments").mock(
        side_effect=[
            httpx.Response(
                409,
                json={
                    "type": "/problems/idempotency_in_progress",
                    "title": "Request in progress",
                    "status": 409,
                    "detail": "Another request is currently in progress.",
                    "code": "idempotency_in_progress",
                },
            ),
            httpx.Response(
                201,
                json={
                    "appointment": make_appointment_payload(),
                    "verification_token": "tok-1",
                    "verification_token_expires_at": make_token_expiry(),
                },
            ),
        ]
    )

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        mutation_max_retries=1,
        sleep_fn=_instant_sleep,
    ) as client:
        res = await client.book_appointment(
            BookAppointmentRequest(
                slot_id="slot-1",
                patient=PatientInput(name="Jane Doe", dob=date(1990, 5, 14)),
            ),
            idempotency_key="pa-same-key-001",
            session_ref_hash="a" * 64,
        )

    assert res.appointment.id == APPT_ID_1
    assert route.call_count == 2
    assert route.calls[0].request.headers["idempotency-key"] == "pa-same-key-001"
    assert route.calls[1].request.headers["idempotency-key"] == "pa-same-key-001"


@respx.mock
async def test_client_mutation_requires_non_empty_idempotency_key() -> None:
    """Passing a blank Idempotency-Key raises ValueError before sending any HTTP request."""
    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
    ) as client:
        with pytest.raises(ValueError, match="Idempotency-Key"):
            await client.cancel_appointment(
                APPT_ID_1,
                verification_token="tok",
                expected_version=1,
                idempotency_key="   ",
            )


@respx.mock
async def test_client_handoff_is_not_retried_without_idempotency_key() -> None:
    """POST /v1/handoffs has no Idempotency-Key and must not retry after a 503/timeout."""
    route = respx.post(f"{BASE_URL}/v1/handoffs").mock(
        side_effect=httpx.ReadTimeout("timed out after sending")
    )

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        read_max_retries=2,
        mutation_max_retries=2,
        sleep_fn=_instant_sleep,
    ) as client:
        with pytest.raises(SchedulingApiTimeoutError):
            await client.create_handoff(CreateHandoffRequest(reason="Needs billing help"))

    assert route.call_count == 1


@respx.mock
async def test_client_timeout_and_transport_error_mapping() -> None:
    """Exhausted transport errors raise SchedulingApiTransportError; timeouts raise TimeoutError."""
    respx.get(f"{BASE_URL}/v1/clinic-info").mock(side_effect=httpx.ReadTimeout("timeout"))

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        read_max_retries=0,
    ) as client:
        with pytest.raises(SchedulingApiTimeoutError):
            await client.get_clinic_info()

    respx.get(f"{BASE_URL}/v1/appointment-types").mock(side_effect=httpx.ConnectError("refused"))
    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        read_max_retries=0,
    ) as client:
        with pytest.raises(SchedulingApiTransportError):
            await client.list_appointment_types()


@respx.mock
async def test_client_non_json_error_synthesizes_safe_problem() -> None:
    """Non-JSON proxy 502 HTML never leaks raw body text into SchedulingApiError."""
    respx.get(f"{BASE_URL}/v1/clinic-info").mock(
        return_value=httpx.Response(502, text="<html>secret internal proxy info</html>")
    )

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        read_max_retries=0,
    ) as client:
        with pytest.raises(SchedulingApiError) as exc_info:
            await client.get_clinic_info()

    assert exc_info.value.status_code == 502
    assert exc_info.value.code == ErrorCode.SERVICE_UNAVAILABLE
    assert "secret internal proxy" not in exc_info.value.detail


@respx.mock
async def test_client_availability_and_appointment_mutation_headers() -> None:
    """Verify query params, ETag If-Match quoting, and X-Appointment-Token headers."""
    avail_route = respx.get(f"{BASE_URL}/v1/availability").mock(
        return_value=httpx.Response(
            200,
            json={
                "type_id": "follow-up",
                "time_zone": "America/Denver",
                "days": [],
                "slots": [make_slot_payload()],
                "next_cursor": None,
            },
        )
    )
    reschedule_route = respx.patch(f"{BASE_URL}/v1/appointments/{APPT_ID_1}").mock(
        return_value=httpx.Response(200, json={"appointment": make_appointment_payload(version=2)})
    )
    confirm_route = respx.post(f"{BASE_URL}/v1/appointments/{APPT_ID_1}:confirm").mock(
        return_value=httpx.Response(
            200, json={"appointment": make_appointment_payload(status="confirmed", version=2)}
        )
    )
    replace_route = respx.post(f"{BASE_URL}/v1/appointments/{APPT_ID_1}:replace").mock(
        return_value=httpx.Response(
            200,
            json={
                "cancelled_appointment": make_appointment_payload(status="cancelled", version=2),
                "new_appointment": make_appointment_payload(
                    appointment_id=APPT_ID_2, type_id="annual-physical", type_name="Annual Physical"
                ),
                "verification_token": "tok-new",
                "verification_token_expires_at": make_token_expiry(),
            },
        )
    )

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
    ) as client:
        avail = await client.find_availability(
            type_id=AppointmentTypeId.FOLLOW_UP,
            date_from=date(2026, 12, 3),
            date_to=date(2026, 12, 5),
            time_from=time(9, 0),
            time_to=time(12, 0),
            preferred_time=time(10, 0),
            limit=6,
            for_appointment_id=APPT_ID_1,
            verification_token="tok-avail",
        )
        assert len(avail.slots) == 1
        assert avail_route.calls[0].request.headers["x-appointment-token"] == "tok-avail"
        assert avail_route.calls[0].request.url.params["for_appointment_id"] == str(APPT_ID_1)

        rescheduled = await client.reschedule_appointment(
            APPT_ID_1,
            RescheduleAppointmentRequest(slot_id="slot-2"),
            verification_token="tok-1",
            expected_version=1,
            idempotency_key="idem-resched",
        )
        assert rescheduled.appointment.version == 2
        assert reschedule_route.calls[0].request.headers["if-match"] == '"1"'
        assert reschedule_route.calls[0].request.headers["x-appointment-token"] == "tok-1"

        confirmed = await client.confirm_appointment(
            APPT_ID_1,
            verification_token="tok-1",
            expected_version=2,
            idempotency_key="idem-confirm",
        )
        assert confirmed.appointment.status.value == "confirmed"
        assert confirm_route.calls[0].request.headers["if-match"] == '"2"'

        replaced = await client.replace_appointment(
            APPT_ID_1,
            ReplaceAppointmentRequest(slot_id="slot-phys"),
            verification_token="tok-1",
            expected_version=2,
            idempotency_key="idem-replace",
        )
        assert replaced.new_appointment.id == APPT_ID_2
        assert replace_route.calls[0].request.headers["if-match"] == '"2"'


async def test_google_id_token_provider_caches_jwt_until_near_expiry() -> None:
    """GoogleIdTokenProvider caches tokens by JWT exp claim and refreshes before expiry."""
    now_epoch = [1_800_000_000.0]
    calls = 0

    def _make_jwt(exp: int) -> str:
        header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
        payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).rstrip(b"=").decode()
        return f"{header}.{payload}.sig"

    def _fake_fetch(_request: object, audience: str) -> str:
        nonlocal calls
        calls += 1
        assert audience == BASE_URL
        return _make_jwt(int(now_epoch[0]) + 3600)

    provider = GoogleIdTokenProvider(
        fetcher=_fake_fetch,
        time_fn=lambda: now_epoch[0],
    )
    t1 = await provider.get_token(BASE_URL)
    t2 = await provider.get_token(BASE_URL)
    assert t1 == t2
    assert calls == 1

    # Advance within 60s refresh window -> refreshes
    now_epoch[0] += 3550
    t3 = await provider.get_token(BASE_URL)
    assert t3 != t1
    assert calls == 2

    # Non-JWT opaque token falls back to default TTL
    opaque_provider = GoogleIdTokenProvider(
        fetcher=lambda _req, _aud: "opaque-token-no-dots",
        time_fn=lambda: now_epoch[0],
    )
    assert await opaque_provider.get_token(BASE_URL) == "opaque-token-no-dots"


@respx.mock
async def test_client_non_json_error_variants_and_deadline_expiry() -> None:
    """Covers non-JSON 500/401/429/400 fallbacks, from_settings, and total deadline timeout."""
    for status, expected_code in [
        (500, ErrorCode.INTERNAL_ERROR),
        (401, ErrorCode.UNAUTHENTICATED),
        (429, ErrorCode.RATE_LIMITED),
        (400, ErrorCode.VALIDATION_ERROR),
    ]:
        respx.get(f"{BASE_URL}/v1/clinic-info").mock(
            return_value=httpx.Response(status, text="plain error body")
        )
        async with SchedulingApiClient(
            base_url=BASE_URL,
            id_token_provider=NoopIdTokenProvider(),
            read_max_retries=0,
        ) as client:
            with pytest.raises(SchedulingApiError) as exc_info:
                await client.get_clinic_info()
            assert exc_info.value.code == expected_code

    # Exhausted deadline before retry raises SchedulingApiTimeoutError
    clock_ticks = iter([0.0, 0.5, 4.0])
    respx.get(f"{BASE_URL}/v1/clinic-info").mock(
        return_value=httpx.Response(503, text="unavailable")
    )
    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        timeout_seconds=3.0,
        read_max_retries=2,
        monotonic_fn=lambda: next(clock_ticks, 10.0),
        sleep_fn=_instant_sleep,
    ) as client:
        with pytest.raises(SchedulingApiTimeoutError):
            await client.get_clinic_info()

    # from_settings with external http_client does not close caller's client
    from pydantic import SecretStr

    from riverbend_agent.config import AgentSettings

    ext_client = httpx.AsyncClient(base_url=BASE_URL)
    local_cfg = AgentSettings(
        _env_file=None,
        app_env="local",
        scheduling_api_url=BASE_URL,
        hash_hmac_key=SecretStr("local-key-for-from-settings-test"),
    )
    async with SchedulingApiClient.from_settings(local_cfg, http_client=ext_client):
        pass
    assert not ext_client.is_closed
    await ext_client.aclose()


async def test_client_id_token_acquisition_failure_maps_to_unauthenticated() -> None:
    """Failed GCP ID-token fetch raises 401 unauthenticated without leaking credential text."""

    class FailingTokenProvider:
        async def get_token(self, audience: str) -> str | None:
            _ = audience
            msg = "secret metadata server detail"
            raise RuntimeError(msg)

    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=FailingTokenProvider(),
    ) as client:
        with pytest.raises(SchedulingApiError) as exc_info:
            await client.list_appointment_types()

    assert exc_info.value.status_code == 401
    assert exc_info.value.code == ErrorCode.UNAUTHENTICATED
    assert "secret metadata" not in exc_info.value.detail


async def test_client_hard_timeout_on_slow_drip_server() -> None:
    """Overall asyncio.timeout cancels a slow-drip server within budget + tolerance."""
    import asyncio
    import time as time_mod

    async def _slow_drip(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.read(4096)
            body = b'[{"id":"lab-work","name":"Lab Work","duration_minutes":15}]'
            headers = (
                f"HTTP/1.1 200 OK\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            writer.write(headers)
            await writer.drain()
            for idx in range(len(body)):
                writer.write(body[idx : idx + 1])
                await writer.drain()
                await asyncio.sleep(0.15)
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(_slow_drip, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    try:
        start = time_mod.monotonic()
        async with (
            httpx.AsyncClient(base_url=base_url, trust_env=False) as raw_http,
            SchedulingApiClient(
                base_url=base_url,
                id_token_provider=NoopIdTokenProvider(),
                timeout_seconds=0.35,
                read_max_retries=0,
                http_client=raw_http,
            ) as client,
        ):
            with pytest.raises(SchedulingApiTimeoutError):
                await client.list_appointment_types()
        elapsed = time_mod.monotonic() - start
        assert elapsed < 0.85
    finally:
        server.close()
        await server.wait_closed()


async def test_client_hard_timeout_when_id_token_provider_hangs() -> None:
    """Hanging IdTokenProvider is cancelled by the same overall timeout budget."""
    import asyncio
    import time as time_mod

    class HangingTokenProvider:
        async def get_token(self, audience: str) -> str | None:
            _ = audience
            await asyncio.sleep(10.0)
            return "never"

    start = time_mod.monotonic()
    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=HangingTokenProvider(),
        timeout_seconds=0.2,
        read_max_retries=0,
    ) as client:
        with pytest.raises(SchedulingApiTimeoutError):
            await client.list_appointment_types()
    assert (time_mod.monotonic() - start) < 0.6


@respx.mock
async def test_client_non_json_403_and_404_error_codes() -> None:
    """Non-JSON 403 maps to UNAUTHENTICATED and non-JSON 404 maps to NOT_FOUND."""
    respx.get(f"{BASE_URL}/v1/clinic-info").mock(
        side_effect=[
            httpx.Response(403, text="<html>Cloud Run IAM Forbidden</html>"),
            httpx.Response(404, text="<html>Not Found</html>"),
        ]
    )
    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        read_max_retries=0,
    ) as client:
        with pytest.raises(SchedulingApiError) as exc_403:
            await client.get_clinic_info()
        assert exc_403.value.code == ErrorCode.UNAUTHENTICATED

        with pytest.raises(SchedulingApiError) as exc_404:
            await client.get_clinic_info()
        assert exc_404.value.code == ErrorCode.NOT_FOUND


@respx.mock
async def test_client_backoff_honors_retry_after_and_fails_fast_if_exceeds_deadline() -> None:
    """Retry-After drives backoff sleep when within deadline and fails fast when too long."""
    sleeps: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    respx.get(f"{BASE_URL}/v1/appointment-types").mock(
        side_effect=[
            httpx.Response(503, headers={"Retry-After": "1"}, text="busy"),
            httpx.Response(
                200,
                json=[{"id": "lab-work", "name": "Lab Work", "duration_minutes": 15}],
            ),
        ]
    )
    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        timeout_seconds=3.0,
        read_max_retries=1,
        sleep_fn=_record_sleep,
    ) as client:
        types = await client.list_appointment_types()
    assert len(types) == 1
    assert sleeps == [1.0]

    # Retry-After > remaining deadline re-raises SchedulingApiError with retry_after_seconds
    sleeps.clear()
    respx.get(f"{BASE_URL}/v1/appointment-types").mock(
        return_value=httpx.Response(503, headers={"Retry-After": "10"}, text="overloaded")
    )
    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        timeout_seconds=3.0,
        read_max_retries=1,
        sleep_fn=_record_sleep,
    ) as client:
        with pytest.raises(SchedulingApiError) as exc_retry_after:
            await client.list_appointment_types()
    assert exc_retry_after.value.status_code == 503
    assert exc_retry_after.value.retry_after_seconds == 10
    assert sleeps == []


@respx.mock
async def test_client_malformed_2xx_response_raises_scheduling_api_response_error() -> None:
    """Invalid JSON or schema mismatch on a 2xx response raises SchedulingApiResponseError."""
    from riverbend_agent.client import SchedulingApiResponseError

    respx.get(f"{BASE_URL}/v1/appointment-types").mock(
        side_effect=[
            httpx.Response(200, text="not-json"),
            httpx.Response(
                200,
                json=[
                    {
                        "id": "lab-work",
                        "name": "Lab Work",
                        "duration_minutes": 15,
                        "unexpected_extra": True,
                    }
                ],
            ),
        ]
    )
    async with SchedulingApiClient(
        base_url=BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        read_max_retries=0,
    ) as client:
        with pytest.raises(SchedulingApiResponseError):
            await client.list_appointment_types()
        with pytest.raises(SchedulingApiResponseError):
            await client.list_appointment_types()
