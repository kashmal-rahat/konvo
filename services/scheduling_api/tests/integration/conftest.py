"""Testcontainers PostgreSQL 17 fixtures for Layer 3 persistence integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from testcontainers.community.postgres import PostgresContainer

from scheduling_api.adapters.persistence.engine import DatabaseConfig, create_database_engine

SERVICE_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = SERVICE_ROOT / "alembic.ini"
ALEMBIC_DIR = SERVICE_ROOT / "alembic"
# Pinned Postgres 17 image matching docker-compose.yml
POSTGRES_17_IMAGE = (
    "postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73"
)


def make_alembic_config(database_url: str) -> Config:
    """Build an Alembic Config targeting the given async PostgreSQL URL."""
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """Start a real PostgreSQL 17 container via Testcontainers for the test session."""
    with PostgresContainer(POSTGRES_17_IMAGE) as container:
        url = container.get_connection_url(driver="asyncpg")
        command.upgrade(make_alembic_config(url), "head")
        yield url


@pytest.fixture(scope="session")
def alembic_config(postgres_url: str) -> Config:
    """Return an Alembic Config targeting the session PostgreSQL 17 database."""
    return make_alembic_config(postgres_url)


@pytest_asyncio.fixture
async def db_engine(postgres_url: str) -> AsyncIterator[AsyncEngine]:
    """Create a fresh AsyncEngine per test and clean mutable tables between tests."""
    handle = await create_database_engine(
        DatabaseConfig(database_url=postgres_url, statement_timeout_ms=5000)
    )
    async with handle.engine.begin() as conn:
        await conn.execute(
            text(
                "ALTER TABLE appointment_events DISABLE TRIGGER trg_appointment_events_no_truncate"
            )
        )
        try:
            await conn.execute(
                text(
                    "TRUNCATE TABLE "
                    "appointment_events, idempotency_keys, verification_attempts, "
                    "handoff_requests, appointments "
                    "RESTART IDENTITY CASCADE"
                )
            )
        finally:
            await conn.execute(
                text(
                    "ALTER TABLE appointment_events "
                    "ENABLE TRIGGER trg_appointment_events_no_truncate"
                )
            )
    try:
        yield handle.engine
    finally:
        await handle.dispose()


@pytest.fixture
def session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Return an async_sessionmaker bound to the test Postgres 17 engine."""
    return async_sessionmaker(db_engine, expire_on_commit=False)
