"""Shared fixtures for Layer 2 scheduling-api HTTP component tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from scheduling_api.adapters.catalog.seed_catalog import SeedFileClinicCatalog
from scheduling_api.adapters.clock import FixedClock
from scheduling_api.adapters.code_generator import CrockfordCodeGenerator
from scheduling_api.adapters.http.app import create_app
from scheduling_api.adapters.http.dependencies import AppContainer, build_in_memory_container
from scheduling_api.adapters.persistence.in_memory import (
    InMemoryAppointmentRepository,
    InMemoryIdempotencyStore,
    InMemoryVerificationLockoutStore,
)
from scheduling_api.config import SchedulingApiSettings
from scheduling_api.domain.hashing import DomainSeparatedHasher
from scheduling_api.domain.tokens import AppointmentTokenSigner, SlotTokenSigner

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")

TEST_SLOT_KEY = "component-test-slot-hmac-key-32bytes!!"
TEST_APPT_KEY = "component-test-appt-hmac-key-32bytes!!"
TEST_HASH_KEY = "component-test-hash-hmac-key-32bytes!!"


@dataclass
class ComponentHarness:
    """Bundled app, HTTP client, and backing in-memory adapters for component tests."""

    app: FastAPI
    container: AppContainer
    clock: FixedClock
    repo: InMemoryAppointmentRepository
    idempotency_store: InMemoryIdempotencyStore
    lockout_store: InMemoryVerificationLockoutStore
    hasher: DomainSeparatedHasher
    slot_signer: SlotTokenSigner
    appointment_signer: AppointmentTokenSigner
    catalog: SeedFileClinicCatalog
    client: httpx.AsyncClient


class FakeIdTokenVerifier:
    """Deterministic IdTokenVerifier for testing trusted gateway SA OIDC authentication."""

    def __init__(self, claims_by_token: dict[str, dict[str, Any]]) -> None:
        self._claims = dict(claims_by_token)

    async def verify(self, token: str) -> dict[str, Any]:
        if token not in self._claims:
            raise ValueError("Invalid OIDC ID token.")
        return self._claims[token]


def make_local_settings(
    *,
    trust_local_gateway_headers: bool = True,
    clinic_clock_override: str | None = None,
) -> SchedulingApiSettings:
    """Build deterministic local SchedulingApiSettings for tests (no real secrets)."""
    return SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr(TEST_SLOT_KEY),
        appointment_token_hmac_key=SecretStr(TEST_APPT_KEY),
        hash_hmac_key=SecretStr(TEST_HASH_KEY),
        trust_local_gateway_headers=trust_local_gateway_headers,
        clinic_clock_override=clinic_clock_override,
        otel_exporter="none",
    )


@pytest.fixture
async def harness() -> AsyncIterator[ComponentHarness]:
    """Provide an isolated FastAPI app + AsyncClient wired with in-memory stores."""
    clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))
    settings = make_local_settings()
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        code_generator=CrockfordCodeGenerator(),
    )
    app = create_app(settings=settings, container=container)

    assert isinstance(container.repo, InMemoryAppointmentRepository)
    assert isinstance(container.idempotency_store, InMemoryIdempotencyStore)
    assert isinstance(container.lockout_store, InMemoryVerificationLockoutStore)
    assert isinstance(container.catalog, SeedFileClinicCatalog)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    default_session_hash = container.hasher.hash_session_ref("default-component-session")
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-Session-Ref-Hash": default_session_hash},
    ) as client:
        yield ComponentHarness(
            app=app,
            container=container,
            clock=clock,
            repo=container.repo,
            idempotency_store=container.idempotency_store,
            lockout_store=container.lockout_store,
            hasher=container.hasher,
            slot_signer=container.slot_signer,
            appointment_signer=container.appointment_signer,
            catalog=container.catalog,
            client=client,
        )
