"""Isolated async SQLAlchemy engine factory for agent_sessions (Cloud SQL IAM or local URL).

Kept in one isolated module (ADR-002) so switching to Cloud SQL Auth Proxy v2
``--auto-iam-authn`` sidecar in M10 requires editing only this file.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from google.cloud.sql.connector import (
    Connector,
    IPTypes,
    RefreshStrategy,
    create_async_connector,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    """Parameterized database connection settings for agent_sessions."""

    database_url: str | None = None
    cloud_sql_instance: str | None = None
    db_iam_user: str | None = None
    db_name: str | None = None
    statement_timeout_ms: int = 5000
    refresh_strategy: RefreshStrategy | str = RefreshStrategy.LAZY
    pool_size: int = 5
    max_overflow: int = 10
    pool_timeout: float = 30.0
    echo: bool = False


@dataclass(slots=True)
class DatabaseEngineHandle:
    """Owns the SQLAlchemy AsyncEngine and optional Cloud SQL Connector lifecycle."""

    engine: AsyncEngine
    connector: Connector | None = None
    async_creator: Callable[[], Awaitable[object]] | None = None

    async def dispose(self) -> None:
        """Cleanly dispose connection pool and close Cloud SQL connector if present."""
        await self.engine.dispose()
        if self.connector is not None:
            await self.connector.close_async()


async def create_database_engine(config: DatabaseConfig) -> DatabaseEngineHandle:
    """Build an async SQLAlchemy engine for local SESSION_DATABASE_URL or Cloud SQL IAM auth."""
    server_settings = {"statement_timeout": str(config.statement_timeout_ms)}

    if config.database_url:
        engine = create_async_engine(
            config.database_url,
            pool_size=config.pool_size,
            max_overflow=config.max_overflow,
            pool_timeout=config.pool_timeout,
            pool_pre_ping=True,
            echo=config.echo,
            connect_args={"server_settings": server_settings},
        )
        return DatabaseEngineHandle(engine=engine)

    if config.cloud_sql_instance and config.db_iam_user and config.db_name:
        instance = config.cloud_sql_instance
        iam_user = config.db_iam_user
        db_name = config.db_name
        connector = await create_async_connector(
            ip_type=IPTypes.PRIVATE,
            enable_iam_auth=True,
            refresh_strategy=config.refresh_strategy,
        )

        async def _getconn() -> object:
            return await connector.connect_async(
                instance,
                "asyncpg",
                user=iam_user,
                db=db_name,
                enable_iam_auth=True,
                ip_type=IPTypes.PRIVATE,
                server_settings=server_settings,
            )

        engine = create_async_engine(
            "postgresql+asyncpg://",
            async_creator=_getconn,
            pool_size=config.pool_size,
            max_overflow=config.max_overflow,
            pool_timeout=config.pool_timeout,
            pool_pre_ping=True,
            echo=config.echo,
        )
        return DatabaseEngineHandle(engine=engine, connector=connector, async_creator=_getconn)

    msg = (
        "Session database configuration incomplete: set SESSION_DATABASE_URL for local dev, "
        "or set CLOUD_SQL_INSTANCE, DB_IAM_USER, and SESSION_DB_NAME for Cloud SQL IAM auth."
    )
    raise ValueError(msg)
