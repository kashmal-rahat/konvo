"""Persistence adapters for conversation-gateway (agent_sessions DB, row leases, purge)."""

from conversation_gateway.persistence.engine import (
    DatabaseConfig,
    DatabaseEngineHandle,
    create_database_engine,
)
from conversation_gateway.persistence.models import (
    Base,
    ChatSessionRow,
    SessionLockRow,
    VoiceCallRow,
)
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
from conversation_gateway.persistence.voice_calls import (
    InMemoryVoiceCallStore,
    PostgresVoiceCallStore,
    VoiceCallStore,
    VoiceLimitReached,
    VoiceLimits,
    VoiceLimitScope,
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
    "InMemoryVoiceCallStore",
    "PostgresChatSessionStore",
    "PostgresSessionLockStore",
    "PostgresVoiceCallStore",
    "SessionLease",
    "SessionLockRow",
    "SessionLockStore",
    "TurnInProgressError",
    "VoiceCallRow",
    "VoiceCallStore",
    "VoiceLimitReached",
    "VoiceLimitScope",
    "VoiceLimits",
    "create_database_engine",
    "purge_expired_sessions",
]
