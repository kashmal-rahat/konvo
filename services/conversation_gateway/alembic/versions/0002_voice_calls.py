"""Add voice_calls table for voice call reservation, heartbeat, and daily usage limits."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_voice_calls"
down_revision: str | None = "0001_initial_gateway_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the non-PII voice_calls usage ledger table and indexes."""
    op.create_table(
        "voice_calls",
        sa.Column("call_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("reserved_seconds", sa.Integer(), nullable=False),
        sa.Column("used_seconds", sa.Integer(), nullable=True),
        sa.CheckConstraint("reserved_seconds > 0", name="ck_voice_calls_reserved_seconds_positive"),
        sa.PrimaryKeyConstraint("call_id"),
    )
    op.create_index("ix_voice_calls_session_id", "voice_calls", ["session_id"], unique=False)
    op.create_index("ix_voice_calls_started_at", "voice_calls", ["started_at"], unique=False)


def downgrade() -> None:
    """Drop the voice_calls table and indexes."""
    op.drop_index("ix_voice_calls_started_at", table_name="voice_calls")
    op.drop_index("ix_voice_calls_session_id", table_name="voice_calls")
    op.drop_table("voice_calls")
