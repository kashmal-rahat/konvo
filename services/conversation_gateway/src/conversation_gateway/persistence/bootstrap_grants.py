"""Run Alembic upgrade head and enforce least-privilege IAM DB grants on agent_sessions DB."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path

from sqlalchemy import text

from conversation_gateway.persistence.engine import DatabaseConfig, create_database_engine

_SAFE_PG_ROLE_RE = re.compile(r"^[a-zA-Z0-9._@-]{3,128}$")
_SAFE_PG_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")


def build_session_grant_statements(*, db_name: str, app_iam_user: str) -> list[str]:
    """Return validated SQL GRANT statements for conversation-gateway on agent_sessions."""
    if not _SAFE_PG_IDENT_RE.fullmatch(db_name):
        msg = "Invalid PostgreSQL database identifier."
        raise ValueError(msg)
    if not _SAFE_PG_ROLE_RE.fullmatch(app_iam_user):
        msg = "Invalid PostgreSQL IAM role name."
        raise ValueError(msg)
    quoted_role = f'"{app_iam_user}"'
    return [
        f'GRANT CONNECT ON DATABASE "{db_name}" TO {quoted_role}',
        # CREATE on public is needed so ADK DatabaseSessionService.prepare_tables() can create
        # its session/event tables cleanly on first boot.
        f"GRANT USAGE, CREATE ON SCHEMA public TO {quoted_role}",
        # Grant explicitly on Alembic-managed tables owned by db-migrate (not ALL TABLES, because
        # ADK-created tables like adk_internal_metadata are owned by conversation-gateway itself
        # and re-running GRANT ON ALL TABLES as cloudsqlsuperuser fails with permission denied).
        (
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE "
            f"chat_sessions, session_locks, voice_calls TO {quoted_role}"
        ),
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {quoted_role}",
    ]


async def apply_session_grants(
    *,
    db_config: DatabaseConfig,
    db_name: str,
    app_iam_user: str,
) -> None:
    """Execute the validated GRANT statements against the agent_sessions database."""
    statements = build_session_grant_statements(db_name=db_name, app_iam_user=app_iam_user)
    handle = await create_database_engine(db_config)
    try:
        async with handle.engine.begin() as conn:
            for stmt in statements:
                await conn.execute(text(stmt))
    finally:
        await handle.dispose()


def _alembic_ini_path() -> Path:
    candidates = (
        Path("/app/services/conversation_gateway/alembic.ini"),
        Path(__file__).resolve().parents[3] / "alembic.ini",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def main() -> None:
    """Run Alembic migrations then apply least-privilege IAM role grants."""
    alembic_ini = _alembic_ini_path()
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "alembic", "-c", str(alembic_ini), "upgrade", "head"],
        check=True,
    )
    app_iam_user = os.environ.get("APP_DB_IAM_USER", "").strip()
    if not app_iam_user:
        is_local = (
            os.environ.get("APP_ENV", "production").strip().lower() == "local"
            and not os.environ.get("K_SERVICE", "").strip()
            and not os.environ.get("CLOUD_RUN_JOB", "").strip()
        )
        if is_local:
            return
        print(
            "ERROR: APP_DB_IAM_USER must be set outside APP_ENV=local or on Cloud Run.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    db_name = os.environ.get("SESSION_DB_NAME", "agent_sessions").strip()
    db_config = DatabaseConfig(
        database_url=os.environ.get("SESSION_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or None,
        cloud_sql_instance=os.environ.get("CLOUD_SQL_INSTANCE") or None,
        db_iam_user=os.environ.get("DB_IAM_USER") or None,
        db_name=db_name,
        statement_timeout_ms=30_000,
    )
    asyncio.run(
        apply_session_grants(
            db_config=db_config,
            db_name=db_name,
            app_iam_user=app_iam_user,
        )
    )


if __name__ == "__main__":  # pragma: no cover
    main()
