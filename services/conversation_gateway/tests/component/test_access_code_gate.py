"""Component tests for M8.5 shared chat access code gate on POST /v1/chat/sessions."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from conversation_gateway.observability.telemetry import AllowListSpanExporter
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_contracts import ErrorCode
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.config import SchedulingApiSettings

FROZEN_NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
ORIGIN = "https://chat.riverbend.example"
HASH_KEY = "test-shared-hmac-key"
COOKIE_KEY = "test-session-cookie-key"
TEST_ACCESS_CODE = "AAAA-BBBB-1010-0000"


def _make_scheduling_client(clock: FixedClock) -> SchedulingApiClient:
    api_settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("slot-secret"),
        appointment_token_hmac_key=SecretStr("appt-secret"),
        hash_hmac_key=SecretStr(HASH_KEY),
        trust_local_gateway_headers=True,
    )
    container = build_in_memory_container(settings=api_settings, clock=clock)
    scheduling_app = create_scheduling_app(api_settings, container=container)
    transport = httpx.ASGITransport(app=scheduling_app)
    http_client = httpx.AsyncClient(transport=transport, base_url="http://scheduling.local")
    return SchedulingApiClient(
        base_url="http://scheduling.local",
        http_client=http_client,
        id_token_provider=NoopIdTokenProvider(),
        timeout_seconds=3.0,
    )


def _gateway_settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, object] = {
        "app_env": "local",
        "llm_mode": "stub",
        "scheduling_api_url": "http://scheduling.local",
        "hash_hmac_key": HASH_KEY,
        "session_cookie_key": COOKIE_KEY,
        "client_ip_mode": "direct_cloud_run",
        "cors_allowed_origins": [ORIGIN],
        "chat_access_mode": "required",
        "chat_access_code": TEST_ACCESS_CODE,
    }
    defaults.update(overrides)
    return GatewaySettings(**defaults)  # type: ignore[arg-type]


def _counter_counts(reader: InMemoryMetricReader, metric_name: str) -> dict[str, int]:
    data = reader.get_metrics_data()
    counts: dict[str, int] = {}
    if data is None:
        return counts
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name != metric_name:
                    continue
                for point in metric.data.data_points:
                    assert isinstance(point, NumberDataPoint)
                    attrs = dict(point.attributes or {})
                    assert set(attrs.keys()) == {"result"}
                    counts[str(attrs["result"])] = int(point.value)
    return counts


@pytest.mark.unit
async def test_access_code_missing_wrong_normalised_and_crockford_forms() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    metric_reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metric_reader])

    app = create_app(
        _gateway_settings(),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        meter_provider=meter_provider,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        # Missing code (no body, empty object, whitespace) -> 403 access_code_required, NOT counted
        for _ in range(7):
            r_empty = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
            assert r_empty.status_code == 403
            assert r_empty.json()["code"] == ErrorCode.ACCESS_CODE_REQUIRED.value

        r_obj = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN}, json={})
        assert r_obj.status_code == 403
        assert r_obj.json()["code"] == ErrorCode.ACCESS_CODE_REQUIRED.value

        r_blank = await client.post(
            "/v1/chat/sessions", headers={"Origin": ORIGIN}, json={"access_code": "   "}
        )
        assert r_blank.status_code == 403
        assert r_blank.json()["code"] == ErrorCode.ACCESS_CODE_REQUIRED.value

        # Wrong code -> 403 access_code_invalid (never verification_*)
        r_wrong = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN},
            json={"access_code": "WRONG-CODE-9999"},
        )
        assert r_wrong.status_code == 403
        assert r_wrong.json()["code"] == ErrorCode.ACCESS_CODE_INVALID.value

        # Normalised lowercase + hyphens + spaces + Crockford I/L->1, O->0 -> 201
        r_norm = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN},
            json={"access_code": "  aaaa bbbb iOlO OOOO  "},
        )
        assert r_norm.status_code == 201
        assert r_norm.json()["session_active"] is True

        # Exact compact uppercase form -> 201
        r_exact = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN},
            json={"access_code": "AAAABBBB10100000"},
        )
        assert r_exact.status_code == 201

    counts = _counter_counts(metric_reader, "riverbend.access_code.attempts")
    assert counts["required"] == 9
    assert counts["invalid"] == 1
    assert counts["ok"] == 2


@pytest.mark.unit
async def test_access_code_lockout_refuses_right_code_and_csrf_runs_first() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    monotonic_now = 1000.0
    metric_reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metric_reader])

    app = create_app(
        _gateway_settings(),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
        access_code_monotonic_fn=lambda: monotonic_now,
        meter_provider=meter_provider,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        # 5 wrong codes trigger 15-minute lockout
        for i in range(5):
            monotonic_now = 1000.0 + i * 5.0
            resp = await client.post(
                "/v1/chat/sessions",
                headers={"Origin": ORIGIN, "X-Forwarded-For": "203.0.113.42"},
                json={"access_code": f"WRONG-GUESS-{i:04d}"},
            )
            assert resp.status_code == 403
            assert resp.json()["code"] == ErrorCode.ACCESS_CODE_INVALID.value

        # Bad CSRF Origin MUST still be rejected with 403 before lockout/rate-limit
        csrf_resp = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": "https://evil.example", "X-Forwarded-For": "203.0.113.42"},
            json={"access_code": TEST_ACCESS_CODE},
        )
        assert csrf_resp.status_code == 403
        assert csrf_resp.json()["code"] == ErrorCode.VALIDATION_ERROR.value

        # Even the RIGHT code is refused with 429 + Retry-After during lockout
        monotonic_now = 1030.0
        locked_resp = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN, "X-Forwarded-For": "203.0.113.42"},
            json={"access_code": TEST_ACCESS_CODE},
        )
        assert locked_resp.status_code == 429
        assert locked_resp.json()["code"] == ErrorCode.RATE_LIMITED.value
        assert int(locked_resp.headers["Retry-After"]) >= 880

        # Advance monotonic clock past 15-minute lockout (while FixedClock stays frozen!)
        monotonic_now = 1020.0 + 900.0
        unlocked = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN, "X-Forwarded-For": "203.0.113.42"},
            json={"access_code": TEST_ACCESS_CODE},
        )
        assert unlocked.status_code == 201

    counts = _counter_counts(metric_reader, "riverbend.access_code.attempts")
    assert counts["invalid"] == 5
    assert counts["locked"] == 1
    assert counts["ok"] == 1


@pytest.mark.unit
async def test_disabled_mode_ignores_body_and_invalid_oversized_code_never_echoed_in_422() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)

    disabled_app = create_app(
        _gateway_settings(chat_access_mode="disabled", chat_access_code=None),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=disabled_app),
        base_url=ORIGIN,
    ) as client:
        r_no_body = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert r_no_body.status_code == 201
        r_extra_body = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN},
            json={"ignored": "anything", "access_code": "x" * 100},
        )
        assert r_extra_body.status_code == 201

    required_app = create_app(
        _gateway_settings(),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )
    oversized_code = "SECRET-OVERSIZED-" + ("Z" * 60)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=required_app),
        base_url=ORIGIN,
    ) as client:
        r_422 = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN},
            json={"access_code": oversized_code},
        )
        assert r_422.status_code == 422
        assert r_422.json()["code"] == ErrorCode.VALIDATION_ERROR.value
        assert oversized_code not in r_422.text
        assert "SECRET-OVERSIZED" not in r_422.text

        r_extra = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN},
            json={"access_code": TEST_ACCESS_CODE, "unknown": "bad"},
        )
        assert r_extra.status_code == 422
        assert TEST_ACCESS_CODE not in r_extra.text

        r_bad_json = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN, "Content-Type": "application/json"},
            content=b"{not-valid-json",
        )
        assert r_bad_json.status_code == 422

        r_non_dict = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN},
            json=["not-an-object"],
        )
        assert r_non_dict.status_code == 422


@pytest.mark.unit
async def test_access_code_never_appears_in_logs_or_otel_spans(
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(AllowListSpanExporter(exporter)))

    raw_secret = "AAAA-BBBB-CCCC-0000"
    wrong_attempt = "ZZZZ-YYYY-XXXX-1111"

    app = create_app(
        _gateway_settings(chat_access_code=raw_secret),
        api_client=api_client,
        clock=clock,
        tracer_provider=provider,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        assert (
            await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        ).status_code == 403
        assert (
            await client.post(
                "/v1/chat/sessions",
                headers={"Origin": ORIGIN},
                json={"access_code": wrong_attempt},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/chat/sessions",
                headers={"Origin": ORIGIN},
                json={"access_code": raw_secret},
            )
        ).status_code == 201

    captured = capsys.readouterr()
    all_logs = captured.out + captured.err
    # Neither raw nor normalized nor hashed code may appear in logs or spans
    from conversation_gateway.security.access_code import normalize_access_code
    from conversation_gateway.security.hashing import GatewayHasher, HmacPurpose

    hasher = GatewayHasher(HASH_KEY.encode("utf-8"))
    secret_hash = hasher.hash_value(HmacPurpose.ACCESS_CODE, normalize_access_code(raw_secret))
    wrong_hash = hasher.hash_value(HmacPurpose.ACCESS_CODE, normalize_access_code(wrong_attempt))

    for forbidden in (
        raw_secret,
        normalize_access_code(raw_secret),
        secret_hash,
        wrong_attempt,
        normalize_access_code(wrong_attempt),
        wrong_hash,
    ):
        assert forbidden not in all_logs

    spans = exporter.get_finished_spans()
    assert len(spans) > 0
    for span in spans:
        attrs: dict[str, Any] = dict(span.attributes or {})
        serialized = str(attrs)
        for forbidden in (
            raw_secret,
            normalize_access_code(raw_secret),
            secret_hash,
            wrong_attempt,
            wrong_hash,
        ):
            assert forbidden not in serialized


@pytest.mark.unit
async def test_health_ready_fails_outside_local_when_access_code_missing_or_short() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)

    prod_settings = GatewaySettings(
        app_env="production",
        llm_mode=LlmMode.LIVE,
        google_genai_use_enterprise=True,
        google_cloud_project="example-proj",
        google_cloud_location="us",
        gcp_region="us-central1",
        model_armor_template_id="tmpl-1",
        scheduling_api_url="https://scheduling.internal.example",
        id_token_audience="https://scheduling.internal.example",
        hash_hmac_key=SecretStr(HASH_KEY),
        session_cookie_key=SecretStr(COOKIE_KEY),
        client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
        cors_allowed_origins=[ORIGIN],
        chat_access_mode="required",
        chat_access_code=SecretStr(TEST_ACCESS_CODE),
    )
    app = create_app(
        prod_settings,
        api_client=api_client,
        clock=clock,
        credential_checker=lambda: True,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        assert (await client.get("/health/ready")).status_code == 200
        # Simulate missing/short secret detected by /health/ready guard
        prod_settings.chat_access_code = SecretStr("TOO-SHORT")
        ready_resp = await client.get("/health/ready")
        assert ready_resp.status_code == 503
        assert "TOO-SHORT" not in ready_resp.text


@pytest.mark.unit
async def test_oversized_request_body_over_4kib_returns_413_without_echoing() -> None:
    clock = FixedClock(FROZEN_NOW)
    api_client = _make_scheduling_client(clock)
    app = create_app(
        _gateway_settings(),
        api_client=api_client,
        clock=clock,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )

    secret_marker = "SECRET-MARKER-413-CHECK"
    huge_payload = ('{"access_code":"' + secret_marker + ("A" * 5000) + '"}').encode("utf-8")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
    ) as client:
        # 1) Rejected via Content-Length header
        r_cl = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN, "Content-Type": "application/json"},
            content=huge_payload,
        )
        assert r_cl.status_code == 413
        assert r_cl.headers["content-type"].startswith("application/problem+json")
        assert r_cl.json()["code"] == ErrorCode.VALIDATION_ERROR.value
        assert secret_marker not in r_cl.text

        # 2) Rejected via bounded streaming read (chunked body without Content-Length)
        async def _chunked_body() -> AsyncIterator[bytes]:
            yield huge_payload[:2048]
            yield huge_payload[2048:]

        r_stream = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": ORIGIN, "Content-Type": "application/json"},
            content=_chunked_body(),
        )
        assert r_stream.status_code == 413
        assert r_stream.headers["content-type"].startswith("application/problem+json")
        assert r_stream.json()["code"] == ErrorCode.VALIDATION_ERROR.value
        assert secret_marker not in r_stream.text
