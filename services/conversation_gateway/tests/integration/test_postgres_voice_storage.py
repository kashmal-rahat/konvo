"""PostgreSQL 17 integration tests for V4.1: lease renewal, voice_calls, limits, purge, grants."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from google.adk.events import Event
from google.adk.sessions import DatabaseSessionService
from google.genai import types
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from testcontainers.postgres import PostgresContainer

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from conversation_gateway.persistence.bootstrap_grants import apply_session_grants
from conversation_gateway.persistence.engine import DatabaseConfig, create_database_engine
from conversation_gateway.persistence.purge import purge_expired_sessions
from conversation_gateway.persistence.session_lock import (
    PostgresSessionLockStore,
    SessionLease,
)
from conversation_gateway.persistence.session_store import PostgresChatSessionStore
from conversation_gateway.persistence.voice_calls import (
    PostgresVoiceCallStore,
    VoiceLimitReached,
    VoiceLimits,
)
from riverbend_agent.clock import FixedClock
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_contracts import ErrorCode

POSTGRES_IMAGE = (
    "postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73"
)
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
FROZEN_NOW = datetime(2026, 12, 11, 15, 0, 0, tzinfo=UTC)
ORIGIN = "https://chat.riverbend.example"
HASH_KEY = "test-pg-v41-hmac-key"
COOKIE_KEY = "test-pg-v41-cookie-key"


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


@pytest.mark.integration
async def test_postgres_session_lock_renew_owner_wrong_owner_expired_and_taken_over() -> None:
    """AC 1 (Postgres): renew uses DB now(); wrong owner, expired, and taken-over return None."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        db_url = _asyncpg_url(pg.get_connection_url())
        await asyncio.to_thread(_run_alembic, db_url, "upgrade", "head")

        frozen_clock = FixedClock(FROZEN_NOW)
        handle1 = await create_database_engine(DatabaseConfig(database_url=db_url))
        handle2 = await create_database_engine(DatabaseConfig(database_url=db_url))
        try:
            store1 = PostgresSessionLockStore(handle1.engine)
            store2 = PostgresSessionLockStore(handle2.engine)

            lease1 = await store1.acquire(
                "sess-renew",
                ttl_seconds=0.35,
                retry_interval_seconds=0.02,
                wait_timeout_seconds=0.1,
            )
            await asyncio.sleep(0.05)
            renewed = await store1.renew(lease1, ttl_seconds=0.45)
            assert renewed is not None
            assert renewed.owner_id == lease1.owner_id
            assert renewed.expires_at > lease1.expires_at

            # Wrong owner gets None and does not modify lease
            wrong = SessionLease(
                session_id="sess-renew",
                owner_id=uuid4(),
                expires_at=renewed.expires_at,
            )
            assert await store2.renew(wrong, ttl_seconds=5.0) is None

            # Shrink TTL and let it expire without advancing frozen_clock -> renew never revives it
            short = await store1.renew(renewed, ttl_seconds=0.15)
            assert short is not None
            await asyncio.sleep(0.30)
            assert frozen_clock.now() == FROZEN_NOW
            assert await store1.renew(short, ttl_seconds=5.0) is None

            # Taken over by store2 -> old owner renew returns None; new owner renew succeeds
            lease2 = await store2.acquire(
                "sess-renew", ttl_seconds=1.0, retry_interval_seconds=0.02, wait_timeout_seconds=0.2
            )
            assert lease2.owner_id != lease1.owner_id
            assert await store1.renew(short, ttl_seconds=5.0) is None
            renewed2 = await store2.renew(lease2, ttl_seconds=2.0)
            assert renewed2 is not None
            assert renewed2.expires_at > lease2.expires_at
            await store2.release(renewed2)
        finally:
            await handle1.dispose()
            await handle2.dispose()


@pytest.mark.integration
async def test_postgres_text_turn_blocked_while_lease_renewed_and_succeeds_after_release() -> None:
    """AC 2 (Postgres): text turn gets 409 while lease is renewed, and 200 after release."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        db_url = _asyncpg_url(pg.get_connection_url())
        await asyncio.to_thread(_run_alembic, db_url, "upgrade", "head")

        handle = await create_database_engine(DatabaseConfig(database_url=db_url))
        try:
            ss = DatabaseSessionService(db_engine=handle.engine)
            await ss.prepare_tables()
            lock_store = PostgresSessionLockStore(handle.engine)
            settings = GatewaySettings(
                app_env="local",
                llm_mode=LlmMode.STUB,
                chat_access_mode="disabled",
                scheduling_api_url="http://scheduling.local",
                hash_hmac_key=SecretStr(HASH_KEY),
                session_cookie_key=SecretStr(COOKIE_KEY),
                client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
                cors_allowed_origins=[ORIGIN],
                session_lock_retry_seconds=0.02,
                session_lock_wait_timeout_seconds=0.15,
            )
            app = create_app(
                settings,
                clock=FixedClock(FROZEN_NOW),
                session_service=ss,
                session_store=PostgresChatSessionStore(handle.engine),
                lock_store=lock_store,
                classifier=NoopSafetyClassifier(),
                model_armor=NoopModelArmorScreener(),
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN
            ) as client:
                r = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
                assert r.status_code == 201
                cookie_val = client.cookies.get("__Host-riverbend_session")
                assert cookie_val is not None
                session_id = app.state.container.cookie_signer.verify(cookie_val)
                assert session_id is not None

                lease = await lock_store.acquire(
                    session_id, ttl_seconds=0.35, wait_timeout_seconds=0.1
                )
                stop_renew = asyncio.Event()
                renew_count = 0

                async def _renew_loop() -> None:
                    nonlocal lease, renew_count
                    while not stop_renew.is_set():
                        await asyncio.sleep(0.08)
                        updated = await lock_store.renew(lease, ttl_seconds=0.45)
                        if updated is not None:
                            lease = updated
                            renew_count += 1

                renew_task = asyncio.create_task(_renew_loop())
                try:
                    await asyncio.sleep(0.42)
                    assert renew_count >= 2
                    blocked = await client.post(
                        "/v1/chat/sessions/current/messages",
                        headers={"Origin": ORIGIN},
                        json={"text": "What are your hours?"},
                    )
                    assert blocked.status_code == 409
                    assert blocked.json()["code"] == ErrorCode.TURN_IN_PROGRESS.value
                finally:
                    stop_renew.set()
                    await renew_task

                await lock_store.release(lease)
                ok = await client.post(
                    "/v1/chat/sessions/current/messages",
                    headers={"Origin": ORIGIN},
                    json={"text": "What are your hours?"},
                )
                assert ok.status_code == 200
        finally:
            await handle.dispose()


@pytest.mark.integration
async def test_postgres_voice_call_store_limits_concurrency_crash_window_and_finish() -> None:
    """AC 3, 4, 5, 6 (Postgres): limits, 10x concurrent reserve, crash >60s, >24h window, finish."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        db_url = _asyncpg_url(pg.get_connection_url())
        await asyncio.to_thread(_run_alembic, db_url, "upgrade", "head")

        handle = await create_database_engine(DatabaseConfig(database_url=db_url))
        try:
            store = PostgresVoiceCallStore(handle.engine)

            # AC 3: session_calls, session_minutes, total_minutes, shrinking grant, finish rules
            limits = VoiceLimits(
                max_call_seconds=600,
                calls_per_session=3,
                seconds_per_session=900,
                seconds_total=1500,
            )

            # connected=False removes row cleanly
            assert await store.reserve(call_id="unconn", session_id="s1", limits=limits) == 600
            await store.finish("unconn", connected=False)
            await store.finish("unconn", connected=False)
            async with handle.engine.connect() as conn:
                count_unconn = await conn.scalar(
                    text("SELECT count(*) FROM voice_calls WHERE call_id = 'unconn'")
                )
                assert count_unconn == 0

            # Overrun finish caps at reserved_seconds + 30 (630 s) and second finish is no-op
            assert await store.reserve(call_id="c1", session_id="s1", limits=limits) == 600
            async with handle.engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE voice_calls SET started_at = now() - interval '700 seconds' "
                        "WHERE call_id = 'c1'"
                    )
                )
            await store.finish("c1", connected=True)
            async with handle.engine.connect() as conn:
                used_c1 = await conn.scalar(
                    text("SELECT used_seconds FROM voice_calls WHERE call_id = 'c1'")
                )
                assert used_c1 == 630
            # Second finish (even after moving started_at or with connected=False) changes nothing
            await store.finish("c1", connected=True)
            await store.finish("c1", connected=False)
            async with handle.engine.connect() as conn:
                used_c1_after = await conn.scalar(
                    text("SELECT used_seconds FROM voice_calls WHERE call_id = 'c1'")
                )
                assert used_c1_after == 630

            # Remaining for s1 = 270 s -> granted shrinks to 270 s
            assert await store.reserve(call_id="c2", session_id="s1", limits=limits) == 270
            async with handle.engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE voice_calls SET started_at = now() - interval '200.1 seconds' "
                        "WHERE call_id = 'c2'"
                    )
                )
            await store.finish("c2", connected=True)
            async with handle.engine.connect() as conn:
                used_c2 = await conn.scalar(
                    text("SELECT used_seconds FROM voice_calls WHERE call_id = 'c2'")
                )
                assert used_c2 is not None
                assert 201 <= int(used_c2) <= 205
            # Pin exact used_seconds = 210 so remaining = 60 s is deterministic under CI load
            async with handle.engine.begin() as conn:
                await conn.execute(
                    text("UPDATE voice_calls SET used_seconds = 210 WHERE call_id = 'c2'")
                )

            # Remaining for s1 = 60 s -> exact minimum grant succeeds (3rd call)
            assert await store.reserve(call_id="c3", session_id="s1", limits=limits) == 60
            # 4th call hits session_calls (3/3) and stores nothing
            with pytest.raises(VoiceLimitReached) as exc_calls:
                await store.reserve(call_id="c4", session_id="s1", limits=limits)
            assert exc_calls.value.scope == "session_calls"

            # Raise calls_per_session to hit session_minutes (< 60 s left)
            more_calls = VoiceLimits(
                max_call_seconds=600,
                calls_per_session=10,
                seconds_per_session=900,
                seconds_total=1500,
            )
            with pytest.raises(VoiceLimitReached) as exc_sess_min:
                await store.reserve(call_id="c4", session_id="s1", limits=more_calls)
            assert exc_sess_min.value.scope == "session_minutes"
            async with handle.engine.connect() as conn:
                assert (
                    await conn.scalar(text("SELECT count(*) FROM voice_calls WHERE call_id = 'c4'"))
                    == 0
                )

            # Total used so far = 630 + 210 + 60 = 900 -> total remaining = 600
            # Use 541 s in s2 -> total remaining = 59 s -> s3 hits total_minutes
            assert await store.reserve(call_id="s2-1", session_id="s2", limits=more_calls) == 600
            async with handle.engine.begin() as conn:
                await conn.execute(
                    text("UPDATE voice_calls SET used_seconds = 541 WHERE call_id = 's2-1'")
                )
            with pytest.raises(VoiceLimitReached) as exc_tot_min:
                await store.reserve(call_id="s3-1", session_id="s3", limits=more_calls)
            assert exc_tot_min.value.scope == "total_minutes"

            # Clear table for focused AC 4, AC 5, AC 6 checks
            async with handle.engine.begin() as conn:
                await conn.execute(text("DELETE FROM voice_calls"))

            # AC 4: 10 concurrent reserves for the last slot -> exactly 1 succeeds
            race_limits = VoiceLimits(
                max_call_seconds=300,
                calls_per_session=3,
                seconds_per_session=600,
                seconds_total=300,
            )
            race_results = await asyncio.gather(
                *(
                    store.reserve(call_id=f"race-{i}", session_id=f"rs-{i}", limits=race_limits)
                    for i in range(10)
                ),
                return_exceptions=True,
            )
            assert [r for r in race_results if isinstance(r, int)] == [300]
            assert sum(isinstance(r, VoiceLimitReached) for r in race_results) == 9
            async with handle.engine.connect() as conn:
                assert await conn.scalar(text("SELECT count(*) FROM voice_calls")) == 1

            # AC 5: crashed call stops holding full reservation after 60 s
            async with handle.engine.begin() as conn:
                await conn.execute(text("DELETE FROM voice_calls"))
            crash_limits = VoiceLimits(
                max_call_seconds=600,
                calls_per_session=5,
                seconds_per_session=1200,
                seconds_total=600,
            )
            assert (
                await store.reserve(call_id="crash-1", session_id="s1", limits=crash_limits) == 600
            )
            # Seen 50 s ago (within 60 s): still holds full 600 s reservation
            async with handle.engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE voice_calls "
                        "SET started_at = now() - interval '70 seconds', "
                        "    last_seen_at = now() - interval '50 seconds' "
                        "WHERE call_id = 'crash-1'"
                    )
                )
            with pytest.raises(VoiceLimitReached) as exc_still_active:
                await store.reserve(call_id="after-crash", session_id="s2", limits=crash_limits)
            assert exc_still_active.value.scope == "total_minutes"

            # Heartbeat refreshes last_seen_at to DB now()
            await store.heartbeat("crash-1")
            async with handle.engine.connect() as conn:
                age_after_hb = await conn.scalar(
                    text(
                        "SELECT EXTRACT(EPOCH FROM (now() - last_seen_at)) "
                        "FROM voice_calls WHERE call_id = 'crash-1'"
                    )
                )
                assert age_after_hb is not None
                assert float(age_after_hb) < 5.0

            # Unseen for 65 s (last_seen_at - started_at = 20 s): releases 580 s
            async with handle.engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE voice_calls "
                        "SET started_at = now() - interval '85 seconds', "
                        "    last_seen_at = now() - interval '65 seconds' "
                        "WHERE call_id = 'crash-1'"
                    )
                )
            assert (
                await store.reserve(call_id="after-crash", session_id="s2", limits=crash_limits)
                == 580
            )

            # AC 6: calls older than 24 hours do not count
            async with handle.engine.begin() as conn:
                await conn.execute(text("DELETE FROM voice_calls"))
            day_limits = VoiceLimits(
                max_call_seconds=600,
                calls_per_session=1,
                seconds_per_session=600,
                seconds_total=600,
            )
            assert await store.reserve(call_id="old-1", session_id="s1", limits=day_limits) == 600
            async with handle.engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE voice_calls "
                        "SET started_at = now() - interval '23 hours 59 minutes', "
                        "    used_seconds = 600 "
                        "WHERE call_id = 'old-1'"
                    )
                )
            with pytest.raises(VoiceLimitReached) as exc_within_day:
                await store.reserve(call_id="early", session_id="s1", limits=day_limits)
            assert exc_within_day.value.scope == "session_calls"

            async with handle.engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE voice_calls "
                        "SET started_at = now() - interval '24 hours 1 second' "
                        "WHERE call_id = 'old-1'"
                    )
                )
            assert await store.reserve(call_id="fresh", session_id="s1", limits=day_limits) == 600
        finally:
            await handle.dispose()


@pytest.mark.integration
async def test_postgres_purge_removes_text_voice_sessions_and_usage_for_expired_only() -> None:
    """AC 7 (Postgres): purge removes expired text + voice sessions & voice_calls, keeps active."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        db_url = _asyncpg_url(pg.get_connection_url())
        await asyncio.to_thread(_run_alembic, db_url, "upgrade", "head")

        handle = await create_database_engine(DatabaseConfig(database_url=db_url))
        try:
            ss = DatabaseSessionService(db_engine=handle.engine)
            await ss.prepare_tables()
            sessions = PostgresChatSessionStore(handle.engine)
            voice_calls = PostgresVoiceCallStore(handle.engine)
            app_name = "riverbend_gateway"
            old_ts = FROZEN_NOW - timedelta(days=31)
            active_ts = FROZEN_NOW - timedelta(days=1)

            limits = VoiceLimits(
                max_call_seconds=600,
                calls_per_session=5,
                seconds_per_session=3600,
                seconds_total=18000,
            )

            # Seed expired browser session with text session + 2 voice sessions + 2 usage rows
            await sessions.create(session_id="exp-sess", session_ref_hash="a" * 64, now=old_ts)
            for sid in ("exp-sess", "voice-exp-1", "voice-exp-2"):
                created = await ss.create_session(
                    app_name=app_name, user_id="exp-sess", session_id=sid
                )
                await ss.append_event(
                    created,
                    Event(
                        invocation_id=f"inv-{sid}",
                        author="user",
                        content=types.Content(
                            role="user", parts=[types.Part.from_text(text="Hello")]
                        ),
                    ),
                )
            await voice_calls.reserve(call_id="voice-exp-1", session_id="exp-sess", limits=limits)
            await voice_calls.reserve(call_id="voice-exp-2", session_id="exp-sess", limits=limits)

            # Seed active browser session with text session + voice session + usage row
            await sessions.create(session_id="act-sess", session_ref_hash="b" * 64, now=active_ts)
            for sid in ("act-sess", "voice-act-1"):
                await ss.create_session(app_name=app_name, user_id="act-sess", session_id=sid)
            await voice_calls.reserve(call_id="voice-act-1", session_id="act-sess", limits=limits)

            purged = await purge_expired_sessions(
                engine=handle.engine,
                session_service=ss,
                app_name=app_name,
                now=FROZEN_NOW,
                retention_days=30,
            )
            assert purged == 1

            # Expired session's ADK sessions (text + voice), voice_calls, and chat_sessions are gone
            assert (await ss.list_sessions(app_name=app_name, user_id="exp-sess")).sessions == []
            assert await sessions.get("exp-sess") is None
            async with handle.engine.connect() as conn:
                exp_calls = await conn.scalar(
                    text("SELECT count(*) FROM voice_calls WHERE session_id = 'exp-sess'")
                )
                act_calls = await conn.scalar(
                    text("SELECT count(*) FROM voice_calls WHERE session_id = 'act-sess'")
                )
            assert exp_calls == 0
            assert act_calls == 1

            # Active session's text + voice ADK sessions and chat_sessions row remain intact
            act_ids = {
                s.id
                for s in (await ss.list_sessions(app_name=app_name, user_id="act-sess")).sessions
            }
            assert act_ids == {"act-sess", "voice-act-1"}
            assert await sessions.get("act-sess") is not None
        finally:
            await handle.dispose()


@pytest.mark.integration
async def test_postgres_migration_0002_roundtrip_and_runtime_role_grants_on_voice_calls() -> None:
    """AC 8 (Postgres): migration 0002 up/down/up, check constraint, and runtime role grants."""
    runtime_role = "riverbend_gw_v41_runtime"
    migrate_role = "riverbend_db_v41_migrate"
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
            # Migration up -> check -> down to 0001 -> verify dropped -> up again -> check
            await asyncio.to_thread(_run_alembic, migrate_url, "upgrade", "head")
            await asyncio.to_thread(_run_alembic, migrate_url, "check")
            await asyncio.to_thread(
                _run_alembic, migrate_url, "downgrade", "0001_initial_gateway_schema"
            )
            async with admin_handle.engine.connect() as conn:
                table_after_down = await conn.scalar(
                    text("SELECT to_regclass('public.voice_calls')")
                )
                assert table_after_down is None
            await asyncio.to_thread(_run_alembic, migrate_url, "upgrade", "head")
            await asyncio.to_thread(_run_alembic, migrate_url, "check")

            # Verify CHECK (reserved_seconds > 0)
            with pytest.raises(IntegrityError):
                async with admin_handle.engine.begin() as conn:
                    await conn.execute(
                        text(
                            "INSERT INTO voice_calls (call_id, session_id, reserved_seconds) "
                            "VALUES ('bad', 's1', 0)"
                        )
                    )

            await apply_session_grants(
                db_config=DatabaseConfig(database_url=migrate_url, statement_timeout_ms=5000),
                db_name=db_name,
                app_iam_user=runtime_role,
            )

            # Non-owner runtime role can reserve, heartbeat, and finish on voice_calls
            runtime_url = (
                f"postgresql+asyncpg://{runtime_role}:runtime-pw@"
                f"{pg.get_container_host_ip()}:{pg.get_exposed_port(5432)}/{db_name}"
            )
            runtime_handle = await create_database_engine(
                DatabaseConfig(database_url=runtime_url, statement_timeout_ms=5000)
            )
            try:
                voice_store = PostgresVoiceCallStore(runtime_handle.engine)
                limits = VoiceLimits(
                    max_call_seconds=300,
                    calls_per_session=3,
                    seconds_per_session=900,
                    seconds_total=3600,
                )
                assert (
                    await voice_store.reserve(
                        call_id="grant-call-1", session_id="grant-sess", limits=limits
                    )
                    == 300
                )
                await voice_store.heartbeat("grant-call-1")
                await voice_store.finish("grant-call-1", connected=True)

                assert (
                    await voice_store.reserve(
                        call_id="grant-call-2", session_id="grant-sess", limits=limits
                    )
                    == 300
                )
                await voice_store.finish("grant-call-2", connected=False)
            finally:
                await runtime_handle.dispose()
        finally:
            await admin_handle.dispose()
