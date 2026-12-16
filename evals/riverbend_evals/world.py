"""A fresh, isolated scheduling world per eval run: in-process scheduling-api, seeds, snapshots.

Every run gets its own in-memory repository, idempotency store, lockout store and frozen clock,
so bookings, lockout counters and idempotency keys can never leak between cases or runs.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from pydantic import SecretStr

from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_contracts import AppointmentTypeId
from riverbend_evals.cases import SeedAppointment
from scheduling_api.adapters.clock import FixedClock
from scheduling_api.adapters.code_generator import CrockfordCodeGenerator
from scheduling_api.adapters.http.app import create_app
from scheduling_api.adapters.http.dependencies import AppContainer, build_in_memory_container
from scheduling_api.adapters.persistence.in_memory import InMemoryAppointmentRepository
from scheduling_api.config import SchedulingApiSettings

DENVER = ZoneInfo("America/Denver")
# Frozen clinic clock for every eval run (docs/history/PLAN.md §9): Tuesday 2026-12-01 09:00 MST.
FROZEN_NOW = datetime(2026, 12, 1, 9, 0, tzinfo=DENVER)
API_BASE_URL = "http://scheduling-api.eval"
EVAL_HASH_KEY = "eval-hash-hmac-key-32-bytes-minimum!!"
_SESSION_REF = "eval-session"
_CLIENT_IP_PREFIX = "198.51.100.0/24"


class _SeededCodeGenerator:
    """Hands out the seed appointments' fixed codes first, then random Crockford codes."""

    def __init__(self, codes: list[str]) -> None:
        self._codes: Iterator[str] = iter(codes)
        self._fallback = CrockfordCodeGenerator()

    def generate(self) -> str:
        return next(self._codes, None) or self._fallback.generate()


@dataclass(frozen=True)
class AppointmentRow:
    """A PII-light copy of one stored appointment, for outcome checks."""

    id: UUID
    code: str
    type_id: str
    starts_at: datetime
    status: str
    version: int
    patient_name_key: str
    patient_dob: date


@dataclass
class World:
    """One run's scheduling-api, its HTTP client for the agent, and the seed index."""

    container: AppContainer
    http: httpx.AsyncClient
    api_client: SchedulingApiClient
    session_ref_hash: str
    client_ip_hash: str
    seed_ids: dict[str, UUID]

    @property
    def repo(self) -> InMemoryAppointmentRepository:
        repo = self.container.repo
        if not isinstance(repo, InMemoryAppointmentRepository):
            msg = "Eval worlds always use the in-memory repository."
            raise TypeError(msg)
        return repo

    def snapshot(self) -> dict[UUID, AppointmentRow]:
        """Return every stored appointment (all statuses) as plain rows."""
        return {
            appt.id: AppointmentRow(
                id=appt.id,
                code=appt.confirmation_code,
                type_id=appt.type_id.value,
                starts_at=appt.starts_at,
                status=appt.status.value,
                version=appt.version,
                patient_name_key=appt.patient_name_key,
                patient_dob=appt.patient_dob,
            )
            for appt in self.repo._appointments.values()
        }

    async def aclose(self) -> None:
        await self.api_client.aclose()
        await self.http.aclose()


async def build_world(seeds: list[SeedAppointment]) -> World:
    """Create a fresh scheduling-api and create the seed appointments through its HTTP API."""
    clock = FixedClock(FROZEN_NOW)
    settings = SchedulingApiSettings(
        app_env="local",
        slot_token_hmac_key=SecretStr("eval-slot-hmac-key-32-bytes-minimum!!"),
        appointment_token_hmac_key=SecretStr("eval-appt-hmac-key-32-bytes-minimum!!"),
        hash_hmac_key=SecretStr(EVAL_HASH_KEY),
        trust_local_gateway_headers=True,
        otel_exporter="none",
    )
    container = build_in_memory_container(
        settings=settings,
        clock=clock,
        code_generator=_SeededCodeGenerator([s.code for s in seeds]),
    )
    app = create_app(settings=settings, container=container)
    session_ref_hash = container.hasher.hash_session_ref(_SESSION_REF)
    client_ip_hash = container.hasher.hash_client_ip_prefix(_CLIENT_IP_PREFIX)
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url=API_BASE_URL,
        headers={"X-Session-Ref-Hash": session_ref_hash, "X-Client-Ip-Hash": client_ip_hash},
    )
    api_client = SchedulingApiClient(
        base_url=API_BASE_URL,
        id_token_provider=NoopIdTokenProvider(),
        http_client=http,
        read_max_retries=0,
        mutation_max_retries=0,
    )
    world = World(
        container=container,
        http=http,
        api_client=api_client,
        session_ref_hash=session_ref_hash,
        client_ip_hash=client_ip_hash,
        seed_ids={},
    )
    counter = itertools.count()
    for seed in seeds:
        world.seed_ids[seed.key] = await _create_seed(world, seed, next(counter))
    return world


async def _create_seed(world: World, seed: SeedAppointment, index: int) -> UUID:
    starts_at = datetime.combine(seed.day, seed.start, tzinfo=DENVER)
    slot_id = world.container.slot_signer.sign(
        type_id=AppointmentTypeId(seed.type_id),
        starts_at=starts_at.astimezone(UTC),
        now=FROZEN_NOW.astimezone(UTC),
    )
    booked = await world.http.post(
        "/v1/appointments",
        headers={"Idempotency-Key": f"seed-{index}"},
        json={
            "slot_id": slot_id,
            "patient": {"name": seed.patient_name, "dob": seed.patient_dob.isoformat()},
        },
    )
    if booked.status_code != 201:
        msg = f"Seed {seed.key!r} could not be booked: {booked.status_code} {booked.text}"
        raise RuntimeError(msg)
    body = booked.json()
    appt_id = UUID(body["appointment"]["id"])
    if body["appointment"]["confirmation_code"] != seed.code:
        msg = f"Seed {seed.key!r} got code {body['appointment']['confirmation_code']}"
        raise RuntimeError(msg)
    if seed.status != "booked":
        action = "confirm" if seed.status == "confirmed" else "cancel"
        changed = await world.http.post(
            f"/v1/appointments/{appt_id}:{action}",
            headers={
                "X-Appointment-Token": body["verification_token"],
                "If-Match": '"1"',
                "Idempotency-Key": f"seed-{index}-{action}",
            },
        )
        if changed.status_code != 200:
            msg = f"Seed {seed.key!r} could not be set to {seed.status}: {changed.text}"
            raise RuntimeError(msg)
    return appt_id


def clinic_time(day: date, at: time) -> datetime:
    """A clinic-local aware datetime."""
    return datetime.combine(day, at, tzinfo=DENVER)
