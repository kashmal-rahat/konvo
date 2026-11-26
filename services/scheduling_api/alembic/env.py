"""Async Alembic migration environment supporting DATABASE_URL and Cloud SQL IAM auth."""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection

from scheduling_api.adapters.persistence.engine import DatabaseConfig, create_database_engine
from scheduling_api.adapters.persistence.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _resolve_database_config() -> DatabaseConfig:
    configured = config.get_main_option("sqlalchemy.url")
    if configured:
        return DatabaseConfig(database_url=configured, statement_timeout_ms=30000)
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return DatabaseConfig(database_url=env_url, statement_timeout_ms=30000)
    return DatabaseConfig(
        cloud_sql_instance=os.environ.get("CLOUD_SQL_INSTANCE"),
        db_iam_user=os.environ.get("DB_IAM_USER"),
        db_name=os.environ.get("SCHEDULING_DB_NAME"),
        statement_timeout_ms=30000,
    )


def run_migrations_offline() -> None:
    """Run migrations in offline SQL generation mode."""
    db_cfg = _resolve_database_config()
    if not db_cfg.database_url:
        msg = "Offline migrations require sqlalchemy.url or DATABASE_URL."
        raise RuntimeError(msg)
    context.configure(
        url=db_cfg.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def _run_async_migrations() -> None:
    handle = await create_database_engine(_resolve_database_config())
    try:
        async with handle.engine.connect() as connection:
            await connection.run_sync(_do_run_migrations)
    finally:
        await handle.dispose()


def run_migrations_online() -> None:
    """Run migrations against a live PostgreSQL connection (local URL or Cloud SQL IAM)."""
    asyncio.run(_run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
