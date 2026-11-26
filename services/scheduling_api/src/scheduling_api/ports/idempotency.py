"""Idempotency storage port for safe mutating API retries."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID

from riverbend_contracts import ErrorCode
from scheduling_api.domain.models import (
    IdempotencyAcquireResult,
    IdempotencyRecord,
    IdempotencyScope,
)


class IdempotencyStore(Protocol):
    """Async store managing PII-free idempotency leases and terminal replay records."""

    async def acquire(
        self,
        *,
        scope: IdempotencyScope,
        request_hash: str,
        now: datetime,
    ) -> IdempotencyAcquireResult:
        """Acquire a 10 s in_progress lease with fresh lease_token, take over, or replay."""
        ...

    async def complete(
        self,
        *,
        scope: IdempotencyScope,
        lease_token: UUID,
        appointment_id: UUID,
        replaced_appointment_id: UUID | None,
        http_status: int,
        event_type: str,
        now: datetime,
    ) -> IdempotencyRecord:
        """Mark an active lease_token completed with non-PII appointment reference metadata."""
        ...

    async def fail(
        self,
        *,
        scope: IdempotencyScope,
        lease_token: UUID,
        http_status: int,
        problem_code: ErrorCode,
        problem_detail: str,
        now: datetime,
    ) -> IdempotencyRecord:
        """Mark an active lease_token failed with deterministic 4xx problem metadata."""
        ...

    async def release_on_error(self, *, scope: IdempotencyScope, lease_token: UUID) -> None:
        """Delete an active in_progress row owned by lease_token after a 5xx/unhandled failure."""
        ...
