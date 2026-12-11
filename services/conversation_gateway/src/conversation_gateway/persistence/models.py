"""SQLAlchemy 2 ORM models for conversation-gateway tables in agent_sessions."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, Text, func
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


class VoiceCallRow(Base):
    """Non-PII voice call usage and reservation ledger (no audio, text, or identity)."""

    __tablename__ = "voice_calls"

    call_id: Mapped[str] = mapped_column(Text, primary_key=True)
    session_id: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    reserved_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    used_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        CheckConstraint("reserved_seconds > 0", name="ck_voice_calls_reserved_seconds_positive"),
        Index("ix_voice_calls_session_id", "session_id"),
        Index("ix_voice_calls_started_at", "started_at"),
    )
