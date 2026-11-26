"""CSPRNG-backed UUIDv7 IdGenerator adapter."""

from __future__ import annotations

import secrets
from datetime import datetime
from uuid import UUID

from scheduling_api.domain.normalization import UUID7_RANDOM_BYTES_LEN, generate_uuid7


class Uuid7IdGenerator:
    """Generates RFC 9562 UUIDv7 identifiers using OS CSPRNG random bytes."""

    def generate(self, now: datetime) -> UUID:
        """Return a fresh UUIDv7 anchored to now."""
        return generate_uuid7(now, secrets.token_bytes(UUID7_RANDOM_BYTES_LEN))
