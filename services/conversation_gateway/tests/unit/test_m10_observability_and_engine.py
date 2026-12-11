"""Unit tests for Cloud SQL IAM engine factory, OTLP exporter, purge CLI, and security edges."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from google.cloud.sql.connector import IPTypes, RefreshStrategy
from pydantic import SecretStr, ValidationError

from conversation_gateway import main as gw_main
from conversation_gateway import purge as gw_purge
from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http import app as gw_app
from conversation_gateway.http import dependencies as gw_deps
from conversation_gateway.observability import telemetry as gw_telemetry
from conversation_gateway.persistence import engine as gw_engine
from conversation_gateway.security.client_ip import extract_client_ip_prefix, truncate_ip_prefix
from conversation_gateway.security.cookies import SessionCookieSigner
from conversation_gateway.security.credentials import (
    default_gcp_credential_checker,
    validate_startup_guards,
)
from conversation_gateway.security.csrf import validate_origin
from conversation_gateway.security.hashing import GatewayHasher
from conversation_gateway.security.rate_limit import InMemoryRateLimiter

HASH_KEY = "unit-test-hash-hmac-key-32-bytes!!"
COOKIE_KEY = "unit-test-cookie-hmac-key-32bytes!"


def _local_settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, Any] = {
        "app_env": "local",
        "llm_mode": LlmMode.STUB,
        "hash_hmac_key": SecretStr(HASH_KEY),
        "session_cookie_key": SecretStr(COOKIE_KEY),
        "client_ip_mode": ClientIpMode.LOCAL_PEER,
        "cors_allowed_origins": ["http://localhost:8000"],
        "cookie_secure": False,
        "chat_access_mode": "disabled",
    }
    defaults.update(overrides)
    return GatewaySettings(**defaults)


@pytest.mark.unit
async def test_create_database_engine_cloud_sql_iam_and_dispose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cloud SQL IAM path uses IPTypes.PRIVATE, enable_iam_auth=True, asyncpg, and disposes."""
    connector_calls: list[dict[str, object]] = []
    connect_calls: list[dict[str, object]] = []
    closed = {"connector": False, "engine": False}

    class _FakeConnector:
        async def connect_async(self, instance: str, driver: str, **kwargs: object) -> object:
            connect_calls.append({"instance": instance, "driver": driver, **kwargs})
            return object()

        async def close_async(self) -> None:
            closed["connector"] = True

    class _FakeEngine:
        async def dispose(self) -> None:
            closed["engine"] = True

    async def _fake_create_connector(**kwargs: object) -> _FakeConnector:
        connector_calls.append(kwargs)
        return _FakeConnector()

    captured_engine_kwargs: dict[str, object] = {}

    def _fake_create_async_engine(url: str, **kwargs: object) -> _FakeEngine:
        captured_engine_kwargs["url"] = url
        captured_engine_kwargs.update(kwargs)
        return _FakeEngine()

    monkeypatch.setattr(gw_engine, "create_async_connector", _fake_create_connector)
    monkeypatch.setattr(gw_engine, "create_async_engine", _fake_create_async_engine)

    handle = await gw_engine.create_database_engine(
        gw_engine.DatabaseConfig(
            cloud_sql_instance="proj:us-central1:riverbend-sql",
            db_iam_user="gw@proj.iam",
            db_name="agent_sessions",
            statement_timeout_ms=4000,
        )
    )
    assert connector_calls == [
        {
            "ip_type": IPTypes.PRIVATE,
            "enable_iam_auth": True,
            "refresh_strategy": RefreshStrategy.LAZY,
        }
    ]
    assert captured_engine_kwargs["url"] == "postgresql+asyncpg://"
    assert handle.async_creator is not None

    await handle.async_creator()
    assert connect_calls == [
        {
            "instance": "proj:us-central1:riverbend-sql",
            "driver": "asyncpg",
            "user": "gw@proj.iam",
            "db": "agent_sessions",
            "enable_iam_auth": True,
            "ip_type": IPTypes.PRIVATE,
            "server_settings": {"statement_timeout": "4000"},
        }
    ]

    await handle.dispose()
    assert closed == {"connector": True, "engine": True}


@pytest.mark.unit
async def test_create_database_engine_local_url_and_incomplete_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local URL bypasses Cloud SQL Connector; incomplete config raises ValueError."""
    disposed = {"engine": False}

    class _FakeEngine:
        async def dispose(self) -> None:
            disposed["engine"] = True

    monkeypatch.setattr(gw_engine, "create_async_engine", lambda url, **kw: _FakeEngine())
    handle = await gw_engine.create_database_engine(
        gw_engine.DatabaseConfig(database_url="postgresql+asyncpg://u:p@localhost/db")
    )
    assert handle.connector is None
    await handle.dispose()
    assert disposed["engine"] is True

    with pytest.raises(ValueError, match="Session database configuration incomplete"):
        await gw_engine.create_database_engine(gw_engine.DatabaseConfig())


@pytest.mark.unit
async def test_build_postgres_container_lifespan_health_and_error_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_postgres_container wires ADK DatabaseSessionService, health check, and cleanup."""
    events: list[str] = []
    should_fail_select = {"flag": False}

    class _FakeConn:
        async def execute(self, stmt: object) -> None:
            _ = stmt
            if should_fail_select["flag"]:
                raise RuntimeError("db down")

    class _FakeEngine:
        @asynccontextmanager
        async def connect(self) -> AsyncIterator[_FakeConn]:
            yield _FakeConn()

        async def dispose(self) -> None:
            events.append("engine_disposed")

    class _FakeSessionService:
        def __init__(self, *, db_engine: object) -> None:
            self.db_engine = db_engine

        async def prepare_tables(self) -> None:
            events.append("prepare_tables")

    fake_handle = gw_engine.DatabaseEngineHandle(engine=_FakeEngine())  # type: ignore[arg-type]

    async def _fake_create_db(cfg: gw_engine.DatabaseConfig) -> gw_engine.DatabaseEngineHandle:
        events.append(f"create_db:{cfg.db_name}")
        return fake_handle

    monkeypatch.setattr(gw_deps, "create_database_engine", _fake_create_db)
    monkeypatch.setattr(gw_deps, "DatabaseSessionService", _FakeSessionService)

    settings = _local_settings(
        session_database_url="postgresql+asyncpg://u:p@localhost/agent_sessions",
        clinic_clock_override="2026-12-01T09:00:00-07:00",
    )
    container = await gw_deps.build_postgres_container(settings=settings)
    assert await container.db_health_check() is True
    should_fail_select["flag"] = True
    assert await container.db_health_check() is False

    await container.close()
    assert "prepare_tables" in events
    assert "engine_disposed" in events

    class _FailingSessionService:
        def __init__(self, *, db_engine: object) -> None:
            _ = db_engine

        async def prepare_tables(self) -> None:
            raise RuntimeError("migration missing")

    events.clear()
    monkeypatch.setattr(gw_deps, "DatabaseSessionService", _FailingSessionService)
    with pytest.raises(RuntimeError, match="migration missing"):
        await gw_deps.build_postgres_container(settings=settings)
    assert "engine_disposed" in events


@pytest.mark.unit
async def test_gateway_use_postgres_lifespan_and_static_dir_edges(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """create_app(use_postgres=True) initializes/closes container and mounts static dir."""
    closed = {"flag": False}

    class _SpyEngine:
        async def dispose(self) -> None:
            closed["flag"] = True

    async def _fake_build_pg(**kwargs: Any) -> gw_deps.GatewayContainer:  # noqa: ANN401
        container = gw_deps.build_in_memory_container(
            settings=kwargs["settings"],
            clock=kwargs["clock"],
            api_client=kwargs["api_client"],
            model=kwargs["model"],
            classifier=kwargs["classifier"],
            model_armor=kwargs["model_armor"],
            access_code_monotonic_fn=kwargs["access_code_monotonic_fn"],
            credential_checker=kwargs["credential_checker"],
        )
        container.db_handle = gw_engine.DatabaseEngineHandle(
            engine=_SpyEngine(),  # type: ignore[arg-type]
        )
        return container

    monkeypatch.setattr(gw_app, "build_postgres_container", _fake_build_pg)

    (tmp_path / "bundle.js").write_text("console.log('ok');", encoding="utf-8")
    settings = _local_settings(
        widget_dist_dir=str(tmp_path),
        cors_allowed_origins=[],
        rate_limit_messages_per_minute=1,
    )
    app = gw_app.create_app(settings, use_postgres=True)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost:8000",
        ) as client,
    ):
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/widget/bundle.js")).status_code == 200
        end_resp = await client.post(
            "/v1/chat/sessions/current:end",
            headers={"Origin": "http://localhost:8000"},
        )
        assert end_resp.status_code == 200
        assert end_resp.json() == {"session_active": False}

        sess_resp = await client.post(
            "/v1/chat/sessions",
            headers={"Origin": "http://localhost:8000"},
        )
        assert sess_resp.status_code == 201
        m1 = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": "http://localhost:8000"},
            json={"text": "What are your hours?"},
        )
        assert m1.status_code == 200
        m2 = await client.post(
            "/v1/chat/sessions/current/messages",
            headers={"Origin": "http://localhost:8000"},
            json={"text": "Hello again"},
        )
        assert m2.status_code == 429
        assert "retry-after" in m2.headers
    assert closed["flag"] is True


@pytest.mark.unit
async def test_purge_cli_run_and_validation_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """run_purge_job disposes engine; purge.main logs non-secret validation errors and exits 1."""
    disposed = {"flag": False}

    class _FakeEngine:
        async def dispose(self) -> None:
            disposed["flag"] = True

    class _FakeSessionService:
        def __init__(self, *, db_engine: object) -> None:
            _ = db_engine

        async def prepare_tables(self) -> None:
            return None

    async def _fake_create_db(cfg: gw_engine.DatabaseConfig) -> gw_engine.DatabaseEngineHandle:
        _ = cfg
        return gw_engine.DatabaseEngineHandle(engine=_FakeEngine())  # type: ignore[arg-type]

    async def _fake_purge(**kwargs: object) -> int:
        _ = kwargs
        return 7

    monkeypatch.setattr(gw_purge, "create_database_engine", _fake_create_db)
    monkeypatch.setattr(gw_purge, "DatabaseSessionService", _FakeSessionService)
    monkeypatch.setattr(gw_purge, "purge_expired_sessions", _fake_purge)

    deleted = await gw_purge.run_purge_job(_local_settings())
    assert deleted == 7
    assert disposed["flag"] is True

    secret_val = "SUPER-SECRET-SHOULD-NOT-LEAK-999"
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("LLM_MODE", "stub")
    monkeypatch.setenv("HASH_HMAC_KEY", secret_val)
    monkeypatch.setenv("SESSION_COOKIE_KEY", secret_val)
    with pytest.raises(SystemExit) as exc_info:
        gw_purge.main()
    assert exc_info.value.code == 1
    stderr = capsys.readouterr().err
    parsed = json.loads(stderr.strip())
    assert parsed["event"] == "purge_configuration_invalid"
    assert secret_val not in stderr

    ran = {"called": False}

    def _fake_asyncio_run(coro: Any) -> None:  # noqa: ANN401
        coro.close()
        ran["called"] = True

    monkeypatch.setattr(gw_purge, "GatewaySettings", lambda: _local_settings())
    monkeypatch.setattr("conversation_gateway.purge.asyncio.run", _fake_asyncio_run)
    gw_purge.main()
    assert ran["called"] is True


@pytest.mark.unit
def test_gateway_main_happy_path_and_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """main() invokes uvicorn on happy path and logs RuntimeError without secrets on failure."""
    uvicorn_calls: list[dict[str, object]] = []
    monkeypatch.setattr(gw_main, "GatewaySettings", lambda: _local_settings())
    monkeypatch.setattr(gw_main, "create_app", lambda settings, use_postgres: FastAPI())
    monkeypatch.setattr(
        "conversation_gateway.main.uvicorn.run",
        lambda app, **kw: uvicorn_calls.append(kw),
    )
    gw_main.main()
    assert len(uvicorn_calls) == 1
    assert uvicorn_calls[0]["port"] == 8000

    monkeypatch.setattr(
        gw_main,
        "create_app",
        lambda settings, use_postgres: (_ for _ in ()).throw(RuntimeError("creds missing")),
    )
    with pytest.raises(SystemExit) as exc_info:
        gw_main.main()
    assert exc_info.value.code == 1
    parsed = json.loads(capsys.readouterr().err.strip())
    assert parsed["error_type"] == "RuntimeError"


@pytest.mark.unit
def test_security_helpers_edge_cases_and_telemetry_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover client_ip, cookies, hashing, csrf, rate_limit eviction, credentials, and telemetry."""
    assert truncate_ip_prefix(None) == "peer:unknown"
    assert truncate_ip_prefix("   ") == "peer:unknown"
    assert truncate_ip_prefix("not-an-ip") == "peer:not-an-ip"
    assert truncate_ip_prefix("::ffff:203.0.113.42") == "203.0.113.0/24"
    assert (
        extract_client_ip_prefix(
            mode=ClientIpMode.EXTERNAL_LB,
            xff_headers=[" , 198.51.100.7 "],
            peer_host="10.0.0.1",
        )
        == "198.51.100.0/24"
    )
    assert (
        extract_client_ip_prefix(
            mode=ClientIpMode.EXTERNAL_LB,
            xff_headers=[],
            peer_host="10.0.0.5",
        )
        == "10.0.0.0/24"
    )

    with pytest.raises(ValueError, match="empty"):
        SessionCookieSigner(b"")
    signer = SessionCookieSigner(b"cookie-secret-key")
    with pytest.raises(ValueError, match="Invalid session_id"):
        signer.sign("bad id!")
    valid_cookie = signer.sign("valid_session_id_123")
    assert signer.verify("only.two") is None
    assert signer.verify("v2.valid_session_id_123." + "0" * 64) is None
    assert signer.verify("v1.bad!." + "0" * 64) is None
    assert signer.verify("v1.valid_session_id_123.nothex") is None
    tampered = valid_cookie[:-1] + ("0" if valid_cookie[-1] != "0" else "1")
    assert signer.verify(tampered) is None

    with pytest.raises(ValueError, match="empty"):
        GatewayHasher(b"")
    hasher = GatewayHasher(b"master-key")
    with pytest.raises(ValueError, match="Client IP prefix"):
        hasher.hash_client_ip_prefix("   ")
    with pytest.raises(ValueError, match="Session identifier"):
        hasher.hash_session_ref("   ")

    assert (
        validate_origin(origin="null", request_origin="https://a.test", allowed_origins=[]) is False
    )
    assert (
        validate_origin(
            origin="https://a.test",
            request_origin=None,
            allowed_origins=["https://a.test"],
        )
        is True
    )

    now = [100.0]
    limiter = InMemoryRateLimiter(max_requests=5, window_seconds=10.0, monotonic_fn=lambda: now[0])
    from conversation_gateway.security import rate_limit as rl_mod

    monkeypatch.setattr(rl_mod, "_MAX_TRACKED_KEYS", 2)
    assert limiter.check("k1").allowed is True
    assert limiter.check("k2").allowed is True
    assert limiter.check("k3").allowed is True
    assert "k1" not in limiter._buckets
    now[0] = 200.0
    assert limiter.check("k4").allowed is True
    assert "k2" not in limiter._buckets

    monkeypatch.setattr(
        "conversation_gateway.security.credentials.google.auth.default",
        lambda: (object(), "p"),
    )
    assert default_gcp_credential_checker() is True
    monkeypatch.setattr(
        "conversation_gateway.security.credentials.google.auth.default",
        lambda: (_ for _ in ()).throw(RuntimeError("no adc")),
    )
    assert default_gcp_credential_checker() is False

    prod = GatewaySettings(
        app_env="production",
        llm_mode=LlmMode.LIVE,
        google_genai_use_enterprise=True,
        google_cloud_project="proj",
        google_cloud_location="us",
        gcp_region="us-central1",
        model_armor_template_id="tmpl",
        scheduling_api_url="https://api.example",
        id_token_audience="https://api.example",
        hash_hmac_key=SecretStr(HASH_KEY),
        session_cookie_key=SecretStr(COOKIE_KEY),
        client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
        chat_access_code=SecretStr("TEST-CODE-0000-0000"),
    )
    ok, _ = validate_startup_guards(
        prod,
        credential_checker=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert ok is False
    prod.google_genai_use_enterprise = False
    ok_ent, _ = validate_startup_guards(prod, credential_checker=lambda: True)
    assert ok_ent is False

    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    mem = InMemorySpanExporter()
    wrapped = gw_telemetry.AllowListSpanExporter(mem)
    assert wrapped.force_flush() is True
    wrapped.shutdown()

    console_provider = gw_telemetry.configure_telemetry(
        FastAPI(), _local_settings(otel_exporter="console", google_cloud_project="proj-c")
    )
    console_provider.shutdown()

    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.setattr(
        "conversation_gateway.observability.telemetry.google.auth.default",
        lambda scopes=None: (object(), "detected-gw-proj"),
    )
    adc_otlp = gw_telemetry.configure_telemetry(
        FastAPI(),
        _local_settings(otel_exporter="otlp"),
    )
    assert adc_otlp.resource.attributes["gcp.project_id"] == "detected-gw-proj"
    adc_otlp.shutdown()

    local_otlp = gw_telemetry.configure_telemetry(
        FastAPI(),
        _local_settings(
            otel_exporter="otlp",
            otel_otlp_traces_endpoint="http://127.0.0.1:4318/v1/traces",
        ),
    )
    local_otlp.shutdown()
    assert not gw_telemetry._is_google_telemetry_endpoint(
        "http://telemetry.googleapis.com/v1/traces"
    )
    assert gw_telemetry._is_google_telemetry_endpoint("https://telemetry.googleapis.com/v1/traces")
    with pytest.raises(ValidationError, match="OTEL_OTLP_TRACES_ENDPOINT must use https://"):
        GatewaySettings(
            app_env="production",
            llm_mode=LlmMode.LIVE,
            google_genai_use_enterprise=True,
            google_cloud_project="example-proj",
            google_cloud_location="us",
            gcp_region="us-central1",
            model_armor_template_id="riverbend-prompt-guard",
            scheduling_api_url="https://scheduling-api.example.run.app",
            id_token_audience="https://scheduling-api.example.run.app",
            client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
            hash_hmac_key=SecretStr(HASH_KEY),
            session_cookie_key=SecretStr(COOKIE_KEY),
            chat_access_mode="required",
            chat_access_code=SecretStr("ABCD-EFGH-JKMN"),
            otel_exporter="otlp",
            otel_otlp_traces_endpoint="http://telemetry.googleapis.com/v1/traces",
        )

    with pytest.raises(ValidationError):
        _local_settings(thinking_level="MINIMAL")
    with pytest.raises(ValidationError):
        _local_settings(scheduling_api_url="ftp://invalid")
    with pytest.raises(ValidationError):
        _local_settings(hash_hmac_key=SecretStr("   "))
    with pytest.raises(ValidationError):
        _local_settings(clinic_time_zone="Mars/Olympus_Mons")
    with pytest.raises(ValidationError):
        _local_settings(clinic_clock_override="2026-12-01T09:00:00")
    s_none = _local_settings(
        cors_allowed_origins="",
        google_api_key="   ",
        clinic_clock_override="   ",
        database_url="postgresql+asyncpg://u:p@localhost/db",
    )
    assert s_none.cors_allowed_origins == []
    assert s_none.effective_session_database_url == "postgresql+asyncpg://u:p@localhost/db"
    assert s_none.parsed_clock_override() is None


@pytest.mark.unit
async def test_gateway_bootstrap_grants_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bootstrap_grants validates identifiers and grants agent_sessions access."""
    from conversation_gateway.persistence import bootstrap_grants as gw_bg

    role = "conversation-gateway@example-proj.iam"
    stmts = gw_bg.build_session_grant_statements(db_name="agent_sessions", app_iam_user=role)
    assert any(f'GRANT USAGE, CREATE ON SCHEMA public TO "{role}"' in s for s in stmts)
    assert any(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE "
        f'chat_sessions, session_locks, voice_calls TO "{role}"' in s
        for s in stmts
    )
    assert not any("ALL TABLES" in s for s in stmts)
    with pytest.raises(ValueError, match="database identifier"):
        gw_bg.build_session_grant_statements(db_name="bad;sql", app_iam_user="gw@proj.iam")
    with pytest.raises(ValueError, match="IAM role"):
        gw_bg.build_session_grant_statements(db_name="agent_sessions", app_iam_user='gw"; --')

    executed: list[str] = []
    disposed = {"flag": False}

    class _FakeConn:
        async def execute(self, stmt: object) -> None:
            executed.append(str(stmt))

    class _FakeEngine:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[_FakeConn]:
            yield _FakeConn()

        async def dispose(self) -> None:
            disposed["flag"] = True

    async def _fake_create_db(cfg: gw_engine.DatabaseConfig) -> gw_engine.DatabaseEngineHandle:
        _ = cfg
        return gw_engine.DatabaseEngineHandle(engine=_FakeEngine())  # type: ignore[arg-type]

    monkeypatch.setattr(gw_bg, "create_database_engine", _fake_create_db)
    await gw_bg.apply_session_grants(
        db_config=gw_engine.DatabaseConfig(
            database_url="postgresql+asyncpg://u:p@localhost/agent_sessions"
        ),
        db_name="agent_sessions",
        app_iam_user=role,
    )
    assert len(executed) == 4
    assert disposed["flag"] is True


@pytest.mark.unit
def test_gateway_bootstrap_grants_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """bootstrap_grants.main runs alembic and applies session grants when APP_DB_IAM_USER is set."""
    from conversation_gateway.persistence import bootstrap_grants as gw_bg

    executed: list[str] = []

    class _FakeConn:
        async def execute(self, stmt: object) -> None:
            executed.append(str(stmt))

    class _FakeEngine:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[_FakeConn]:
            yield _FakeConn()

        async def dispose(self) -> None:
            return None

    async def _fake_create_db(cfg: gw_engine.DatabaseConfig) -> gw_engine.DatabaseEngineHandle:
        _ = cfg
        return gw_engine.DatabaseEngineHandle(engine=_FakeEngine())  # type: ignore[arg-type]

    monkeypatch.setattr(gw_bg, "create_database_engine", _fake_create_db)
    subproc_calls: list[list[str]] = []
    monkeypatch.setattr(
        "conversation_gateway.persistence.bootstrap_grants.subprocess.run",
        lambda cmd, check: subproc_calls.append(cmd),
    )
    monkeypatch.delenv("APP_DB_IAM_USER", raising=False)
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_RUN_JOB", raising=False)
    gw_bg.main()
    assert len(subproc_calls) == 1

    # M8: Outside APP_ENV=local (or on Cloud Run), empty APP_DB_IAM_USER exits non-zero.
    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(SystemExit) as exc_prod:
        gw_bg.main()
    assert exc_prod.value.code == 1

    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("CLOUD_RUN_JOB", "conversation-gateway-migrate")
    with pytest.raises(SystemExit) as exc_job:
        gw_bg.main()
    assert exc_job.value.code == 1
    monkeypatch.delenv("CLOUD_RUN_JOB", raising=False)

    monkeypatch.setenv("APP_DB_IAM_USER", "conversation-gateway@example-proj.iam")
    monkeypatch.setenv("SESSION_DATABASE_URL", "postgresql+asyncpg://u:p@localhost/agent_sessions")
    gw_bg.main()
    assert len(executed) == 4

    monkeypatch.setattr(Path, "is_file", lambda self: False)
    assert gw_bg._alembic_ini_path() == Path("/app/services/conversation_gateway/alembic.ini")


@pytest.mark.unit
async def test_gateway_lifespan_shuts_down_tracer_provider() -> None:
    """M6: Gateway FastAPI lifespan shutdown calls tracer_provider.shutdown() to flush spans."""
    from opentelemetry.sdk.trace import TracerProvider

    shutdown_called = {"flag": False}

    class _SpyTracerProvider(TracerProvider):
        def shutdown(self) -> None:
            shutdown_called["flag"] = True
            super().shutdown()

    provider = _SpyTracerProvider()
    app = gw_app.create_app(_local_settings(), tracer_provider=provider)
    async with app.router.lifespan_context(app):
        assert shutdown_called["flag"] is False
    assert shutdown_called["flag"] is True
