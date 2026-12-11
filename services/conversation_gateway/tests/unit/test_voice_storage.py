"""Unit tests for V4.1 gateway storage: lease renewal, VoiceCallStore, grants, and purge."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from google.adk.sessions import InMemorySessionService
from pydantic import SecretStr
from sqlalchemy.exc import IntegrityError

from conversation_gateway.config import ClientIpMode, GatewaySettings, LlmMode
from conversation_gateway.http.app import create_app
from conversation_gateway.http.dependencies import (
    build_in_memory_container,
    build_postgres_container,
)
from conversation_gateway.persistence import bootstrap_grants
from conversation_gateway.persistence import engine as gw_engine
from conversation_gateway.persistence.purge import purge_expired_sessions
from conversation_gateway.persistence.session_lock import (
    InMemorySessionLockStore,
    SessionLease,
)
from conversation_gateway.persistence.voice_calls import (
    InMemoryVoiceCallStore,
    PostgresVoiceCallStore,
    VoiceLimitReached,
    VoiceLimits,
)
from riverbend_agent.clock import FixedClock
from riverbend_agent.policy.screening import NoopModelArmorScreener, NoopSafetyClassifier
from riverbend_contracts import ErrorCode

FROZEN_NOW = datetime(2026, 12, 11, 15, 0, 0, tzinfo=UTC)
ORIGIN = "https://chat.riverbend.example"
HASH_KEY = "unit-v41-hash-hmac-key-32-bytes!!"
COOKIE_KEY = "unit-v41-cookie-hmac-key-32bytes!"


def _local_settings(**overrides: object) -> GatewaySettings:
    defaults: dict[str, Any] = {
        "app_env": "local",
        "llm_mode": LlmMode.STUB,
        "hash_hmac_key": SecretStr(HASH_KEY),
        "session_cookie_key": SecretStr(COOKIE_KEY),
        "client_ip_mode": ClientIpMode.LOCAL_PEER,
        "cors_allowed_origins": [ORIGIN],
        "cookie_secure": False,
        "chat_access_mode": "disabled",
    }
    defaults.update(overrides)
    return GatewaySettings(**defaults)


@pytest.mark.unit
async def test_in_memory_session_lock_renew_owner_wrong_owner_expired_and_taken_over() -> None:
    """AC 1: renew extends active owned lease; wrong owner, expired, and taken-over return None."""
    store = InMemorySessionLockStore()
    lease1 = await store.acquire("sess-1", ttl_seconds=0.25, wait_timeout_seconds=0.1)

    await asyncio.sleep(0.03)
    renewed = await store.renew(lease1, ttl_seconds=0.35)
    assert renewed is not None
    assert renewed.session_id == lease1.session_id
    assert renewed.owner_id == lease1.owner_id
    assert renewed.expires_at > lease1.expires_at

    # Wrong owner cannot renew and does not disturb the real owner
    wrong_lease = SessionLease(
        session_id="sess-1",
        owner_id=uuid4(),
        expires_at=renewed.expires_at,
    )
    assert await store.renew(wrong_lease, ttl_seconds=1.0) is None
    still_owner = await store.renew(renewed, ttl_seconds=0.06)
    assert still_owner is not None

    # Expired lease is never revived, even when nobody else took it
    await asyncio.sleep(0.09)
    assert await store.renew(still_owner, ttl_seconds=1.0) is None

    # Taken-over lease: new owner acquires, old owner's renew returns None, new owner can renew
    lease2 = await store.acquire("sess-1", ttl_seconds=0.5, wait_timeout_seconds=0.1)
    assert lease2.owner_id != lease1.owner_id
    assert await store.renew(still_owner, ttl_seconds=1.0) is None
    renewed2 = await store.renew(lease2, ttl_seconds=1.0)
    assert renewed2 is not None
    assert renewed2.owner_id == lease2.owner_id
    await store.release(renewed2)


@pytest.mark.unit
async def test_in_memory_text_turn_blocked_while_lease_renewed_and_succeeds_after_release() -> None:
    """AC 2: text turn gets 409 turn_in_progress while lease is renewed, and 200 after release."""
    lock_store = InMemorySessionLockStore()
    settings = _local_settings(
        session_lock_retry_seconds=0.02,
        session_lock_wait_timeout_seconds=0.12,
    )
    app = create_app(
        settings,
        clock=FixedClock(FROZEN_NOW),
        lock_store=lock_store,
        classifier=NoopSafetyClassifier(),
        model_armor=NoopModelArmorScreener(),
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        sess_resp = await client.post("/v1/chat/sessions", headers={"Origin": ORIGIN})
        assert sess_resp.status_code == 201
        cookie_val = client.cookies.get("__Host-riverbend_session") or client.cookies.get(
            "riverbend_session"
        )
        assert cookie_val is not None
        session_id = app.state.container.cookie_signer.verify(cookie_val)
        assert session_id is not None

        lease = await lock_store.acquire(session_id, ttl_seconds=0.12, wait_timeout_seconds=0.1)
        stop_renew = asyncio.Event()
        renew_count = 0

        async def _renew_loop() -> None:
            nonlocal lease, renew_count
            while not stop_renew.is_set():
                await asyncio.sleep(0.04)
                updated = await lock_store.renew(lease, ttl_seconds=0.15)
                if updated is not None:
                    lease = updated
                    renew_count += 1

        renew_task = asyncio.create_task(_renew_loop())
        try:
            # Wait longer than the initial 0.12 s TTL so renewal is what keeps the lock alive
            await asyncio.sleep(0.18)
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


@pytest.mark.unit
async def test_in_memory_voice_call_store_session_calls_limit_and_finish_idempotency() -> None:
    """AC 3: session call limit under/at/over; connected=False frees slot; finish is idempotent."""
    clock = FixedClock(FROZEN_NOW)
    store = InMemoryVoiceCallStore(clock=clock)
    limits = VoiceLimits(
        max_call_seconds=600,
        calls_per_session=3,
        seconds_per_session=3600,
        seconds_total=18000,
    )

    # Call 1: started, failed before connect -> deleted, does not consume a call
    assert await store.reserve(call_id="voice-fail", session_id="s1", limits=limits) == 600
    await store.finish("voice-fail", connected=False)
    await store.finish("voice-fail", connected=False)  # idempotent second call

    # Calls 1..3 succeed (just under -> at limit)
    for idx in range(1, 4):
        granted = await store.reserve(call_id=f"voice-{idx}", session_id="s1", limits=limits)
        assert granted == 600
        clock.advance(timedelta(seconds=10.2))
        await store.finish(f"voice-{idx}", connected=True)

    # Calling finish again (connected=True or connected=False) does not alter used_seconds or delete
    clock.advance(timedelta(seconds=500))
    await store.finish("voice-3", connected=True)
    await store.finish("voice-3", connected=False)

    # Call 4 is over calls_per_session -> raises VoiceLimitReached("session_calls"), stores nothing
    with pytest.raises(VoiceLimitReached) as exc_info:
        await store.reserve(call_id="voice-4", session_id="s1", limits=limits)
    assert exc_info.value.scope == "session_calls"

    # Another session is unaffected by s1's call count
    assert await store.reserve(call_id="voice-s2", session_id="s2", limits=limits) == 600


@pytest.mark.unit
async def test_in_memory_voice_call_store_session_minutes_limit_and_shrinking_grant() -> None:
    """AC 3: session minutes under/at/over, grant shrinks to remainder, finish rounds up & caps."""
    clock = FixedClock(FROZEN_NOW)
    store = InMemoryVoiceCallStore(clock=clock)
    limits = VoiceLimits(
        max_call_seconds=600,
        calls_per_session=10,
        seconds_per_session=900,
        seconds_total=18000,
    )

    # Call 1 granted 600 s; runs 650 s -> finish caps at reserved_seconds + 30 = 630 s
    assert await store.reserve(call_id="c1", session_id="s1", limits=limits) == 600
    clock.advance(timedelta(seconds=650))
    await store.finish("c1", connected=True)

    # Remaining for s1 = 900 - 630 = 270 s -> granted shrinks from 600 to 270
    assert await store.reserve(call_id="c2", session_id="s1", limits=limits) == 270
    # Runs 209.1 s -> rounded up to 210 s -> remaining = 60 s (exact minimum threshold)
    clock.advance(timedelta(seconds=209.1))
    await store.finish("c2", connected=True)

    # Exactly 60 s left -> succeeds with grant of 60 s
    assert await store.reserve(call_id="c3", session_id="s1", limits=limits) == 60
    # Runs 1 s -> remaining = 59 s (< 60 s minimum threshold)
    clock.advance(timedelta(seconds=1))
    await store.finish("c3", connected=True)

    # 59 s remaining -> under 60 s threshold -> raises session_minutes and stores nothing
    with pytest.raises(VoiceLimitReached) as exc_info:
        await store.reserve(call_id="c4", session_id="s1", limits=limits)
    assert exc_info.value.scope == "session_minutes"

    # When max_call_seconds < 60, the minimum threshold is max_call_seconds
    short_limits = VoiceLimits(
        max_call_seconds=30,
        calls_per_session=10,
        seconds_per_session=900,
        seconds_total=18000,
    )
    # 59 s remaining >= 30 s -> grants 30 s
    assert await store.reserve(call_id="c5", session_id="s1", limits=short_limits) == 30
    clock.advance(timedelta(seconds=30))
    await store.finish("c5", connected=True)
    # 29 s remaining < 30 s -> raises session_minutes
    with pytest.raises(VoiceLimitReached) as short_exc:
        await store.reserve(call_id="c6", session_id="s1", limits=short_limits)
    assert short_exc.value.scope == "session_minutes"


@pytest.mark.unit
async def test_in_memory_voice_call_store_total_minutes_limit_and_shrinking_grant() -> None:
    """AC 3: total minutes under/at/over across sessions and grant shrinks to total remainder."""
    clock = FixedClock(FROZEN_NOW)
    store = InMemoryVoiceCallStore(clock=clock)
    limits = VoiceLimits(
        max_call_seconds=600,
        calls_per_session=5,
        seconds_per_session=1200,
        seconds_total=800,
    )

    assert await store.reserve(call_id="t1", session_id="s1", limits=limits) == 600
    clock.advance(timedelta(seconds=550))
    await store.finish("t1", connected=True)

    # Total remaining = 250 s; s2 has 1200 s left -> grant shrinks to 250 s
    assert await store.reserve(call_id="t2", session_id="s2", limits=limits) == 250
    clock.advance(timedelta(seconds=190))
    await store.finish("t2", connected=True)

    # Total remaining = 60 s -> s3 gets 60 s
    assert await store.reserve(call_id="t3", session_id="s3", limits=limits) == 60
    clock.advance(timedelta(seconds=1))
    await store.finish("t3", connected=True)

    # Total remaining = 59 s -> s4 rejected with total_minutes
    with pytest.raises(VoiceLimitReached) as exc_info:
        await store.reserve(call_id="t4", session_id="s4", limits=limits)
    assert exc_info.value.scope == "total_minutes"


@pytest.mark.unit
async def test_in_memory_voice_call_store_ten_concurrent_reserves_for_last_slot() -> None:
    """AC 4: ten concurrent reserve calls for the last slot -> exactly one succeeds."""
    clock = FixedClock(FROZEN_NOW)
    store = InMemoryVoiceCallStore(clock=clock)
    limits = VoiceLimits(
        max_call_seconds=300,
        calls_per_session=3,
        seconds_per_session=1200,
        seconds_total=300,
    )

    results = await asyncio.gather(
        *(
            store.reserve(call_id=f"race-{i}", session_id=f"sess-{i}", limits=limits)
            for i in range(10)
        ),
        return_exceptions=True,
    )
    successes = [r for r in results if isinstance(r, int)]
    failures = [r for r in results if isinstance(r, VoiceLimitReached)]
    assert successes == [300]
    assert len(failures) == 9
    assert all(f.scope == "total_minutes" for f in failures)


@pytest.mark.unit
async def test_in_memory_voice_call_store_crashed_call_releases_reservation_after_60s() -> None:
    """AC 5: open call unseen for 60 s drops reservation to last_seen_at - started_at."""
    clock = FixedClock(FROZEN_NOW)
    store = InMemoryVoiceCallStore(clock=clock)
    limits = VoiceLimits(
        max_call_seconds=600,
        calls_per_session=5,
        seconds_per_session=1200,
        seconds_total=600,
    )

    assert await store.reserve(call_id="crashed", session_id="s1", limits=limits) == 600
    clock.advance(timedelta(seconds=20))
    await store.heartbeat("crashed")

    # 59 s after heartbeat: still holds full 600 s reservation -> total remaining = 0
    clock.advance(timedelta(seconds=59))
    with pytest.raises(VoiceLimitReached) as exc_info:
        await store.reserve(call_id="next", session_id="s2", limits=limits)
    assert exc_info.value.scope == "total_minutes"

    # 60 s after heartbeat: crashed call counts only last_seen_at - started_at = 20 s -> 580 s free
    clock.advance(timedelta(seconds=1))
    assert await store.reserve(call_id="next", session_id="s2", limits=limits) == 580


@pytest.mark.unit
async def test_in_memory_voice_call_store_calls_older_than_24_hours_do_not_count() -> None:
    """AC 6: calls started more than 24 hours ago do not count toward calls or seconds."""
    clock = FixedClock(FROZEN_NOW)
    store = InMemoryVoiceCallStore(clock=clock)
    limits = VoiceLimits(
        max_call_seconds=600,
        calls_per_session=1,
        seconds_per_session=600,
        seconds_total=600,
    )

    assert await store.reserve(call_id="old", session_id="s1", limits=limits) == 600
    clock.advance(timedelta(seconds=600))
    await store.finish("old", connected=True)

    # At 23h 59m 59s since start: old call still blocks
    clock.set(FROZEN_NOW + timedelta(hours=24) - timedelta(seconds=1))
    with pytest.raises(VoiceLimitReached) as exc_info:
        await store.reserve(call_id="too-early", session_id="s1", limits=limits)
    assert exc_info.value.scope == "session_calls"

    # Past 24h since start: old call no longer counts toward calls or minutes
    clock.set(FROZEN_NOW + timedelta(hours=24, seconds=1))
    assert await store.reserve(call_id="fresh", session_id="s1", limits=limits) == 600


@pytest.mark.unit
async def test_purge_lists_and_deletes_all_adk_sessions_and_voice_calls_before_chat_session() -> (
    None
):
    """AC 7 (unit): purge deletes text + voice ADK sessions, voice_calls, then chat_sessions."""
    ss = InMemorySessionService()
    app_name = "riverbend_gateway"
    await ss.create_session(app_name=app_name, user_id="expired-1", session_id="expired-1")
    await ss.create_session(app_name=app_name, user_id="expired-1", session_id="voice-aaa")
    await ss.create_session(app_name=app_name, user_id="expired-1", session_id="voice-bbb")
    await ss.create_session(app_name=app_name, user_id="active-1", session_id="active-1")
    await ss.create_session(app_name=app_name, user_id="active-1", session_id="voice-active")

    executed_sql: list[str] = []

    class _FakeResult:
        def all(self) -> list[tuple[str]]:
            return [("expired-1",)]

    class _FakeConn:
        async def execute(self, stmt: object) -> _FakeResult:
            executed_sql.append(str(stmt))
            return _FakeResult()

    class _FakeEngine:
        @asynccontextmanager
        async def connect(self) -> AsyncIterator[_FakeConn]:
            yield _FakeConn()

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[_FakeConn]:
            yield _FakeConn()

    purged = await purge_expired_sessions(
        engine=_FakeEngine(),  # type: ignore[arg-type]
        session_service=ss,
        app_name=app_name,
        now=FROZEN_NOW,
        retention_days=30,
    )
    assert purged == 1
    assert (await ss.list_sessions(app_name=app_name, user_id="expired-1")).sessions == []
    active_ids = {
        s.id for s in (await ss.list_sessions(app_name=app_name, user_id="active-1")).sessions
    }
    assert active_ids == {"active-1", "voice-active"}

    # Verify deletion order inside DB transaction: voice_calls before chat_sessions
    delete_tables = [sql for sql in executed_sql if sql.startswith("DELETE FROM ")]
    voice_idx = next(i for i, sql in enumerate(delete_tables) if "DELETE FROM voice_calls" in sql)
    chat_idx = next(i for i, sql in enumerate(delete_tables) if "DELETE FROM chat_sessions" in sql)
    assert voice_idx < chat_idx


@pytest.mark.unit
async def test_grants_include_voice_calls_and_containers_wire_voice_call_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 8 + §3: grant statement includes voice_calls; containers expose VoiceCallStore."""
    role = "conversation-gateway@example-proj.iam"
    stmts = bootstrap_grants.build_session_grant_statements(
        db_name="agent_sessions",
        app_iam_user=role,
    )
    table_grant = next(s for s in stmts if "ON TABLE" in s)
    assert "voice_calls" in table_grant
    assert "chat_sessions" in table_grant
    assert "session_locks" in table_grant

    in_mem = build_in_memory_container(settings=_local_settings())
    assert isinstance(in_mem.voice_call_store, InMemoryVoiceCallStore)

    class _FakeEngine:
        async def dispose(self) -> None:
            return None

    class _FakeSessionService:
        def __init__(self, *, db_engine: object) -> None:
            _ = db_engine

        async def prepare_tables(self) -> None:
            return None

    async def _fake_create_db(cfg: gw_engine.DatabaseConfig) -> gw_engine.DatabaseEngineHandle:
        _ = cfg
        return gw_engine.DatabaseEngineHandle(engine=_FakeEngine())  # type: ignore[arg-type]

    from conversation_gateway.http import dependencies as gw_deps

    monkeypatch.setattr(gw_deps, "create_database_engine", _fake_create_db)
    monkeypatch.setattr(gw_deps, "DatabaseSessionService", _FakeSessionService)
    pg_container = await build_postgres_container(
        settings=_local_settings(
            session_database_url="postgresql+asyncpg://u:p@localhost/agent_sessions"
        )
    )
    try:
        assert isinstance(pg_container.voice_call_store, PostgresVoiceCallStore)
    finally:
        await pg_container.close()


@pytest.mark.unit
async def test_voice_call_store_edge_cases_and_db_failure_propagation() -> None:
    """Edge cases: invalid max_call_seconds, unknown/finished no-ops, DB error raised on reserve."""
    clock = FixedClock(FROZEN_NOW)
    store = InMemoryVoiceCallStore(clock=clock)
    bad_limits = VoiceLimits(
        max_call_seconds=0,
        calls_per_session=3,
        seconds_per_session=600,
        seconds_total=600,
    )
    with pytest.raises(ValueError, match="max_call_seconds"):
        await store.reserve(call_id="bad", session_id="s1", limits=bad_limits)

    # Unknown call_id no-ops
    await store.heartbeat("missing")
    await store.finish("missing", connected=True)
    await store.finish("missing", connected=False)

    # Crashed call with zero heartbeats counts 0 s after 60 s
    limits = VoiceLimits(
        max_call_seconds=300,
        calls_per_session=5,
        seconds_per_session=600,
        seconds_total=300,
    )
    assert await store.reserve(call_id="instant-crash", session_id="s1", limits=limits) == 300
    clock.advance(timedelta(seconds=60))
    assert await store.reserve(call_id="after-instant-crash", session_id="s2", limits=limits) == 300
    await store.finish("after-instant-crash", connected=True)
    # Heartbeat on already-finished call does nothing
    await store.heartbeat("after-instant-crash")

    # PostgresVoiceCallStore raises database failure during reserve (never allows unchecked call)
    class _FailingEngine:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[Any]:
            fail = True
            if fail:
                raise RuntimeError("database connection lost")
            yield  # pragma: no cover

    pg_store = PostgresVoiceCallStore(_FailingEngine())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="database connection lost"):
        await pg_store.reserve(call_id="db-err", session_id="s1", limits=limits)


@pytest.mark.unit
async def test_in_memory_voice_call_store_rejects_duplicate_call_id() -> None:
    """Duplicate call_id raises IntegrityError, stores nothing, and preserves used_seconds."""
    clock = FixedClock(FROZEN_NOW)
    store = InMemoryVoiceCallStore(clock=clock)
    limits = VoiceLimits(
        max_call_seconds=300,
        calls_per_session=5,
        seconds_per_session=300,
        seconds_total=1200,
    )

    assert await store.reserve(call_id="dup-1", session_id="s1", limits=limits) == 300
    clock.advance(timedelta(seconds=120))
    await store.finish("dup-1", connected=True)
    assert store._calls["dup-1"].used_seconds == 120

    with pytest.raises(IntegrityError):
        await store.reserve(call_id="dup-1", session_id="s1", limits=limits)

    assert store._calls["dup-1"].used_seconds == 120
    # Behavioral check: s1 still has 300 - 120 = 180 s left (not overwritten with a fresh 300 s row)
    assert await store.reserve(call_id="dup-2", session_id="s1", limits=limits) == 180


@pytest.mark.unit
async def test_purge_keeps_chat_session_row_for_retry_when_adk_delete_fails() -> None:
    """AC 7 retry safety: if deleting an ADK session fails, chat_sessions is not deleted."""
    ss = InMemorySessionService()
    app_name = "riverbend_gateway"
    await ss.create_session(app_name=app_name, user_id="exp-1", session_id="exp-1")
    await ss.create_session(app_name=app_name, user_id="exp-1", session_id="voice-1")

    class _FailingSessionService(InMemorySessionService):
        async def delete_session(self, *, app_name: str, user_id: str, session_id: str) -> None:
            if session_id == "voice-1":
                raise RuntimeError("adk delete failed")
            await super().delete_session(app_name=app_name, user_id=user_id, session_id=session_id)

    failing_ss = _FailingSessionService()
    await failing_ss.create_session(app_name=app_name, user_id="exp-1", session_id="exp-1")
    await failing_ss.create_session(app_name=app_name, user_id="exp-1", session_id="voice-1")

    executed_sql: list[str] = []

    class _FakeResult:
        def all(self) -> list[tuple[str]]:
            return [("exp-1",)]

    class _FakeConn:
        async def execute(self, stmt: object) -> _FakeResult:
            executed_sql.append(str(stmt))
            return _FakeResult()

    class _FakeEngine:
        @asynccontextmanager
        async def connect(self) -> AsyncIterator[_FakeConn]:
            yield _FakeConn()

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[_FakeConn]:
            yield _FakeConn()

    with pytest.raises(RuntimeError, match="adk delete failed"):
        await purge_expired_sessions(
            engine=_FakeEngine(),  # type: ignore[arg-type]
            session_service=failing_ss,
            app_name=app_name,
            now=FROZEN_NOW,
            retention_days=30,
        )
    assert not any("DELETE FROM chat_sessions" in sql for sql in executed_sql)
