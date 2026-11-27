"""Shared fixtures for riverbend_agent unit tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from pydantic import SecretStr

from riverbend_agent.clock import FixedClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.pending import PendingActionSealer

BASE_URL = "http://scheduling-api.test"
TEST_HMAC_KEY = "unit-test-hash-hmac-key-32-bytes-minimum!!"
APPT_ID_1 = UUID("01930000-0000-7000-8000-000000000101")
APPT_ID_2 = UUID("01930000-0000-7000-8000-000000000202")
FROZEN_NOW = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)  # 2026-12-01 09:00 MST


class FakeContext:
    """Minimal stand-in matching ADK ToolContext / ReadonlyContext `.state` access."""

    def __init__(self, initial_state: dict[str, Any] | None = None) -> None:
        self.state: dict[str, Any] = dict(initial_state) if initial_state is not None else {}


@pytest.fixture
def frozen_clock() -> FixedClock:
    """Provide a deterministic clock frozen at 2026-12-01 09:00 MST."""
    return FixedClock(FROZEN_NOW)


@pytest.fixture
def local_settings() -> AgentSettings:
    """Provide explicit local AgentSettings for unit tests."""
    return AgentSettings(
        app_env="local",
        agent_model="gemini-4-hydrogen",
        agent_fallback_model="gemini-3.8-flash",
        thinking_level="LOW",
        scheduling_api_url=BASE_URL,
        hash_hmac_key=SecretStr(TEST_HMAC_KEY),
        tool_timeout_seconds=3.0,
        commit_grace_timeout_seconds=0.05,
        commit_reconcile_poll_seconds=0.02,
        read_max_retries=2,
        mutation_max_retries=1,
    )


@pytest.fixture
def sealer() -> PendingActionSealer:
    """Provide a deterministic PendingActionSealer for tests."""
    return PendingActionSealer(TEST_HMAC_KEY)


@pytest.fixture
def fake_ctx() -> FakeContext:
    """Provide an empty mutable ADK-like ToolContext."""
    return FakeContext()


def make_slot_payload(
    *,
    slot_id: str = "slot-signed-1",
    type_id: str = "follow-up",
    starts_at: str = "2026-12-03T10:00:00-07:00",
    ends_at: str = "2026-12-03T10:30:00-07:00",
    duration_minutes: int = 30,
    display_label: str = "Thu Dec 3, 2026, 10:00 AM MST",
) -> dict[str, Any]:
    """Build a valid AppointmentSlot JSON payload."""
    return {
        "slot_id": slot_id,
        "type_id": type_id,
        "starts_at": starts_at,
        "ends_at": ends_at,
        "duration_minutes": duration_minutes,
        "display_label": display_label,
    }


def make_appointment_payload(
    *,
    appointment_id: UUID = APPT_ID_1,
    confirmation_code: str = "7KQ4M2XD",
    type_id: str = "follow-up",
    type_name: str = "Follow-up Visit",
    duration_minutes: int = 30,
    starts_at: str = "2026-12-03T10:00:00-07:00",
    ends_at: str = "2026-12-03T10:30:00-07:00",
    status: str = "booked",
    is_past: bool = False,
    version: int = 1,
) -> dict[str, Any]:
    """Build a valid AppointmentSummary JSON payload."""
    return {
        "id": str(appointment_id),
        "confirmation_code": confirmation_code,
        "type_id": type_id,
        "type_name": type_name,
        "duration_minutes": duration_minutes,
        "starts_at": starts_at,
        "ends_at": ends_at,
        "status": status,
        "is_past": is_past,
        "version": version,
    }


def make_token_expiry(now: datetime = FROZEN_NOW, minutes: int = 15) -> str:
    """Return an ISO-8601 UTC timestamp offset from now."""
    return (now + timedelta(minutes=minutes)).isoformat()
