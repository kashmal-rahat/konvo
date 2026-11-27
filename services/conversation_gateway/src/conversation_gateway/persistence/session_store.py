"""Server-side chat session lifecycle store (15-min sliding idle timeout & :end invalidation)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from conversation_gateway.persistence.models import ChatSessionRow


@dataclass(frozen=True, slots=True)
class ChatSessionRecord:
    """Non-PII metadata for one anonymous browser chat session."""

    session_id: str
    session_ref_hash: str
    created_at: datetime
    last_active_at: datetime
    ended_at: datetime | None = None

    def is_active(self, *, now: datetime, idle_timeout_seconds: int) -> bool:
        """Return True iff session was not ended and has not exceeded the sliding idle timeout."""
        if self.ended_at is not None:
            return False
        return (now - self.last_active_at) < timedelta(seconds=idle_timeout_seconds)


class ChatSessionStore(Protocol):
    """Protocol storing non-PII session lifecycle timestamps for HIPAA automatic logoff."""

    async def create(
        self,
        *,
        session_id: str,
        session_ref_hash: str,
        now: datetime,
    ) -> ChatSessionRecord:
        """Persist a newly created active session."""
        ...

    async def get(self, session_id: str) -> ChatSessionRecord | None:
        """Fetch session metadata by session_id, or None."""
        ...

    async def touch(self, session_id: str, *, now: datetime) -> None:
        """Slide the server-side last_active_at timestamp for an active session."""
        ...

    async def end(self, session_id: str, *, now: datetime) -> None:
        """Immediately invalidate a session on End chat."""
        ...


class PostgresChatSessionStore:
    """PostgreSQL-backed ChatSessionStore in agent_sessions."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._session_factory = async_sessionmaker(
            engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def create(
        self,
        *,
        session_id: str,
        session_ref_hash: str,
        now: datetime,
    ) -> ChatSessionRecord:
        row = ChatSessionRow(
            session_id=session_id,
            session_ref_hash=session_ref_hash,
            created_at=now,
            last_active_at=now,
            ended_at=None,
        )
        async with self._session_factory() as db:
            db.add(row)
            await db.commit()
        return ChatSessionRecord(
            session_id=session_id,
            session_ref_hash=session_ref_hash,
            created_at=now,
            last_active_at=now,
            ended_at=None,
        )

    async def get(self, session_id: str) -> ChatSessionRecord | None:
        async with self._session_factory() as db:
            row = await db.scalar(
                select(ChatSessionRow).where(ChatSessionRow.session_id == session_id)
            )
        if row is None:
            return None
        return ChatSessionRecord(
            session_id=row.session_id,
            session_ref_hash=row.session_ref_hash,
            created_at=row.created_at,
            last_active_at=row.last_active_at,
            ended_at=row.ended_at,
        )

    async def touch(self, session_id: str, *, now: datetime) -> None:
        async with self._session_factory() as db:
            await db.execute(
                update(ChatSessionRow)
                .where(
                    ChatSessionRow.session_id == session_id,
                    ChatSessionRow.ended_at.is_(None),
                )
                .values(last_active_at=now)
            )
            await db.commit()

    async def end(self, session_id: str, *, now: datetime) -> None:
        async with self._session_factory() as db:
            await db.execute(
                update(ChatSessionRow)
                .where(
                    ChatSessionRow.session_id == session_id,
                    ChatSessionRow.ended_at.is_(None),
                )
                .values(ended_at=now)
            )
            await db.commit()


class InMemoryChatSessionStore:
    """In-memory ChatSessionStore for unit and component tests."""

    def __init__(self) -> None:
        self._records: dict[str, ChatSessionRecord] = {}

    async def create(
        self,
        *,
        session_id: str,
        session_ref_hash: str,
        now: datetime,
    ) -> ChatSessionRecord:
        record = ChatSessionRecord(
            session_id=session_id,
            session_ref_hash=session_ref_hash,
            created_at=now,
            last_active_at=now,
            ended_at=None,
        )
        self._records[session_id] = record
        return record

    async def get(self, session_id: str) -> ChatSessionRecord | None:
        return self._records.get(session_id)

    async def touch(self, session_id: str, *, now: datetime) -> None:
        existing = self._records.get(session_id)
        if existing is not None and existing.ended_at is None:
            self._records[session_id] = ChatSessionRecord(
                session_id=existing.session_id,
                session_ref_hash=existing.session_ref_hash,
                created_at=existing.created_at,
                last_active_at=now,
                ended_at=None,
            )

    async def end(self, session_id: str, *, now: datetime) -> None:
        existing = self._records.get(session_id)
        if existing is not None and existing.ended_at is None:
            self._records[session_id] = ChatSessionRecord(
                session_id=existing.session_id,
                session_ref_hash=existing.session_ref_hash,
                created_at=existing.created_at,
                last_active_at=existing.last_active_at,
                ended_at=now,
            )
