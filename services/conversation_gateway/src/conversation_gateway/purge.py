"""Cloud Run Job / CLI entry point for 30-day session retention purge."""

from __future__ import annotations

import asyncio
import json
import sys

from google.adk.sessions import DatabaseSessionService
from pydantic import ValidationError

from conversation_gateway.config import GatewaySettings
from conversation_gateway.observability.logging import configure_logging
from conversation_gateway.persistence.engine import DatabaseConfig, create_database_engine
from conversation_gateway.persistence.purge import purge_expired_sessions
from riverbend_agent.clock import SystemClock


async def run_purge_job(settings: GatewaySettings) -> int:
    """Connect to agent_sessions and purge sessions older than session_retention_days."""
    configure_logging(
        log_level=settings.log_level,
        service_name=settings.service_name,
        release=settings.release,
    )
    db_handle = await create_database_engine(
        DatabaseConfig(
            database_url=settings.effective_session_database_url,
            cloud_sql_instance=settings.cloud_sql_instance,
            db_iam_user=settings.db_iam_user,
            db_name=settings.session_db_name,
            statement_timeout_ms=30_000,
        )
    )
    try:
        session_service = DatabaseSessionService(db_engine=db_handle.engine)
        await session_service.prepare_tables()
        return await purge_expired_sessions(
            engine=db_handle.engine,
            session_service=session_service,
            app_name=settings.adk_app_name,
            now=SystemClock().now(),
            retention_days=settings.session_retention_days,
        )
    finally:
        await db_handle.dispose()


def main() -> None:
    """Execute the 30-day session retention purge job."""
    try:
        settings = GatewaySettings()
    except ValidationError as exc:
        errors = exc.errors()
        fields = [
            ".".join(str(loc) for loc in err.get("loc", ())) for err in errors if err.get("loc")
        ]
        payload: dict[str, object] = {
            "level": "error",
            "event": "purge_configuration_invalid",
            "service": "conversation-gateway",
            "error_type": type(exc).__name__,
            "fields": fields,
        }
        model_messages = [str(err.get("msg", "")) for err in errors if not err.get("loc")]
        if model_messages:
            payload["messages"] = model_messages
        sys.stderr.write(json.dumps(payload, ensure_ascii=True) + "\n")
        raise SystemExit(1) from None
    asyncio.run(run_purge_job(settings))


if __name__ == "__main__":  # pragma: no cover
    main()
