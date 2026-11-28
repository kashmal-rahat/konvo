"""PostgreSQL 17 integration tests for conversation-gateway leases, ADK sessions, and purge."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from google.adk.events import Event, EventActions
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions import DatabaseSessionService
from google.genai import types
from pydantic import ConfigDict, SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.postgres import PostgresContainer

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from conversation_gateway.persistence.engine import DatabaseConfig, create_database_engine
from conversation_gateway.persistence.purge import purge_expired_sessions
from conversation_gateway.persistence.session_lock import (
    PostgresSessionLockStore,
    TurnInProgressError,
)
from conversation_gateway.persistence.session_store import PostgresChatSessionStore
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.pending import PendingActionSealer, create_book_pending_action
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_agent.state import set_pending_action
from riverbend_contracts import AppointmentTypeId, ErrorCode
from scheduling_api.adapters.http.app import create_app as create_scheduling_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.config import SchedulingApiSettings

POSTGRES_IMAGE = (
    "postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73"
)
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
FROZEN_NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
ORIGIN = "https://chat.riverbend.example"
HASH_KEY = "test-pg-hmac-key"
COOKIE_KEY = "test-pg-cookie-key"


def _asyncpg_url(sync_url: str) -> str:
    return sync_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://").replace(
        "postgresql://", "postgresql+asyncpg://"
    )


def _run_alembic(db_url: str, action: str, revision: str = "head") -> None:
    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    if action == "upgrade":
        command.upgrade(cfg, revision)
    elif action == "downgrade":
        command.downgrade(cfg, revision)
    elif action == "check":
        command.check(cfg)


class _BarrierLlm(BaseLlm):
    """Test LLM that waits on an asyncio.Event to hold a turn open across instances."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    started: asyncio.Event
    release: asyncio.Event

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        self.started.set()
        await self.release.wait()
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text="Done.")]),
            partial=False,
            turn_complete=True,
        )


@pytest.mark.integration
async def test_alembic_roundtrip_and_database_session_service_with_async_creator() -> None:
    """Verify Alembic migrations + Spike #2 local Postgres 17 async_creator pattern."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        db_url = _asyncpg_url(pg.get_connection_url())
        await asyncio.to_thread(_run_alembic, db_url, "upgrade", "head")
        await asyncio.to_thread(_run_alembic, db_url, "check")
        await asyncio.to_thread(_run_alembic, db_url, "downgrade", "base")
        await asyncio.to_thread(_run_alembic, db_url, "upgrade", "head")

        # Verify DatabaseSessionService(db_engine=...) with an external async_creator engine
        # (same SQLAlchemy pattern used by Cloud SQL Python Connector).
        raw_dsn = db_url.replace("postgresql+asyncpg://", "postgresql://")

        async def _creator() -> object:
            return await asyncpg.connect(raw_dsn)

        engine = create_async_engine("postgresql+asyncpg://", async_creator=_creator)
        try:
            session_service = DatabaseSessionService(db_engine=engine)
            await session_service.prepare_tables()
            created = await session_service.create_session(
                app_name="riverbend_gateway",
                user_id="sess-1",
                session_id="sess-1",
            )
            await session_service.append_event(
                created,
                Event(
                    invocation_id="inv-1",
                    author="user",
                    content=types.Content(role="user", parts=[types.Part.from_text(text="Hi")]),
                ),
            )
            loaded = await session_service.get_session(
                app_name="riverbend_gateway",
                user_id="sess-1",
                session_id="sess-1",
            )
            assert loaded is not None
            assert len(loaded.events) == 1
            await session_service.close()
            # ADK does not dispose externally owned engines; engine must still execute queries
            async with engine.connect() as conn:
                val = await conn.scalar(text("SELECT 1"))
                assert val == 1
        finally:
            await engine.dispose()


@pytest.mark.integration
async def test_postgres_lease_contention_crash_ttl_and_owner_checked_release() -> None:
    """Verify DB now() lease TTL expiry in real time even when the app clock is frozen."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        db_url = _asyncpg_url(pg.get_connection_url())
        await asyncio.to_thread(_run_alembic, db_url, "upgrade", "head")

        # Keep an app-level FixedClock completely frozen (simulating CLINIC_CLOCK_OVERRIDE)
        frozen_app_clock = FixedClock(FROZEN_NOW)
        handle1 = await create_database_engine(DatabaseConfig(database_url=db_url))
        handle2 = await create_database_engine(DatabaseConfig(database_url=db_url))
        try:
            store1 = PostgresSessionLockStore(handle1.engine)
            store2 = PostgresSessionLockStore(handle2.engine)

            # Instance 1 acquires a short-TTL lease and "crashes" (never releases)
            lease1 = await store1.acquire(
                "sess-crash",
                ttl_seconds=0.35,
                retry_interval_seconds=0.02,
                wait_timeout_seconds=0.1,
            )

            # Instance 2 fails with TurnInProgressError while DB lease is active
            with pytest.raises(TurnInProgressError):
                await store2.acquire(
                    "sess-crash",
                    ttl_seconds=0.35,
                    retry_interval_seconds=0.02,
                    wait_timeout_seconds=0.1,
                )

            # Wait in real time WITHOUT advancing frozen_app_clock -> DB now() expires lease
            await asyncio.sleep(0.45)
            assert frozen_app_clock.now() == FROZEN_NOW
            lease2 = await store2.acquire(
                "sess-crash",
                ttl_seconds=5.0,
                retry_interval_seconds=0.02,
                wait_timeout_seconds=0.2,
            )
            assert lease2.owner_id != lease1.owner_id

            # Stale Instance 1 late release MUST NOT delete Instance 2's active lease
            await store1.release(lease1)
            with pytest.raises(TurnInProgressError):
                await store1.acquire(
                    "sess-crash",
                    ttl_seconds=5.0,
                    retry_interval_seconds=0.02,
                    wait_timeout_seconds=0.08,
                )

            # Owner Instance 2 releases cleanly -> Instance 1 can now acquire
            await store2.release(lease2)
            lease3 = await store1.acquire(
                "sess-crash",
                ttl_seconds=5.0,
                retry_interval_seconds=0.02,
                wait_timeout_seconds=0.1,
            )
            await store1.release(lease3)
        finally:
            await handle1.dispose()
            await handle2.dispose()


@pytest.mark.integration
async def test_run_purge_job_entrypoint_against_postgres() -> None:
    """Verify conversation_gateway.purge.run_purge_job connects, purges old sessions, and closes."""
    from conversation_gateway.purge import run_purge_job

    with PostgresContainer(POSTGRES_IMAGE) as pg:
        db_url = _asyncpg_url(pg.get_connection_url())
        await asyncio.to_thread(_run_alembic, db_url, "upgrade", "head")

        handle = await create_database_engine(DatabaseConfig(database_url=db_url))
        try:
            ss = DatabaseSessionService(db_engine=handle.engine)
            await ss.prepare_tables()
            store = PostgresChatSessionStore(handle.engine)
            old_ts = datetime.now(UTC) - timedelta(days=45)
            recent_ts = datetime.now(UTC) - timedelta(days=1)

            await store.create(session_id="sess-old-job", session_ref_hash="a" * 64, now=old_ts)
            await ss.create_session(
                app_name="riverbend_gateway", user_id="sess-old-job", session_id="sess-old-job"
            )
            await store.create(
                session_id="sess-recent-job", session_ref_hash="b" * 64, now=recent_ts
            )
            await ss.create_session(
                app_name="riverbend_gateway",
                user_id="sess-recent-job",
                session_id="sess-recent-job",
            )
        finally:
            await handle.dispose()

        purge_settings = GatewaySettings(
            app_env="local",
            llm_mode=LlmMode.STUB,
            session_database_url=db_url,
            scheduling_api_url="http://scheduling.local",
            hash_hmac_key=SecretStr(HASH_KEY),
            session_cookie_key=SecretStr(COOKIE_KEY),
            client_ip_mode=ClientIpMode.LOCAL_PEER,
            session_retention_days=30,
        )
        purged_count = await run_purge_job(purge_settings)
        assert purged_count == 1

        verify_handle = await create_database_engine(DatabaseConfig(database_url=db_url))
        try:
            verify_ss = DatabaseSessionService(db_engine=verify_handle.engine)
            assert (
                await verify_ss.get_session(
                    app_name="riverbend_gateway",
                    user_id="sess-old-job",
                    session_id="sess-old-job",
                )
                is None
            )
            assert (
                await verify_ss.get_session(
                    app_name="riverbend_gateway",
                    user_id="sess-recent-job",
                    session_id="sess-recent-job",
                )
                is not None
            )
        finally:
            await verify_handle.dispose()


@pytest.mark.integration
async def test_cross_instance_typed_and_button_serialization_and_purge() -> None:
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        db_url = _asyncpg_url(pg.get_connection_url())
        await asyncio.to_thread(_run_alembic, db_url, "upgrade", "head")

        clock = FixedClock(FROZEN_NOW)
        api_settings = SchedulingApiSettings(
            app_env="local",
            slot_token_hmac_key=SecretStr("slot-secret"),
            appointment_token_hmac_key=SecretStr("appt-secret"),
            hash_hmac_key=SecretStr(HASH_KEY),
            trust_local_gateway_headers=True,
        )
        sched_container = build_in_memory_container(settings=api_settings, clock=clock)
        sched_app = create_scheduling_app(api_settings, container=sched_container)
        sched_http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=sched_app),
            base_url="http://scheduling.local",
        )
        api_client = SchedulingApiClient(
            base_url="http://scheduling.local",
            http_client=sched_http,
            id_token_provider=NoopIdTokenProvider(),
        )

        handle1 = await create_database_engine(DatabaseConfig(database_url=db_url))
        handle2 = await create_database_engine(DatabaseConfig(database_url=db_url))
        try:
            ss1 = DatabaseSessionService(db_engine=handle1.engine)
            ss2 = DatabaseSessionService(db_engine=handle2.engine)
            await ss1.prepare_tables()
            await ss2.prepare_tables()

            started = asyncio.Event()
            release = asyncio.Event()
            settings = GatewaySettings(
                app_env="local",
                llm_mode=LlmMode.STUB,
                chat_access_mode="disabled",
                scheduling_api_url="http://scheduling.local",
                hash_hmac_key=SecretStr(HASH_KEY),
                session_cookie_key=SecretStr(COOKIE_KEY),
                client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
                cors_allowed_origins=[ORIGIN],
                session_lock_retry_seconds=0.05,
                session_lock_wait_timeout_seconds=0.25,
            )
            app1 = create_app(
                settings,
                api_client=api_client,
                clock=clock,
                model=_BarrierLlm(model="barrier", started=started, release=release),
                session_service=ss1,
                session_store=PostgresChatSessionStore(handle1.engine),
                lock_store=PostgresSessionLockStore(handle1.engine),
                classifier=NoopSafetyClassifier(),
                model_armor=NoopModelArmorScreener(),
            )
            app2 = create_app(
                settings,
                api_client=api_client,
                clock=clock,
                model=_BarrierLlm(
                    model="barrier2", started=asyncio.Event(), release=asyncio.Event()
                ),
                session_service=ss2,
                session_store=PostgresChatSessionStore(handle2.engine),
                lock_store=PostgresSessionLockStore(handle2.engine),
                classifier=NoopSafetyClassifier(),
                model_armor=NoopModelArmorScreener(),
            )

            async with (
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app1), base_url=ORIGIN) as c1,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url=ORIGIN) as c2,
            ):
                r = await c1.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
                assert r.status_code == 201
                cookie_val = c1.cookies.get("__Host-riverbend_session")
                assert cookie_val is not None
                c2.cookies.set("__Host-riverbend_session", cookie_val)
                session_id = app1.state.container.cookie_signer.verify(cookie_val)
                assert session_id is not None

                # Seed pending action so button confirm on instance 2 would execute if unlocked
                avail = await api_client.find_availability(
                    type_id=AppointmentTypeId.FOLLOW_UP,
                    date_from=FROZEN_NOW.date(),
                    date_to=FROZEN_NOW.date() + timedelta(days=3),
                )
                sealer = PendingActionSealer(HASH_KEY)
                pending = create_book_pending_action(
                    slot_id=avail.slots[0].slot_id,
                    type_id=avail.slots[0].type_id,
                    type_name="Follow-up Visit",
                    starts_at=avail.slots[0].starts_at,
                    ends_at=avail.slots[0].ends_at,
                    display_time=avail.slots[0].display_label,
                    patient_name="Pat Test",
                    patient_dob=datetime(1980, 1, 1, tzinfo=UTC).date(),
                    sealer=sealer,
                    now=clock.now(),
                    proposed_at_turn=1,
                )
                sess = await ss1.get_session(
                    app_name=settings.adk_app_name, user_id=session_id, session_id=session_id
                )
                assert sess is not None
                delta: dict[str, object] = {}
                set_pending_action(delta, pending)
                await ss1.append_event(
                    sess,
                    Event(
                        invocation_id="seed",
                        author="riverbend_scheduling_assistant",
                        actions=EventActions(state_delta=delta),
                    ),
                )

                # Start typed turn on Instance 1, wait until it holds Postgres lease
                t1 = asyncio.create_task(
                    c1.post(
                        "/v1/chat/sessions/current/messages",
                        headers={"Origin": ORIGIN},
                        json={"text": "Hold turn"},
                    )
                )
                await asyncio.wait_for(started.wait(), timeout=5.0)

                # Concurrent button confirm on Instance 2 hits lease -> 409 turn_in_progress
                r_conflict = await c2.post(
                    "/v1/chat/sessions/current/messages",
                    headers={"Origin": ORIGIN},
                    json={"event": "confirm", "pending_action_id": pending.pending_action_id},
                )
                assert r_conflict.status_code == 409
                assert r_conflict.json()["code"] == ErrorCode.TURN_IN_PROGRESS.value

                # Release Instance 1 -> finishes & releases lease -> Instance 2 button succeeds!
                release.set()
                r1 = await t1
                assert r1.status_code == 200

                r_btn = await c2.post(
                    "/v1/chat/sessions/current/messages",
                    headers={"Origin": ORIGIN},
                    json={"event": "confirm", "pending_action_id": pending.pending_action_id},
                )
                assert r_btn.status_code == 200

                # Create a second recent session to verify 30-day purge keeps active ones
                recent_r = await c1.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
                assert recent_r.status_code == 201
                recent_id = app1.state.container.cookie_signer.verify(
                    recent_r.cookies.get("__Host-riverbend_session", "")
                )
                assert recent_id is not None

            # Verify hard turn cancel releases the real Postgres session_locks row before 45 s TTL
            slow_started = asyncio.Event()
            never_release = asyncio.Event()
            cancel_settings = GatewaySettings(
                app_env="local",
                llm_mode=LlmMode.STUB,
                chat_access_mode="disabled",
                scheduling_api_url="http://scheduling.local",
                hash_hmac_key=SecretStr(HASH_KEY),
                session_cookie_key=SecretStr(COOKIE_KEY),
                client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
                cors_allowed_origins=[ORIGIN],
                turn_timeout_seconds=0.15,
                session_lock_ttl_seconds=45.0,
            )
            cancel_app = create_app(
                cancel_settings,
                api_client=api_client,
                clock=clock,
                model=_BarrierLlm(model="slow-pg", started=slow_started, release=never_release),
                session_service=ss1,
                session_store=PostgresChatSessionStore(handle1.engine),
                lock_store=PostgresSessionLockStore(handle1.engine),
                classifier=NoopSafetyClassifier(),
                model_armor=NoopModelArmorScreener(),
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cancel_app), base_url=ORIGIN
            ) as c_cancel:
                r_cs = await c_cancel.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
                assert r_cs.status_code == 201
                r_timeout = await c_cancel.post(
                    "/v1/chat/sessions/current/messages",
                    headers={"Origin": ORIGIN},
                    json={"text": "Slow turn"},
                )
                assert r_timeout.status_code == 200
                assert "turn_timeout" in r_timeout.text
            async with handle1.engine.connect() as conn:
                remaining_locks = await conn.scalar(text("SELECT count(*) FROM session_locks"))
                assert remaining_locks == 0

            # Backdate first session to 31 days ago
            async with handle1.engine.begin() as conn:
                await conn.execute(
                    text("UPDATE chat_sessions SET last_active_at = :old WHERE session_id = :sid"),
                    {"old": FROZEN_NOW - timedelta(days=31), "sid": session_id},
                )

            purged = await purge_expired_sessions(
                engine=handle1.engine,
                session_service=ss1,
                app_name=settings.adk_app_name,
                now=FROZEN_NOW,
                retention_days=30,
            )
            assert purged == 1
            assert (
                await ss1.get_session(
                    app_name=settings.adk_app_name, user_id=session_id, session_id=session_id
                )
                is None
            )
            assert (
                await ss1.get_session(
                    app_name=settings.adk_app_name, user_id=recent_id, session_id=recent_id
                )
                is not None
            )
        finally:
            await sched_http.aclose()
            await handle1.dispose()
            await handle2.dispose()


@pytest.mark.integration
async def test_gateway_bootstrap_grants_enforces_runtime_role_privileges() -> None:
    """S2: PG17 non-owner role can CRUD gateway tables and prepare ADK tables."""
    from conversation_gateway.persistence.bootstrap_grants import apply_session_grants

    runtime_role = "riverbend_gw_runtime"
    migrate_role = "riverbend_db_migrate"
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        db_url = _asyncpg_url(pg.get_connection_url())

        admin_handle = await create_database_engine(
            DatabaseConfig(database_url=db_url, statement_timeout_ms=5000)
        )
        try:
            async with admin_handle.engine.begin() as conn:
                db_name = str(await conn.scalar(text("SELECT current_database()")))
                await conn.execute(
                    text(
                        f"CREATE ROLE \"{migrate_role}\" LOGIN PASSWORD 'migrate-pw' "
                        "NOSUPERUSER NOCREATEDB NOCREATEROLE"
                    )
                )
                await conn.execute(
                    text(
                        f"CREATE ROLE \"{runtime_role}\" LOGIN PASSWORD 'runtime-pw' "
                        "NOSUPERUSER NOCREATEDB NOCREATEROLE"
                    )
                )
                await conn.execute(
                    text(
                        f'GRANT CONNECT, CREATE ON DATABASE "{db_name}" '
                        f'TO "{migrate_role}" WITH GRANT OPTION'
                    )
                )
                await conn.execute(
                    text(
                        "GRANT USAGE, CREATE ON SCHEMA public "
                        f'TO "{migrate_role}" WITH GRANT OPTION'
                    )
                )

            migrate_url = (
                f"postgresql+asyncpg://{migrate_role}:migrate-pw@"
                f"{pg.get_container_host_ip()}:{pg.get_exposed_port(5432)}/{db_name}"
            )
            await asyncio.to_thread(_run_alembic, migrate_url, "upgrade", "head")

            await apply_session_grants(
                db_config=DatabaseConfig(database_url=migrate_url, statement_timeout_ms=5000),
                db_name=db_name,
                app_iam_user=runtime_role,
            )

            # Connect directly as the non-owner runtime role (not superuser)
            runtime_url = (
                f"postgresql+asyncpg://{runtime_role}:runtime-pw@"
                f"{pg.get_container_host_ip()}:{pg.get_exposed_port(5432)}/{db_name}"
            )
            runtime_handle = await create_database_engine(
                DatabaseConfig(database_url=runtime_url, statement_timeout_ms=5000)
            )
            try:
                # 1. ADK DatabaseSessionService.prepare_tables() works under non-owner role
                ss = DatabaseSessionService(db_engine=runtime_handle.engine)
                await ss.prepare_tables()
                created = await ss.create_session(
                    app_name="riverbend_scheduler",
                    user_id="grant-test-user",
                    session_id="grant-test-session",
                )
                assert created.id == "grant-test-session"

                # 2. Gateway chat_sessions and session_locks CRUD works under non-owner role
                store = PostgresChatSessionStore(runtime_handle.engine)
                await store.create(
                    session_id="grant-test-session",
                    session_ref_hash="a" * 64,
                    now=FROZEN_NOW,
                )
                assert await store.get("grant-test-session") is not None
                await store.touch(
                    session_id="grant-test-session",
                    now=FROZEN_NOW + timedelta(seconds=5),
                )
                await store.end(
                    session_id="grant-test-session",
                    now=FROZEN_NOW + timedelta(seconds=10),
                )

                locks = PostgresSessionLockStore(runtime_handle.engine)
                lease = await locks.acquire(
                    "grant-test-session", ttl_seconds=30, wait_timeout_seconds=1.0
                )
                await locks.release(lease)

                # 3. Re-running apply_session_grants as non-superuser db_migrate AFTER ADK
                #    created tables owned by runtime_role must stay idempotent!
                await apply_session_grants(
                    db_config=DatabaseConfig(database_url=migrate_url, statement_timeout_ms=5000),
                    db_name=db_name,
                    app_iam_user=runtime_role,
                )
            finally:
                await runtime_handle.dispose()
        finally:
            await admin_handle.dispose()
