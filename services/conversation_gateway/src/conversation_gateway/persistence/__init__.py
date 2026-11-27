"""Persistence adapters for conversation-gateway (agent_sessions DB, row leases, purge)."""

from conversation_gateway.persistence.engine import (
    DatabaseConfig,
    DatabaseEngineHandle,
    create_database_engine,
)
from conversation_gateway.persistence.models import Base, ChatSessionRow, SessionLockRow
from conversation_gateway.persistence.purge import purge_expired_sessions
from conversation_gateway.persistence.session_lock import (
    InMemorySessionLockStore,
    PostgresSessionLockStore,
    SessionLease,
    SessionLockStore,
    TurnInProgressError,
)
from conversation_gateway.persistence.session_store import (
    ChatSessionRecord,
    ChatSessionStore,
    InMemoryChatSessionStore,
    PostgresChatSessionStore,
)

__all__ = [
    "Base",
    "ChatSessionRecord",
    "ChatSessionRow",
    "ChatSessionStore",
    "DatabaseConfig",
    "DatabaseEngineHandle",
    "InMemoryChatSessionStore",
    "InMemorySessionLockStore",
    "PostgresChatSessionStore",
    "PostgresSessionLockStore",
    "SessionLease",
    "SessionLockRow",
    "SessionLockStore",
    "TurnInProgressError",
    "create_database_engine",
    "purge_expired_sessions",
]
