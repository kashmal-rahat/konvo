"""Layer 2 tests for gateway auth, lockout headers, settings fail-safes, PII scrubbing, and OTel."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, TypeVar
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
import structlog
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr, ValidationError

from riverbend_contracts import DEFAULT_BOOKING_HORIZON_DAYS, ErrorCode
from scheduling_api.adapters.clock import FixedClock
from scheduling_api.adapters.http.app import create_app
from scheduling_api.adapters.http.auth import truncate_ip_prefix
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.adapters.http.logging import scrub_pii_processor
from scheduling_api.adapters.http.telemetry import AllowListSpanExporter
from scheduling_api.adapters.persistence.in_memory import InMemoryVerificationLockoutStore
from scheduling_api.config import SchedulingApiSettings
from scheduling_api.domain import MAX_BOOKING_HORIZON_DAYS
from scheduling_api.domain.errors import VerificationBusyError
from scheduling_api.domain.hashing import DomainSeparatedHasher
from scheduling_api.domain.tokens import AppointmentTokenSigner

_T = TypeVar("_T")

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")

TEST_SLOT_KEY = "component-test-slot-hmac-key-32bytes!!"
TEST_APPT_KEY = "component-test-appt-hmac-key-32bytes!!"
TEST_HASH_KEY = "component-test-hash-hmac-key-32bytes!!"


class HarnessProtocol(Protocol):
    """Typed protocol matching conftest.ComponentHarness without cross-importing conftest."""

    clock: FixedClock
    lockout_store: InMemoryVerificationLockoutStore
    hasher: DomainSeparatedHasher
    appointment_signer: AppointmentTokenSigner
    client: httpx.AsyncClient


class FakeIdTokenVerifier:
    """Deterministic IdTokenVerifier for testing trusted gateway SA OIDC authentication."""

    def __init__(self, claims_by_token: dict[str, dict[str, Any]]) -> None:
        self._claims = dict(claims_by_token)

    async def verify(self, token: str) -> dict[str, Any]:
        if token not in self._claims:
            raise ValueError("Invalid OIDC ID token.")
        return self._claims[token]


def make_local_settings(
    *,
    trust_local_gateway_headers: bool = True,
    clinic_clock_override: str | None = None,
) -> SchedulingApiSettings:
    """Build deterministic local SchedulingApiSettings for tests (no real secrets)."""
    return SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
        appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        trust_local_gateway_headers=trust_local_gateway_headers,
        clinic_clock_override=clinic_clock_override,
        otel_exporter="none",
    )


@pytest.mark.unit
def test_settings_fail_safe_defaults_and_cloud_run_guards() -> None:
    """APP_ENV defaults to production; production/K_SERVICE forbids clock override & local trust."""
    # Default APP_ENV is production and requires trusted gateway SA + audience
    with pytest.raises(ValidationError):
        SchedulingApiSettings(
            seed_data_path=SEED_PATH,
            slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
            appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
            hash_hmac_key=SecretStr(TEST_HASH_KEY),
        )

    # Valid production settings
    prod = SchedulingApiSettings(
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
        appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        trusted_gateway_sa_email="gateway@example-project.iam.gserviceaccount.com",
        id_token_audience="https://scheduling-api.example.run.app",
    )
    assert prod.app_env == "production"
    assert prod.is_local is False
    # Booking window defaults to the shared contracts value (60 days)
    assert prod.max_booking_horizon_days == DEFAULT_BOOKING_HORIZON_DAYS == 60
    assert MAX_BOOKING_HORIZON_DAYS == DEFAULT_BOOKING_HORIZON_DAYS

    # Production refuses CLINIC_CLOCK_OVERRIDE
    with pytest.raises(ValidationError):
        SchedulingApiSettings(
            seed_data_path=SEED_PATH,
            slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
            appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
            hash_hmac_key=SecretStr(TEST_HASH_KEY),
            trusted_gateway_sa_email="gateway@example-project.iam.gserviceaccount.com",
            id_token_audience="https://scheduling-api.example.run.app",
            clinic_clock_override="2026-12-01T09:00:00-07:00",
        )

    # K_SERVICE set refuses local overrides even with APP_ENV=local
    with pytest.raises(ValidationError):
        SchedulingApiSettings(
            app_env="local",
            k_service="scheduling-api",
            seed_data_path=SEED_PATH,
            slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
            appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
            hash_hmac_key=SecretStr(TEST_HASH_KEY),
            trust_local_gateway_headers=True,
        )

    # IP prefix truncation covers IPv4 /24, IPv6 /64, IPv4-mapped IPv6, and fallback
    assert truncate_ip_prefix("203.0.113.42") == "203.0.113.0/24"
    assert truncate_ip_prefix("2001:db8:85a3::8a2e:370:7334") == "2001:db8:85a3::/64"
    assert truncate_ip_prefix("::ffff:198.51.100.77") == "198.51.100.0/24"
    assert truncate_ip_prefix(None) == "peer:unknown"
    assert truncate_ip_prefix("testclient") == "peer:testclient"

    # Local accepts aware ISO-8601 CLINIC_CLOCK_OVERRIDE and rejects naive timestamps
    local_ok = make_local_settings(clinic_clock_override="2026-12-01T09:00:00-07:00")
    assert local_ok.parsed_clock_override() == datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)

    with pytest.raises(ValidationError):
        make_local_settings(clinic_clock_override="2026-12-01T09:00:00")

    # Invalid OTEL_EXPORTER values are rejected while "otlp" is accepted
    with pytest.raises(ValidationError):
        SchedulingApiSettings(
            app_env="local",
            seed_data_path=SEED_PATH,
            slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
            appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
            hash_hmac_key=SecretStr(TEST_HASH_KEY),
            otel_exporter="invalid-exporter",  # type: ignore[arg-type]
        )
    otlp_ok = SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
        appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        otel_exporter="otlp",
    )
    assert otlp_ok.otel_exporter == "otlp"


@pytest.mark.unit
async def test_gateway_oidc_auth_and_trusted_header_isolation() -> None:
    """Trusted X-Client-Ip-Hash / X-Session-Ref-Hash are accepted only from verified gateway SA."""
    trusted_sa = "gateway-sa@example-project.iam.gserviceaccount.com"
    settings = SchedulingApiSettings(
        app_env="production",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
        appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        trusted_gateway_sa_email=trusted_sa,
        id_token_audience="https://scheduling-api.example.run.app",
        otel_exporter="none",
    )
    verifier = FakeIdTokenVerifier(
        {
            "valid-gw-token": {
                "iss": "https://accounts.google.com",
                "email": trusted_sa,
                "email_verified": True,
                "aud": "https://scheduling-api.example.run.app",
            },
            "wrong-sa-token": {
                "iss": "https://accounts.google.com",
                "email": "attacker@example-project.iam.gserviceaccount.com",
                "email_verified": True,
            },
            "unverified-email-token": {
                "iss": "https://accounts.google.com",
                "email": trusted_sa,
                "email_verified": False,
            },
            "bad-iss-token": {
                "iss": "https://evil.example.com",
                "email": trusted_sa,
                "email_verified": True,
            },
        }
    )
    clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        id_token_verifier=verifier,
    )
    app = create_app(settings=settings, container=container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Probes remain open without Authorization
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 200

        # Missing or invalid ID tokens -> 401 unauthenticated (never patient verification_failed)
        for auth_header in (
            None,
            "Basic abc",
            "Bearer unknown",
            "Bearer wrong-sa-token",
            "Bearer unverified-email-token",
            "Bearer bad-iss-token",
        ):
            headers = {"Authorization": auth_header} if auth_header else {}
            resp = await client.get("/v1/appointment-types", headers=headers)
            assert resp.status_code == 401
            assert resp.json()["code"] == ErrorCode.UNAUTHENTICATED.value
            assert resp.headers.get("www-authenticate") == "Bearer"

        # Valid gateway SA token succeeds
        ok = await client.get(
            "/v1/appointment-types",
            headers={"Authorization": "Bearer valid-gw-token"},
        )
        assert ok.status_code == 200

        # Malformed X-Client-Ip-Hash from trusted gateway -> 422 validation_error
        bad_hash = await client.post(
            "/v1/appointments:search",
            headers={
                "Authorization": "Bearer valid-gw-token",
                "X-Client-Ip-Hash": "not-a-64-char-hex-hash",
            },
            json={"code": "7KQ4M2XD"},
        )
        assert bad_hash.status_code == 422
        assert bad_hash.json()["code"] == ErrorCode.VALIDATION_ERROR.value


@pytest.mark.unit
async def test_untrusted_local_caller_cannot_spoof_client_ip_hash_to_bypass_lockout() -> None:
    """When trust_local_gateway_headers=False, spoofed X-Client-Ip-Hash is ignored."""
    settings = make_local_settings(trust_local_gateway_headers=False)
    clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))
    container = build_in_memory_container(settings=settings, clock=clock)
    app = create_app(settings=settings, container=container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 20 failed code lookups rotating spoofed X-Client-Ip-Hash must still lock out peer IP!
        for i in range(20):
            fake_ip_hash = container.hasher.hash_client_ip_prefix(f"198.51.{i}.0/24")
            resp = await client.post(
                "/v1/appointments:search",
                headers={"X-Client-Ip-Hash": fake_ip_hash},
                json={"code": f"7KQ4M2{i % 10}D"},
            )
            assert resp.status_code == 200
            assert resp.json()["results"] == []

        locked = await client.post(
            "/v1/appointments:search",
            headers={"X-Client-Ip-Hash": container.hasher.hash_client_ip_prefix("203.0.113.0/24")},
            json={"code": "7KQ4M2XD"},
        )
        assert locked.status_code == 429
        assert locked.json()["code"] == ErrorCode.VERIFICATION_LOCKED.value
        assert int(locked.headers["retry-after"]) >= 1


@pytest.mark.unit
async def test_lockout_on_name_dob_and_expired_token_does_not_increment_lockout(
    harness: HarnessProtocol,
) -> None:
    """5 wrong DOBs for one normalized name lock out (429 + Retry-After); expired token never."""
    client_hash = harness.hasher.hash_client_ip_prefix("198.51.100.0/24")

    # 5 failed attempts with different DOBs for "Alice Smith"
    for day in range(1, 6):
        resp = await harness.client.post(
            "/v1/appointments:search",
            headers={"X-Client-Ip-Hash": client_hash},
            json={"name": "  Alíce   Smith ", "dob": f"1990-05-0{day}"},
        )
        assert resp.status_code == 200
        assert resp.json()["results"] == []

    # 6th attempt -> 429 verification_locked + Retry-After
    locked = await harness.client.post(
        "/v1/appointments:search",
        headers={"X-Client-Ip-Hash": client_hash},
        json={"name": "alice smith", "dob": "1990-05-14"},
    )
    assert locked.status_code == 429
    assert locked.json()["code"] == ErrorCode.VERIFICATION_LOCKED.value
    assert int(locked.headers["retry-after"]) > 0

    # Expired X-Appointment-Token returns 403 verification_expired and adds 0 lockout rows
    attempts_before = harness.lockout_store.attempt_count()
    some_id = UUID("01930000-0000-7000-8000-000000000777")
    old_token, _ = harness.appointment_signer.sign(
        appointment_id=some_id,
        now=harness.clock.now() - timedelta(minutes=20),
    )
    exp_resp = await harness.client.get(
        f"/v1/appointments/{some_id}",
        headers={"X-Appointment-Token": old_token},
    )
    assert exp_resp.status_code == 403
    assert exp_resp.json()["code"] == ErrorCode.VERIFICATION_EXPIRED.value
    assert harness.lockout_store.attempt_count() == attempts_before

    # VerificationBusyError maps to 503 service_unavailable with Retry-After
    original_run = harness.lockout_store.run_with_lockout

    async def _busy(
        *,
        target_key_hash: str,
        client_key_hash: str,
        now: datetime,
        lookup: Callable[[], Awaitable[tuple[bool, _T]]],
    ) -> _T:
        _ = (target_key_hash, client_key_hash, now, lookup)
        raise VerificationBusyError("Verification temporarily busy.", retry_after_seconds=2)

    harness.lockout_store.run_with_lockout = _busy  # type: ignore[method-assign]
    try:
        busy_resp = await harness.client.post(
            "/v1/appointments:search",
            json={"code": "7KQ4M2XD"},
        )
        assert busy_resp.status_code == 503
        assert busy_resp.json()["code"] == ErrorCode.SERVICE_UNAVAILABLE.value
        assert busy_resp.headers["retry-after"] == "2"
    finally:
        harness.lockout_store.run_with_lockout = original_run  # type: ignore[method-assign]


@pytest.mark.unit
async def test_pii_scrubbing_in_logs_and_otel_traceparent_allowlist() -> None:
    """W3C traceparent propagates to ProblemDetail/spans; logs and spans contain zero PII."""
    # 1. Direct unit verification of scrub_pii_processor
    scrubbed = scrub_pii_processor(
        None,
        "info",
        {
            "event": "test_event",
            "patient_name": "Jane Secret",
            "dob": "1990-05-14",
            "confirmation_code": "7KQ4M2XD",
            "verification_token": "tok.sig",
            "nested": {"patient": {"name": "Hidden"}, "note": "DOB 1990-05-14 code 7KQ4-M2XD"},
            "http_route": "/v1/appointments",
            "status_code": 201,
        },
    )
    serialized = str(scrubbed)
    assert "Jane Secret" not in serialized
    assert "1990-05-14" not in serialized
    assert "7KQ4M2XD" not in serialized
    assert "7KQ4-M2XD" not in serialized
    assert "tok.sig" not in serialized
    assert "Hidden" not in serialized
    assert scrubbed["http_route"] == "/v1/appointments"

    # 2. End-to-end OTel span allow-list + W3C traceparent + structlog capture
    raw_exporter = InMemorySpanExporter()
    filtered_exporter = AllowListSpanExporter(raw_exporter)
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(filtered_exporter))

    settings = make_local_settings()
    clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))
    container = build_in_memory_container(settings=settings, clock=clock)
    app = create_app(settings=settings, container=container, tracer_provider=provider)

    trace_id_hex = "4bf92f3577b34da6a3ce929d0e0e4736"
    traceparent = f"00-{trace_id_hex}-00f067aa0ba902b7-01"

    with structlog.testing.capture_logs() as captured_logs:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            avail = await client.get(
                "/v1/availability",
                params={"type": "follow-up", "from": "2026-12-02", "to": "2026-12-02"},
                headers={"traceparent": traceparent},
            )
            assert avail.status_code == 200
            slot_id = avail.json()["slots"][0]["slot_id"]

            booked = await client.post(
                "/v1/appointments",
                headers={
                    "Idempotency-Key": "otel-book-1",
                    "X-Session-Ref-Hash": container.hasher.hash_session_ref("otel-sess-1"),
                    "traceparent": traceparent,
                },
                json={
                    "slot_id": slot_id,
                    "patient": {"name": "Maria Confidential", "dob": "1987-11-23"},
                },
            )
            assert booked.status_code == 201
            conf_code = booked.json()["appointment"]["confirmation_code"]
            token = booked.json()["verification_token"]

            # Trigger validation error with patient PII and check ProblemDetail.trace_id
            bad = await client.post(
                "/v1/appointments:search",
                headers={"traceparent": traceparent},
                json={"name": "Maria Confidential", "dob": "not-a-date", "code": conf_code},
            )
            assert bad.status_code == 422
            bad_body = bad.json()
            assert bad_body["trace_id"] == trace_id_hex
            assert "Maria Confidential" not in bad.text
            assert "1987-11-23" not in bad.text
            assert conf_code not in bad.text

    # Inspect exported OTel spans: propagated trace_id, allow-listed attrs only, zero PII/query
    spans = raw_exporter.get_finished_spans()
    assert len(spans) >= 3
    for span in spans:
        assert f"{span.context.trace_id:032x}" == trace_id_hex
        attrs = dict(span.attributes or {})
        assert "url.query" not in attrs
        assert "http.target" not in attrs
        span_text = str(attrs)
        assert "Maria Confidential" not in span_text
        assert "1987-11-23" not in span_text
        assert conf_code not in span_text
        assert token not in span_text

    # Inspect captured logs: zero PII
    log_text = str(captured_logs)
    assert "Maria Confidential" not in log_text
    assert "1987-11-23" not in log_text
    assert conf_code not in log_text
    assert token not in log_text


@pytest.mark.unit
async def test_trusted_gateway_mutating_routes_require_session_ref_hash() -> None:
    """Trusted gateway must send valid X-Session-Ref-Hash on all 5 mutating routes (400)."""
    settings = make_local_settings(trust_local_gateway_headers=True)
    clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))
    container = build_in_memory_container(settings=settings, clock=clock)
    app = create_app(settings=settings, container=container)
    valid_sess = container.hasher.hash_session_ref("valid-gw-sess")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        avail = await client.get(
            "/v1/availability",
            params={"type": "follow-up", "from": "2026-12-02", "to": "2026-12-02", "limit": "5"},
        )
        slot_id = avail.json()["slots"][0]["slot_id"]
        slot_id_2 = avail.json()["slots"][1]["slot_id"]

        # 1. POST /v1/appointments without X-Session-Ref-Hash -> 400 validation_error
        no_sess_book = await client.post(
            "/v1/appointments",
            headers={"Idempotency-Key": "no-sess-1"},
            json={"slot_id": slot_id, "patient": {"name": "Alice", "dob": "1990-01-01"}},
        )
        assert no_sess_book.status_code == 400
        assert no_sess_book.json()["code"] == ErrorCode.VALIDATION_ERROR.value

        # Book validly WITH X-Session-Ref-Hash to test remaining 4 mutating routes
        booked = await client.post(
            "/v1/appointments",
            headers={"Idempotency-Key": "with-sess-1", "X-Session-Ref-Hash": valid_sess},
            json={"slot_id": slot_id, "patient": {"name": "Alice", "dob": "1990-01-01"}},
        )
        assert booked.status_code == 201
        appt_id = booked.json()["appointment"]["id"]
        tok = booked.json()["verification_token"]

        common_headers = {
            "X-Appointment-Token": tok,
            "If-Match": '"1"',
            "Idempotency-Key": "no-sess-mut",
        }
        # 2. PATCH, 3. :confirm, 4. :cancel, 5. :replace without X-Session-Ref-Hash -> 400
        for method, url, json_body in (
            ("PATCH", f"/v1/appointments/{appt_id}", {"slot_id": slot_id_2}),
            ("POST", f"/v1/appointments/{appt_id}:confirm", None),
            ("POST", f"/v1/appointments/{appt_id}:cancel", None),
            ("POST", f"/v1/appointments/{appt_id}:replace", {"slot_id": slot_id_2}),
        ):
            resp = await client.request(method, url, headers=common_headers, json=json_body)
            assert resp.status_code == 400, f"{method} {url} returned {resp.status_code}"
            assert resp.json()["code"] == ErrorCode.VALIDATION_ERROR.value


@pytest.mark.unit
async def test_unhandled_exception_pii_scrubbed_in_uvicorn_and_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unhandled exceptions with PII never leak DOB, confirmation code, or traceback to logs."""
    import logging
    import logging.config

    from scheduling_api.adapters.http.logging import build_uvicorn_log_config

    log_cfg = build_uvicorn_log_config(
        log_level="INFO", service_name="scheduling-api", release="test"
    )
    logging.config.dictConfig(log_cfg)

    secret_dob = "1980-01-01"
    secret_code = "7KQ4M2XD"
    secret_name = "John SecretName"

    # Simulate uvicorn.error logging an unhandled ASGI exception with PII in message & traceback
    uvicorn_err = logging.getLogger("uvicorn.error")
    try:
        raise RuntimeError(f"DB boom for {secret_name} dob={secret_dob} confirmation={secret_code}")
    except RuntimeError:
        uvicorn_err.exception("Exception in ASGI application")

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "RuntimeError" in combined
    assert secret_dob not in combined
    assert secret_code not in combined
    assert secret_name not in combined
    assert "DB boom" not in combined
    assert "Traceback" not in combined


@pytest.mark.unit
def test_google_certs_transport_caches_by_cache_control_max_age() -> None:
    """GoogleOidcIdTokenVerifier transport caches GET 200 cert responses per Cache-Control."""
    from google.auth import transport as google_transport

    from scheduling_api.adapters.http.auth import CachingTransportRequest

    class _FakeResponse(google_transport.Response):
        def __init__(self, *, status: int, headers: dict[str, str], data: bytes) -> None:
            self._status = status
            self._headers = headers
            self._data = data

        @property
        def status(self) -> int:
            return self._status

        @property
        def headers(self) -> dict[str, str]:
            return self._headers

        @property
        def data(self) -> bytes:
            return self._data

    calls: list[str] = []
    now_monotonic = [1000.0]

    def _fake_inner(
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        **kwargs: object,
    ) -> _FakeResponse:
        _ = (method, body, headers, timeout, kwargs)
        calls.append(url)
        return _FakeResponse(
            status=200,
            headers={"Cache-Control": "public, max-age=300, must-revalidate"},
            data=b'{"kid1": "cert-pem"}',
        )

    transport = CachingTransportRequest(
        inner=_fake_inner,
        monotonic_clock=lambda: now_monotonic[0],
    )
    certs_url = "https://www.googleapis.com/oauth2/v1/certs"

    # First call hits upstream; second call within max-age serves from cache
    r1 = transport(certs_url, method="GET")
    r2 = transport(certs_url, method="GET")
    assert r1.data == b'{"kid1": "cert-pem"}'
    assert r2.data == r1.data
    assert len(calls) == 1

    # Advance past max-age=300 -> refreshes from upstream
    now_monotonic[0] += 301.0
    r3 = transport(certs_url, method="GET")
    assert r3.data == b'{"kid1": "cert-pem"}'
    assert len(calls) == 2


@pytest.mark.unit
def test_otlp_exporter_wraps_allow_list_in_batch_processor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OTEL_EXPORTER=otlp builds BatchSpanProcessor(AllowListSpanExporter(OTLPSpanExporter))."""
    from fastapi import FastAPI
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    from scheduling_api.adapters.http import telemetry as sched_telemetry

    fake_creds = object()
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.setattr(
        "scheduling_api.adapters.http.telemetry.google.auth.default",
        lambda scopes=None: (fake_creds, "detected-proj"),
    )
    settings = SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
        appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        otel_exporter="otlp",
        google_cloud_project="explicit-proj",
    )
    app = FastAPI()
    provider = sched_telemetry.configure_telemetry(app, settings)
    try:
        assert provider.resource.attributes["gcp.project_id"] == "explicit-proj"
        processors = provider._active_span_processor._span_processors
        assert len(processors) == 1
        assert isinstance(processors[0], BatchSpanProcessor)
        assert isinstance(processors[0].span_exporter, sched_telemetry.AllowListSpanExporter)
        assert isinstance(processors[0].span_exporter._inner, OTLPSpanExporter)
    finally:
        provider.shutdown()

    # ADC detected project fallback when google_cloud_project is omitted
    adc_settings = SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
        appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        otel_exporter="otlp",
    )
    provider_adc = sched_telemetry.configure_telemetry(FastAPI(), adc_settings)
    try:
        assert provider_adc.resource.attributes["gcp.project_id"] == "detected-proj"
    finally:
        provider_adc.shutdown()

    # Non-OTLP exporter with explicit google_cloud_project tags resource attribute
    none_with_proj = SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
        appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        otel_exporter="console",
        google_cloud_project="proj-console",
    )
    provider_console = sched_telemetry.configure_telemetry(FastAPI(), none_with_proj)
    try:
        assert provider_console.resource.attributes["gcp.project_id"] == "proj-console"
        assert provider_console.force_flush() is True
        console_processors = provider_console._active_span_processor._span_processors
        assert isinstance(console_processors[0], SimpleSpanProcessor)
        assert console_processors[0].span_exporter.force_flush() is True
    finally:
        provider_console.shutdown()

    # Custom non-Google endpoint and plaintext http://*.googleapis.com skip google.auth.default()
    non_google_settings = SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
        appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        otel_exporter="otlp",
        otel_otlp_traces_endpoint="http://127.0.0.1:4318/v1/traces",
    )
    app2 = FastAPI()
    provider2 = sched_telemetry.configure_telemetry(app2, non_google_settings)
    try:
        assert "gcp.project_id" not in provider2.resource.attributes
    finally:
        provider2.shutdown()

    assert not sched_telemetry._is_google_telemetry_endpoint(
        "http://telemetry.googleapis.com/v1/traces"
    )
    assert sched_telemetry._is_google_telemetry_endpoint(
        "https://telemetry.googleapis.com/v1/traces"
    )
    with pytest.raises(ValidationError, match="OTEL_OTLP_TRACES_ENDPOINT must use https://"):
        SchedulingApiSettings(
            app_env="production",
            seed_data_path=SEED_PATH,
            slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
            appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
            hash_hmac_key=SecretStr(TEST_HASH_KEY),
            trusted_gateway_sa_email="gateway@example-project.iam.gserviceaccount.com",
            id_token_audience="https://scheduling-api.example.run.app",
            otel_exporter="otlp",
            otel_otlp_traces_endpoint="http://telemetry.googleapis.com/v1/traces",
        )


@pytest.mark.unit
async def test_scheduling_api_lifespan_shuts_down_tracer_provider() -> None:
    """M6: FastAPI lifespan shutdown calls tracer_provider.shutdown() to flush spans."""
    shutdown_called = {"flag": False}

    class _SpyTracerProvider(TracerProvider):
        def shutdown(self) -> None:
            shutdown_called["flag"] = True
            super().shutdown()

    settings = make_local_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)),
    )
    provider = _SpyTracerProvider()
    app = create_app(settings=settings, container=container, tracer_provider=provider)
    async with app.router.lifespan_context(app):
        assert shutdown_called["flag"] is False
    assert shutdown_called["flag"] is True
