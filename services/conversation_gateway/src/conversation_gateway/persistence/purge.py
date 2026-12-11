"""30-day session retention purge logic for agent_sessions (HIPAA data minimization)."""

from __future__ import annotations

from datetime import datetime, timedelta

import structlog
from google.adk.sessions import BaseSessionService
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine

from conversation_gateway.persistence.models import ChatSessionRow, SessionLockRow, VoiceCallRow

logger = structlog.get_logger(__name__)


async def purge_expired_sessions(
    *,
    engine: AsyncEngine,
    session_service: BaseSessionService,
    app_name: str,
    now: datetime,
    retention_days: int = 30,
) -> int:
    """Delete chat sessions, ADK session history, and stale locks older than retention_days."""
    cutoff = now - timedelta(days=retention_days)

    async with engine.connect() as conn:
        result = await conn.execute(
            select(ChatSessionRow.session_id).where(ChatSessionRow.last_active_at < cutoff)
        )
        expired_ids = [str(row[0]) for row in result.all()]

    purged = 0
    for session_id in expired_ids:
        listed = await session_service.list_sessions(
            app_name=app_name,
            user_id=session_id,
        )
        for adk_session in listed.sessions:
            await session_service.delete_session(
                app_name=app_name,
                user_id=session_id,
                session_id=adk_session.id,
            )
        async with engine.begin() as conn:
            await conn.execute(delete(VoiceCallRow).where(VoiceCallRow.session_id == session_id))
            await conn.execute(
                delete(SessionLockRow).where(SessionLockRow.session_id == session_id)
            )
            await conn.execute(
                delete(ChatSessionRow).where(ChatSessionRow.session_id == session_id)
            )
        purged += 1

    # Also clean up any orphaned expired locks
    async with engine.begin() as conn:
        await conn.execute(delete(SessionLockRow).where(SessionLockRow.expires_at < cutoff))

    logger.info(
        "session_retention_purge_completed",
        purged_sessions=purged,
        retention_days=retention_days,
    )
    return purged
