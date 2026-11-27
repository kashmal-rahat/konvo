"""Initial agent_sessions gateway tables: session_locks and chat_sessions."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_gateway_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create session_locks (row lease) and chat_sessions (idle timeout & retention) tables."""
    op.create_table(
        "session_locks",
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_index("ix_session_locks_expires_at", "session_locks", ["expires_at"], unique=False)

    op.create_table(
        "chat_sessions",
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("session_ref_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_active_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_index(
        "ix_chat_sessions_last_active_at", "chat_sessions", ["last_active_at"], unique=False
    )


def downgrade() -> None:
    """Drop gateway tables from agent_sessions."""
    op.drop_index("ix_chat_sessions_last_active_at", table_name="chat_sessions")
    op.drop_table("chat_sessions")
    op.drop_index("ix_session_locks_expires_at", table_name="session_locks")
    op.drop_table("session_locks")
