"""SQLAlchemy 2 ORM models for conversation-gateway tables in agent_sessions."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Declarative base for gateway-owned tables in agent_sessions."""


class SessionLockRow(Base):
    """Row-based session lease lock preventing concurrent turns across Cloud Run instances."""

    __tablename__ = "session_locks"

    session_id: Mapped[str] = mapped_column(Text, primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_session_locks_expires_at", "expires_at"),)


class ChatSessionRow(Base):
    """Non-PII session lifecycle metadata (15-min sliding idle timeout, :end, 30-day purge)."""

    __tablename__ = "chat_sessions"

    session_id: Mapped[str] = mapped_column(Text, primary_key=True)
    session_ref_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("ix_chat_sessions_last_active_at", "last_active_at"),)
