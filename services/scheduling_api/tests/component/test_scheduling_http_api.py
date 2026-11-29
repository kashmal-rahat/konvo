"""Layer 2 HTTP component tests covering every /v1 endpoint, rule, ETag, and idempotency case."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr

from riverbend_contracts import (
    PROBLEM_JSON_MEDIA_TYPE,
    AppointmentStatus,
    AppointmentTypeId,
    ErrorCode,
    HandoffStatus,
    InsuranceStatus,
)
from scheduling_api.adapters.clock import FixedClock
from scheduling_api.adapters.http.app import create_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.adapters.persistence.in_memory import (
    InMemoryAppointmentRepository,
    InMemoryIdempotencyStore,
    InMemoryVerificationLockoutStore,
)
from scheduling_api.config import SchedulingApiSettings
from scheduling_api.domain.hashing import DomainSeparatedHasher
from scheduling_api.domain.models import Appointment, IdempotencyCompletion, IdempotencyScope
from scheduling_api.domain.tokens import AppointmentTokenSigner, SlotTokenSigner
from scheduling_api.ports.code_generator import CodeGenerator

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
DENVER = ZoneInfo("America/Denver")


class HarnessProtocol(Protocol):
    """Typed protocol matching conftest.ComponentHarness without cross-importing conftest."""

    clock: FixedClock
    repo: InMemoryAppointmentRepository
    idempotency_store: InMemoryIdempotencyStore
    lockout_store: InMemoryVerificationLockoutStore
    hasher: DomainSeparatedHasher
    slot_signer: SlotTokenSigner
    appointment_signer: AppointmentTokenSigner
    client: httpx.AsyncClient


def _local_settings(*, trust_local_gateway_headers: bool = True) -> SchedulingApiSettings:
    return SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr("component-test-slot-hmac-key-32bytes!!"),
        appointment_token_hmac_key=SecretStr("component-test-appt-hmac-key-32bytes!!"),
        hash_hmac_key=SecretStr("component-test-hash-hmac-key-32bytes!!"),
        trust_local_gateway_headers=trust_local_gateway_headers,
        otel_exporter="none",
    )


def _assert_problem(
    response: httpx.Response,
    *,
    status: int,
    code: ErrorCode,
) -> dict[str, Any]:
    assert response.status_code == status
    assert response.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
    body: dict[str, Any] = response.json()
    assert body["status"] == status
    assert body["code"] == code.value
    assert body["type"] == f"/problems/{code.value}"
    assert body["title"]
    assert body["detail"]
    return body


@pytest.mark.unit
async def test_health_live_and_ready_probes(harness: HarnessProtocol) -> None:
    """Health and readiness probes return 200 ok when healthy and 503 when unhealthy."""
    h = await harness.client.get("/health/live")
    assert h.status_code == 200
    assert h.json() == {"status": "ok", "service": "scheduling-api"}

    r = await harness.client.get("/health/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": "scheduling-api"}

    # Cloud Run reserves *z paths; old /healthz and /readyz routes must not be exposed
    assert (await harness.client.get("/healthz")).status_code == 404
    assert (await harness.client.get("/readyz")).status_code == 404

    # Simulate unhealthy dependency check
    async def _unhealthy() -> bool:
        return False

    settings = _local_settings()
    unhealthy_container = build_in_memory_container(
        settings=settings,
        clock=harness.clock,
        health_check=_unhealthy,
    )
    unhealthy_app = create_app(settings=settings, container=unhealthy_container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=unhealthy_app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/health/ready")
        _assert_problem(resp, status=503, code=ErrorCode.SERVICE_UNAVAILABLE)


@pytest.mark.unit
async def test_catalog_insurance_clinic_info_and_handoffs(harness: HarnessProtocol) -> None:
    """Catalog, insurance matching, clinic info, and handoff endpoints follow seed truth."""
    # Appointment types (snake_case serialization)
    types_resp = await harness.client.get("/v1/appointment-types")
    assert types_resp.status_code == 200
    assert types_resp.headers["x-content-type-options"] == "nosniff"
    assert types_resp.headers["cache-control"] == "no-store"
    types_data = types_resp.json()
    assert len(types_data) == 4
    assert {item["id"]: item["duration_minutes"] for item in types_data} == {
        "new-patient": 60,
        "follow-up": 30,
        "annual-physical": 45,
        "lab-work": 15,
    }

    # Clinic info (pure snake_case, seed facts intact)
    info_resp = await harness.client.get("/v1/clinic-info")
    assert info_resp.status_code == 200
    info = info_resp.json()
    assert info["hospital"]["name"] == "Riverbend General Hospital"
    assert info["hospital"]["time_zone"] == "America/Denver"
    assert info["hospital"]["phone"] == "(303) 555-0142"
    assert info["hospital"]["address"]["postal_code"] == "80000"
    assert "2026-12-25" in info["office_hours"]["closed_dates"]
    assert "2027-01-01" in info["office_hours"]["closed_dates"]
    assert len(info["faq"]) == 3

    # Insurance: accepted, ambiguous (never guessing), not_accepted, invalid
    acc = await harness.client.get("/v1/insurance", params={"plan": "Anthem BCBS"})
    assert acc.status_code == 200
    assert acc.json()["status"] == InsuranceStatus.ACCEPTED.value
    assert acc.json()["matched_plan"] == "Anthem Blue Cross Blue Shield"

    for ambiguous_q in ("BCBS", "Blue Cross", "Medicaid", "Medicare Advantage", "Aetna PPO"):
        amb = await harness.client.get("/v1/insurance", params={"plan": ambiguous_q})
        assert amb.status_code == 200
        assert amb.json()["status"] == InsuranceStatus.AMBIGUOUS.value
        assert amb.json()["matched_plan"] is None
        assert len(amb.json()["candidates"]) >= 1

    not_acc = await harness.client.get("/v1/insurance", params={"plan": "Kaiser"})
    assert not_acc.status_code == 200
    assert not_acc.json()["status"] == InsuranceStatus.NOT_ACCEPTED.value

    bad_ins = await harness.client.get("/v1/insurance", params={"plan": "   "})
    _assert_problem(bad_ins, status=422, code=ErrorCode.VALIDATION_ERROR)

    # Handoffs
    handoff_resp = await harness.client.post(
        "/v1/handoffs",
        json={"reason": "Billing coverage question", "conversation_ref": "sess-hash-1"},
    )
    assert handoff_resp.status_code == 201
    handoff = handoff_resp.json()
    assert handoff["status"] == HandoffStatus.RECORDED.value
    assert handoff["clinic_phone"] == "(303) 555-0142"
    assert "Thursday: 08:00-19:00" in handoff["office_hours_summary"]

    bad_handoff = await harness.client.post(
        "/v1/handoffs",
        json={"reason": "Billing", "extra_field": "nope"},
    )
    _assert_problem(bad_handoff, status=422, code=ErrorCode.VALIDATION_ERROR)


@pytest.mark.unit
async def test_availability_pagination_filters_and_scoped_token_rules(
    harness: HarnessProtocol,
) -> None:
    """GET /v1/availability enforces date caps, cursor binding, and scoped token checks."""
    # Standard availability with pagination
    p1 = await harness.client.get(
        "/v1/availability",
        params={
            "type": "follow-up",
            "from": "2026-12-02",
            "to": "2026-12-03",
            "time_from": "09:00",
            "time_to": "12:00",
            "limit": "4",
        },
    )
    assert p1.status_code == 200
    body1 = p1.json()
    assert body1["type_id"] == "follow-up"
    assert body1["time_zone"] == "America/Denver"
    assert len(body1["days"]) == 2
    assert len(body1["slots"]) == 4
    assert body1["next_cursor"] is not None
    # Slots carry Denver offset (-07:00 in December)
    assert body1["slots"][0]["starts_at"].endswith("-07:00")

    # Follow cursor to page 2
    p2 = await harness.client.get(
        "/v1/availability",
        params={
            "type": "follow-up",
            "from": "2026-12-02",
            "to": "2026-12-03",
            "time_from": "09:00",
            "time_to": "12:00",
            "limit": "4",
            "cursor": body1["next_cursor"],
        },
    )
    assert p2.status_code == 200
    assert {s["starts_at"] for s in body1["slots"]}.isdisjoint(
        {s["starts_at"] for s in p2.json()["slots"]}
    )

    # Cursor reused with different query -> 422
    bad_cursor = await harness.client.get(
        "/v1/availability",
        params={
            "type": "lab-work",
            "from": "2026-12-02",
            "to": "2026-12-03",
            "limit": "4",
            "cursor": body1["next_cursor"],
        },
    )
    _assert_problem(bad_cursor, status=422, code=ErrorCode.VALIDATION_ERROR)

    # Date range errors -> 422 invalid_date_range
    inverted = await harness.client.get(
        "/v1/availability",
        params={"type": "follow-up", "from": "2026-12-10", "to": "2026-12-02"},
    )
    _assert_problem(inverted, status=422, code=ErrorCode.INVALID_DATE_RANGE)

    too_wide = await harness.client.get(
        "/v1/availability",
        params={"type": "follow-up", "from": "2026-12-02", "to": "2027-01-15"},
    )
    _assert_problem(too_wide, status=422, code=ErrorCode.INVALID_DATE_RANGE)

    # Extreme boundary dates and dates before today must return 422 (never 500 OverflowError)
    for bad_from, bad_to in (
        ("0001-01-01", "2000-01-01"),
        ("9999-12-31", "9999-12-31"),
        ("0001-01-01", "0001-01-01"),
        ("2026-11-30", "2026-12-01"),
    ):
        extreme = await harness.client.get(
            "/v1/availability",
            params={"type": "lab-work", "from": bad_from, "to": bad_to},
        )
        _assert_problem(extreme, status=422, code=ErrorCode.INVALID_DATE_RANGE)

    # Scoped availability without X-Appointment-Token -> 403 verification_failed
    some_id = "01930000-0000-7000-8000-000000000555"
    no_tok = await harness.client.get(
        "/v1/availability",
        params={
            "type": "follow-up",
            "from": "2026-12-02",
            "to": "2026-12-02",
            "for_appointment_id": some_id,
        },
    )
    _assert_problem(no_tok, status=403, code=ErrorCode.VERIFICATION_FAILED)


@pytest.mark.unit
async def test_full_appointment_lifecycle_and_business_rules(
    harness: HarnessProtocol,
) -> None:
    """Book, Get, Search, Confirm, Reschedule (same-type), Replace (type-change), Cancel."""
    # 1. Fetch availability
    avail_resp = await harness.client.get(
        "/v1/availability",
        params={
            "type": "follow-up",
            "from": "2026-12-02",
            "to": "2026-12-02",
            "time_from": "09:00",
            "time_to": "10:00",
            "limit": "20",
        },
    )
    assert avail_resp.status_code == 200
    slots = avail_resp.json()["slots"]
    slot_0900 = next(s for s in slots if "T09:00:00" in s["starts_at"])
    slot_0930 = next(s for s in slots if "T09:30:00" in s["starts_at"])

    # 2. Book appointment -> 201 + ETag + Location + verification_token
    book_resp = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "book-alice-1"},
        json={
            "slot_id": slot_0900["slot_id"],
            "patient": {"name": "Alice  García", "dob": "1990-05-14"},
        },
    )
    assert book_resp.status_code == 201
    book_data = book_resp.json()
    appt = book_data["appointment"]
    appt_id = appt["id"]
    token = book_data["verification_token"]
    assert book_resp.headers["etag"] == '"1"'
    assert book_resp.headers["location"] == f"/v1/appointments/{appt_id}"
    assert appt["status"] == AppointmentStatus.BOOKED.value
    assert appt["starts_at"].endswith("-07:00")
    assert appt["ends_at"].endswith("-07:00")
    assert appt["is_past"] is False
    assert appt["version"] == 1

    # 3. Double booking by another patient -> 409 slot_unavailable
    conflict_resp = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "book-bob-conflict"},
        json={
            "slot_id": slot_0900["slot_id"],
            "patient": {"name": "Bob Jones", "dob": "1985-01-02"},
        },
    )
    _assert_problem(conflict_resp, status=409, code=ErrorCode.SLOT_UNAVAILABLE)

    # 4. Same patient overlapping -> 409 patient_conflict
    patient_conflict = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "book-alice-conflict"},
        json={
            "slot_id": slot_0900["slot_id"],
            "patient": {"name": "alice garcia", "dob": "1990-05-14"},
        },
    )
    _assert_problem(patient_conflict, status=409, code=ErrorCode.PATIENT_CONFLICT)

    # 5. Get by ID: missing token -> 403, valid token -> 200 + ETag
    no_tok_get = await harness.client.get(f"/v1/appointments/{appt_id}")
    _assert_problem(no_tok_get, status=403, code=ErrorCode.VERIFICATION_FAILED)

    get_resp = await harness.client.get(
        f"/v1/appointments/{appt_id}",
        headers={"X-Appointment-Token": token},
    )
    assert get_resp.status_code == 200
    assert get_resp.headers["etag"] == '"1"'
    assert get_resp.json()["appointment"]["id"] == appt_id

    # 6. Search by hyphenated confirmation code and by name+DOB
    code = appt["confirmation_code"]
    code_search = await harness.client.post(
        "/v1/appointments:search",
        json={"code": f"{code[:4]}-{code[4:]}".lower()},
    )
    assert code_search.status_code == 200
    assert len(code_search.json()["results"]) == 1
    assert code_search.json()["results"][0]["appointment"]["id"] == appt_id

    name_search = await harness.client.post(
        "/v1/appointments:search",
        json={"name": "ALICE GARCIA", "dob": "1990-05-14"},
    )
    assert name_search.status_code == 200
    assert len(name_search.json()["results"]) == 1

    # 7. Confirm appointment: bad If-Match -> 412, valid -> 200 + ETag "2"
    for bad_if_match in ("*", 'W/"1"', '"99"', "not-an-etag"):
        bad_pre = await harness.client.post(
            f"/v1/appointments/{appt_id}:confirm",
            headers={
                "X-Appointment-Token": token,
                "If-Match": bad_if_match,
                "Idempotency-Key": f"confirm-bad-{bad_if_match}",
            },
        )
        _assert_problem(bad_pre, status=412, code=ErrorCode.PRECONDITION_FAILED)

    missing_if_match = await harness.client.post(
        f"/v1/appointments/{appt_id}:confirm",
        headers={"X-Appointment-Token": token, "Idempotency-Key": "confirm-no-etag"},
    )
    _assert_problem(missing_if_match, status=412, code=ErrorCode.PRECONDITION_FAILED)

    confirm_resp = await harness.client.post(
        f"/v1/appointments/{appt_id}:confirm",
        headers={
            "X-Appointment-Token": token,
            "If-Match": '"1"',
            "Idempotency-Key": "confirm-alice-1",
        },
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.headers["etag"] == '"2"'
    assert confirm_resp.json()["appointment"]["status"] == AppointmentStatus.CONFIRMED.value

    # Re-confirming confirmed appointment -> 409 invalid_state
    reconfirm = await harness.client.post(
        f"/v1/appointments/{appt_id}:confirm",
        headers={
            "X-Appointment-Token": token,
            "If-Match": '"2"',
            "Idempotency-Key": "confirm-alice-2",
        },
    )
    _assert_problem(reconfirm, status=409, code=ErrorCode.INVALID_STATE)

    # 8. Scoped availability for reschedule into own overlapping time (09:15)
    scoped_avail = await harness.client.get(
        "/v1/availability",
        params={
            "type": "follow-up",
            "from": "2026-12-02",
            "to": "2026-12-02",
            "time_from": "09:00",
            "time_to": "10:00",
            "for_appointment_id": appt_id,
            "limit": "20",
        },
        headers={"X-Appointment-Token": token},
    )
    assert scoped_avail.status_code == 200
    slot_0915_scoped = next(
        s for s in scoped_avail.json()["slots"] if "T09:15:00" in s["starts_at"]
    )

    # Plain booking rejects scoped slot -> 422 slot_scope_mismatch
    scoped_book = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "book-with-scoped-slot"},
        json={
            "slot_id": slot_0915_scoped["slot_id"],
            "patient": {"name": "Bob Jones", "dob": "1985-01-02"},
        },
    )
    _assert_problem(scoped_book, status=422, code=ErrorCode.SLOT_SCOPE_MISMATCH)

    # PATCH with extra type_id field -> 422 validation_error
    patch_with_type = await harness.client.patch(
        f"/v1/appointments/{appt_id}",
        headers={
            "X-Appointment-Token": token,
            "If-Match": '"2"',
            "Idempotency-Key": "resched-extra-type",
        },
        json={"slot_id": slot_0915_scoped["slot_id"], "type_id": "annual-physical"},
    )
    _assert_problem(patch_with_type, status=422, code=ErrorCode.VALIDATION_ERROR)

    # PATCH with Annual Physical slot_id -> 422 type_change_not_allowed
    phys_avail = await harness.client.get(
        "/v1/availability",
        params={
            "type": "annual-physical",
            "from": "2026-12-02",
            "to": "2026-12-02",
            "time_from": "09:00",
            "time_to": "10:00",
            "for_appointment_id": appt_id,
            "limit": "20",
        },
        headers={"X-Appointment-Token": token},
    )
    phys_slot = next(s for s in phys_avail.json()["slots"] if "T09:00:00" in s["starts_at"])
    wrong_type_resched = await harness.client.patch(
        f"/v1/appointments/{appt_id}",
        headers={
            "X-Appointment-Token": token,
            "If-Match": '"2"',
            "Idempotency-Key": "resched-wrong-type",
        },
        json={"slot_id": phys_slot["slot_id"]},
    )
    problem_type = _assert_problem(
        wrong_type_resched, status=422, code=ErrorCode.TYPE_CHANGE_NOT_ALLOWED
    )
    assert "cancel" in problem_type["detail"].lower()

    # Valid reschedule into own overlapping 09:15 slot -> 200, resets confirmed -> booked
    resched_resp = await harness.client.patch(
        f"/v1/appointments/{appt_id}",
        headers={
            "X-Appointment-Token": token,
            "If-Match": '"2"',
            "Idempotency-Key": "resched-alice-1",
        },
        json={"slot_id": slot_0915_scoped["slot_id"]},
    )
    assert resched_resp.status_code == 200
    assert resched_resp.headers["etag"] == '"3"'
    resched_appt = resched_resp.json()["appointment"]
    assert resched_appt["status"] == AppointmentStatus.BOOKED.value
    assert resched_appt["confirmation_code"] == code
    assert "T09:15:00" in resched_appt["starts_at"]

    # 9. Atomic :replace (Follow-up -> Annual Physical at 09:00 using freed slot)
    replace_resp = await harness.client.post(
        f"/v1/appointments/{appt_id}:replace",
        headers={
            "X-Appointment-Token": token,
            "If-Match": '"3"',
            "Idempotency-Key": "replace-alice-1",
        },
        json={"slot_id": phys_slot["slot_id"]},
    )
    assert replace_resp.status_code == 200
    rep_data = replace_resp.json()
    new_appt = rep_data["new_appointment"]
    new_token = rep_data["verification_token"]
    assert rep_data["cancelled_appointment"]["id"] == appt_id
    assert rep_data["cancelled_appointment"]["status"] == AppointmentStatus.CANCELLED.value
    assert new_appt["type_id"] == AppointmentTypeId.ANNUAL_PHYSICAL.value
    assert new_appt["confirmation_code"] != code
    assert replace_resp.headers["etag"] == '"1"'
    assert replace_resp.headers["location"] == f"/v1/appointments/{new_appt['id']}"

    # Searching old cancelled code still finds it flagged status=cancelled
    old_search = await harness.client.post("/v1/appointments:search", json={"code": code})
    assert old_search.status_code == 200
    assert old_search.json()["results"][0]["appointment"]["status"] == "cancelled"

    # 10. Cancel the replacement appointment -> 200; cancelling again -> 409 invalid_state
    cancel_resp = await harness.client.post(
        f"/v1/appointments/{new_appt['id']}:cancel",
        headers={
            "X-Appointment-Token": new_token,
            "If-Match": '"1"',
            "Idempotency-Key": "cancel-alice-1",
        },
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers["etag"] == '"2"'
    assert cancel_resp.json()["appointment"]["status"] == AppointmentStatus.CANCELLED.value

    cancel_again = await harness.client.post(
        f"/v1/appointments/{new_appt['id']}:cancel",
        headers={
            "X-Appointment-Token": new_token,
            "If-Match": '"2"',
            "Idempotency-Key": "cancel-alice-2",
        },
    )
    _assert_problem(cancel_again, status=409, code=ErrorCode.INVALID_STATE)

    # Book 09:30 to verify previously conflicting slot_0930 is now open
    rebook = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "book-after-cancel"},
        json={
            "slot_id": slot_0930["slot_id"],
            "patient": {"name": "Charlie Day", "dob": "1982-09-09"},
        },
    )
    assert rebook.status_code == 201


@pytest.mark.unit
async def test_slot_timing_and_signature_error_codes_over_http(
    harness: HarnessProtocol,
) -> None:
    """Every signed slot timing and signature violation maps to its exact RFC 9457 error code."""
    now = harness.clock.now()
    cases: list[tuple[str, ErrorCode]] = [
        ("not-a-valid-slot-id", ErrorCode.INVALID_SLOT_ID),
        (
            harness.slot_signer.sign(
                type_id=AppointmentTypeId.FOLLOW_UP,
                starts_at=now - timedelta(minutes=15),
                now=now,
            ),
            ErrorCode.SLOT_IN_PAST,
        ),
        (
            harness.slot_signer.sign(
                type_id=AppointmentTypeId.FOLLOW_UP,
                starts_at=now + timedelta(minutes=30),
                now=now,
            ),
            ErrorCode.INSUFFICIENT_LEAD_TIME,
        ),
        (
            harness.slot_signer.sign(
                type_id=AppointmentTypeId.FOLLOW_UP,
                starts_at=datetime(2026, 12, 25, 10, 0, tzinfo=DENVER),
                now=now,
            ),
            ErrorCode.CLINIC_CLOSED,
        ),
        (
            harness.slot_signer.sign(
                type_id=AppointmentTypeId.NEW_PATIENT,
                starts_at=datetime(2026, 12, 5, 12, 15, tzinfo=DENVER),  # Sat overrun 13:00
                now=now,
            ),
            ErrorCode.OUTSIDE_OFFICE_HOURS,
        ),
        (
            harness.slot_signer.sign(
                type_id=AppointmentTypeId.FOLLOW_UP,
                starts_at=datetime(2026, 12, 2, 10, 0, tzinfo=DENVER),
                now=now - timedelta(minutes=20),  # expired slot token
            ),
            ErrorCode.SLOT_EXPIRED,
        ),
    ]

    for idx, (slot_id, expected_code) in enumerate(cases):
        resp = await harness.client.post(
            "/v1/appointments",
            headers={"Idempotency-Key": f"slot-err-{idx}"},
            json={
                "slot_id": slot_id,
                "patient": {"name": "Test Patient", "dob": "1990-01-01"},
            },
        )
        _assert_problem(resp, status=422, code=expected_code)


@pytest.mark.unit
async def test_idempotency_replays_conflicts_failures_and_5xx_release(
    harness: HarnessProtocol,
) -> None:
    """Idempotency covers missing key, current-state replay, 4xx replay, 409, 422, and 5xx reset."""
    avail = await harness.client.get(
        "/v1/availability",
        params={"type": "lab-work", "from": "2026-12-02", "to": "2026-12-02", "limit": "10"},
    )
    slot_a = avail.json()["slots"][0]
    slot_b = avail.json()["slots"][1]
    sess_a = harness.hasher.hash_session_ref("session-a")
    sess_b = harness.hasher.hash_session_ref("session-b")

    # 1. Missing Idempotency-Key -> 400 idempotency_key_required
    missing = await harness.client.post(
        "/v1/appointments",
        json={"slot_id": slot_a["slot_id"], "patient": {"name": "Alice", "dob": "1990-01-01"}},
    )
    _assert_problem(missing, status=400, code=ErrorCode.IDEMPOTENCY_KEY_REQUIRED)

    # Blank Idempotency-Key -> 400; invalid characters -> 422
    blank = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "   "},
        json={"slot_id": slot_a["slot_id"], "patient": {"name": "Alice", "dob": "1990-01-01"}},
    )
    _assert_problem(blank, status=400, code=ErrorCode.IDEMPOTENCY_KEY_REQUIRED)

    too_long = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "x" * 129},
        json={"slot_id": slot_a["slot_id"], "patient": {"name": "Alice", "dob": "1990-01-01"}},
    )
    _assert_problem(too_long, status=422, code=ErrorCode.VALIDATION_ERROR)

    # 2. Book with key, advance clock, confirm, then replay book -> current state + fresh token!
    book_payload = {
        "slot_id": slot_a["slot_id"],
        "patient": {"name": "Alice", "dob": "1990-01-01"},
    }
    first = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "k-book", "X-Session-Ref-Hash": sess_a},
        json=book_payload,
    )
    assert first.status_code == 201
    first_data = first.json()
    appt_id = first_data["appointment"]["id"]
    first_token = first_data["verification_token"]

    # Confirm the appointment so its current state becomes confirmed / version 2
    conf = await harness.client.post(
        f"/v1/appointments/{appt_id}:confirm",
        headers={
            "X-Appointment-Token": first_token,
            "If-Match": '"1"',
            "Idempotency-Key": "k-confirm",
            "X-Session-Ref-Hash": sess_a,
        },
    )
    assert conf.status_code == 200

    # Advance clock so fresh token has later expiry
    harness.clock.advance(timedelta(minutes=2))
    replay = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "k-book", "X-Session-Ref-Hash": sess_a},
        json=book_payload,
    )
    assert replay.status_code == 201
    replay_data = replay.json()
    assert replay_data["appointment"]["id"] == appt_id
    assert replay_data["appointment"]["status"] == AppointmentStatus.CONFIRMED.value
    assert replay_data["appointment"]["version"] == 2
    assert replay.headers["etag"] == '"2"'
    assert replay_data["verification_token"] != first_token

    # Replay confirm with original If-Match "1" succeeds with current state (no 412!)
    conf_replay = await harness.client.post(
        f"/v1/appointments/{appt_id}:confirm",
        headers={
            "X-Appointment-Token": replay_data["verification_token"],
            "If-Match": '"1"',
            "Idempotency-Key": "k-confirm",
            "X-Session-Ref-Hash": sess_a,
        },
    )
    assert conf_replay.status_code == 200
    assert conf_replay.json()["appointment"]["status"] == AppointmentStatus.CONFIRMED.value

    # 3. Same key with different payload -> 422 idempotency_key_reused
    reused = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "k-book", "X-Session-Ref-Hash": sess_a},
        json={"slot_id": slot_b["slot_id"], "patient": {"name": "Alice", "dob": "1990-01-01"}},
    )
    _assert_problem(reused, status=422, code=ErrorCode.IDEMPOTENCY_KEY_REUSED)

    # 4. Different session_ref_hash isolates idempotency scope!
    other_sess_book = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "k-book", "X-Session-Ref-Hash": sess_b},
        json={"slot_id": slot_b["slot_id"], "patient": {"name": "Bob", "dob": "1985-02-02"}},
    )
    assert other_sess_book.status_code == 201
    assert other_sess_book.json()["appointment"]["id"] != appt_id

    # 5. Deterministic 4xx failure is stored and replayed identically
    fail_payload = {
        "slot_id": slot_a["slot_id"],
        "patient": {"name": "Charlie", "dob": "1980-03-03"},
    }
    fail1 = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "k-conflict", "X-Session-Ref-Hash": sess_a},
        json=fail_payload,
    )
    _assert_problem(fail1, status=409, code=ErrorCode.SLOT_UNAVAILABLE)

    fail2 = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "k-conflict", "X-Session-Ref-Hash": sess_a},
        json=fail_payload,
    )
    _assert_problem(fail2, status=409, code=ErrorCode.SLOT_UNAVAILABLE)

    # 6. Active in-progress lease returns 409 idempotency_in_progress
    in_flight_payload = {
        "slot_id": slot_b["slot_id"],
        "patient": {"name": "Dana", "dob": "1992-04-04"},
    }
    req_hash = harness.hasher.hash_request_payload(
        {
            "slot_id": slot_b["slot_id"],
            "patient_name": "Dana",
            "patient_name_key": "dana",
            "patient_dob": "1992-04-04",
        }
    )
    scope = IdempotencyScope(
        caller="local-gateway",
        session_ref_hash=sess_a,
        route="POST /v1/appointments",
        key="k-in-flight",
    )
    await harness.idempotency_store.acquire(
        scope=scope,
        request_hash=req_hash,
        now=harness.clock.now().astimezone(UTC),
    )
    in_flight_resp = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "k-in-flight", "X-Session-Ref-Hash": sess_a},
        json=in_flight_payload,
    )
    _assert_problem(in_flight_resp, status=409, code=ErrorCode.IDEMPOTENCY_IN_PROGRESS)

    # 7. Expired token on appointment-scoped mutation fails 403 BEFORE touching idempotency store!
    harness.clock.advance(timedelta(minutes=20))
    expired_cancel = await harness.client.post(
        f"/v1/appointments/{appt_id}:cancel",
        headers={
            "X-Appointment-Token": first_token,
            "If-Match": '"2"',
            "Idempotency-Key": "k-cancel-after-reverify",
            "X-Session-Ref-Hash": sess_a,
        },
    )
    _assert_problem(expired_cancel, status=403, code=ErrorCode.VERIFICATION_EXPIRED)

    # Re-verify and retry with the exact same Idempotency-Key -> succeeds cleanly!
    fresh_token, _ = harness.appointment_signer.sign(
        appointment_id=UUID(appt_id), now=harness.clock.now()
    )
    retry_cancel = await harness.client.post(
        f"/v1/appointments/{appt_id}:cancel",
        headers={
            "X-Appointment-Token": fresh_token,
            "If-Match": '"2"',
            "Idempotency-Key": "k-cancel-after-reverify",
            "X-Session-Ref-Hash": sess_a,
        },
    )
    assert retry_cancel.status_code == 200
    assert retry_cancel.json()["appointment"]["status"] == AppointmentStatus.CANCELLED.value

    # 8. 5xx error deletes in_progress idempotency row so immediate retry succeeds!
    original_create = harness.repo.create
    fail_once = {"triggered": False}

    async def _flaky_create(
        appointment: Appointment,
        *,
        actor: str,
        code_generator: CodeGenerator,
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        if not fail_once["triggered"]:
            fail_once["triggered"] = True
            raise RuntimeError("Transient database disconnect")
        return await original_create(
            appointment,
            actor=actor,
            code_generator=code_generator,
            idempotency_completion=idempotency_completion,
        )

    avail2 = await harness.client.get(
        "/v1/availability",
        params={"type": "lab-work", "from": "2026-12-03", "to": "2026-12-03", "limit": "5"},
    )
    slot_c = avail2.json()["slots"][0]
    flaky_payload = {
        "slot_id": slot_c["slot_id"],
        "patient": {"name": "Eve", "dob": "1995-05-05"},
    }
    harness.repo.create = _flaky_create  # type: ignore[method-assign]
    try:
        err_500 = await harness.client.post(
            "/v1/appointments",
            headers={"Idempotency-Key": "k-5xx-retry", "X-Session-Ref-Hash": sess_a},
            json=flaky_payload,
        )
        _assert_problem(err_500, status=500, code=ErrorCode.INTERNAL_ERROR)
        assert "RuntimeError" not in err_500.text
    finally:
        harness.repo.create = original_create  # type: ignore[method-assign]

    # Retry with exact same Idempotency-Key succeeds immediately (never wedged!)
    recovered = await harness.client.post(
        "/v1/appointments",
        headers={"Idempotency-Key": "k-5xx-retry", "X-Session-Ref-Hash": sess_a},
        json=flaky_payload,
    )
    assert recovered.status_code == 201

    # 9. Replay tests for PATCH reschedule, :replace (fresh token), and :cancel
    eve_data = recovered.json()
    eve_id = eve_data["appointment"]["id"]
    eve_tok = eve_data["verification_token"]
    slot_c2 = avail2.json()["slots"][1]

    resched1 = await harness.client.patch(
        f"/v1/appointments/{eve_id}",
        headers={
            "X-Appointment-Token": eve_tok,
            "If-Match": '"1"',
            "Idempotency-Key": "k-patch-replay",
            "X-Session-Ref-Hash": sess_a,
        },
        json={"slot_id": slot_c2["slot_id"]},
    )
    assert resched1.status_code == 200
    resched2 = await harness.client.patch(
        f"/v1/appointments/{eve_id}",
        headers={
            "X-Appointment-Token": eve_tok,
            "If-Match": '"1"',
            "Idempotency-Key": "k-patch-replay",
            "X-Session-Ref-Hash": sess_a,
        },
        json={"slot_id": slot_c2["slot_id"]},
    )
    assert resched2.status_code == 200
    assert resched2.headers["etag"] == '"2"'

    # :replace replay returns current state + freshly minted token
    follow_avail = await harness.client.get(
        "/v1/availability",
        params={"type": "follow-up", "from": "2026-12-03", "to": "2026-12-03", "limit": "5"},
    )
    rep_slot = follow_avail.json()["slots"][-1]
    rep1 = await harness.client.post(
        f"/v1/appointments/{eve_id}:replace",
        headers={
            "X-Appointment-Token": eve_tok,
            "If-Match": '"2"',
            "Idempotency-Key": "k-replace-replay",
            "X-Session-Ref-Hash": sess_a,
        },
        json={"slot_id": rep_slot["slot_id"]},
    )
    assert rep1.status_code == 200
    harness.clock.advance(timedelta(minutes=1))
    rep2 = await harness.client.post(
        f"/v1/appointments/{eve_id}:replace",
        headers={
            "X-Appointment-Token": eve_tok,
            "If-Match": '"2"',
            "Idempotency-Key": "k-replace-replay",
            "X-Session-Ref-Hash": sess_a,
        },
        json={"slot_id": rep_slot["slot_id"]},
    )
    assert rep2.status_code == 200
    assert rep2.json()["new_appointment"]["id"] == rep1.json()["new_appointment"]["id"]
    assert rep2.json()["verification_token"] != rep1.json()["verification_token"]

    # :cancel replay returns 200 with cancelled state
    new_eve_id = rep2.json()["new_appointment"]["id"]
    new_eve_tok = rep2.json()["verification_token"]
    c1 = await harness.client.post(
        f"/v1/appointments/{new_eve_id}:cancel",
        headers={
            "X-Appointment-Token": new_eve_tok,
            "If-Match": '"1"',
            "Idempotency-Key": "k-cancel-replay",
            "X-Session-Ref-Hash": sess_a,
        },
    )
    assert c1.status_code == 200
    c2 = await harness.client.post(
        f"/v1/appointments/{new_eve_id}:cancel",
        headers={
            "X-Appointment-Token": new_eve_tok,
            "If-Match": '"1"',
            "Idempotency-Key": "k-cancel-replay",
            "X-Session-Ref-Hash": sess_a,
        },
    )
    assert c2.status_code == 200
    assert c2.json()["appointment"]["status"] == AppointmentStatus.CANCELLED.value

    # Unknown route returns RFC 9457 404 not_found (distinct from appointment_not_found)
    not_found = await harness.client.get("/v1/does-not-exist")
    _assert_problem(not_found, status=404, code=ErrorCode.NOT_FOUND)

    # Missing real appointment returns 404 appointment_not_found
    ghost_id = UUID("01930000-0000-7000-8000-000000009876")
    ghost_tok, _ = harness.appointment_signer.sign(appointment_id=ghost_id, now=harness.clock.now())
    missing_appt = await harness.client.get(
        f"/v1/appointments/{ghost_id}",
        headers={"X-Appointment-Token": ghost_tok},
    )
    _assert_problem(missing_appt, status=404, code=ErrorCode.APPOINTMENT_NOT_FOUND)

    # Wrong HTTP method returns 405 method_not_allowed with RFC 9110 Allow header
    wrong_method = await harness.client.delete(f"/v1/appointments/{ghost_id}")
    _assert_problem(wrong_method, status=405, code=ErrorCode.METHOD_NOT_ALLOWED)
    assert wrong_method.headers["allow"] == "GET, PATCH"


@pytest.mark.unit
async def test_idempotency_releases_lease_on_transient_verification_errors(
    harness: HarnessProtocol,
) -> None:
    """VerificationFailed/Expired/Locked release the idempotency lease so immediate retry works."""
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    from scheduling_api.adapters.http.auth import CallerContext
    from scheduling_api.adapters.http.idempotency import execute_idempotent
    from scheduling_api.domain.errors import (
        IdempotencyInProgressError,
        IdempotencyLeaseLostError,
        VerificationExpiredError,
        VerificationFailedError,
        VerificationLockedError,
    )
    from scheduling_api.domain.models import IdempotencyRecord

    scope_env: dict[str, object] = {
        "type": "http",
        "method": "POST",
        "path": "/v1/appointments",
        "headers": [],
    }
    req = Request(scope_env)
    caller = CallerContext(
        caller="local-gateway",
        is_trusted_gateway=True,
        client_key_hash=harness.hasher.hash_client_ip_prefix("198.51.100.0/24"),
        session_ref_hash=harness.hasher.hash_session_ref("lease-release-sess"),
        has_session_ref_hash=True,
    )

    async def _never_replay(_record: IdempotencyRecord) -> JSONResponse:
        raise AssertionError("Should not replay before completion")

    for idx, exc_to_raise in enumerate(
        (
            VerificationFailedError("bad token"),
            VerificationExpiredError("expired token"),
            VerificationLockedError("locked", retry_after_seconds=60),
        )
    ):
        key = f"k-transient-auth-{idx}"
        payload = {"attempt": idx}

        async def _raise_auth(
            _completion: IdempotencyCompletion,
            *,
            _exc: Exception = exc_to_raise,
        ) -> JSONResponse:
            raise _exc

        with pytest.raises(type(exc_to_raise)):
            await execute_idempotent(
                request=req,
                caller=caller,
                route="POST /v1/appointments",
                raw_idempotency_key=key,
                request_payload=payload,
                success_status=201,
                event_type="booked",
                store=harness.idempotency_store,
                hasher=harness.hasher,
                clock=harness.clock,
                execute_action=_raise_auth,
                replay_completed=_never_replay,
            )

        # Immediate retry with exact same key must NOT get 409 idempotency_in_progress
        async def _succeed(_completion: IdempotencyCompletion) -> JSONResponse:
            return JSONResponse(status_code=201, content={"ok": True})

        ok_resp = await execute_idempotent(
            request=req,
            caller=caller,
            route="POST /v1/appointments",
            raw_idempotency_key=key,
            request_payload=payload,
            success_status=201,
            event_type="booked",
            store=harness.idempotency_store,
            hasher=harness.hasher,
            clock=harness.clock,
            execute_action=_succeed,
            replay_completed=_never_replay,
        )
        assert ok_resp.status_code == 201

    # Lease-conflict errors must NOT release an active lease
    for idx, conflict_exc in enumerate(
        (
            IdempotencyInProgressError("in progress"),
            IdempotencyLeaseLostError("lease lost"),
        )
    ):
        key = f"k-lease-conflict-{idx}"
        payload = {"conflict": idx}

        async def _raise_conflict(
            _completion: IdempotencyCompletion,
            *,
            _exc: Exception = conflict_exc,
        ) -> JSONResponse:
            raise _exc

        with pytest.raises(type(conflict_exc)):
            await execute_idempotent(
                request=req,
                caller=caller,
                route="POST /v1/appointments",
                raw_idempotency_key=key,
                request_payload=payload,
                success_status=201,
                event_type="booked",
                store=harness.idempotency_store,
                hasher=harness.hasher,
                clock=harness.clock,
                execute_action=_raise_conflict,
                replay_completed=_never_replay,
            )

        # Because lease was NOT released, immediate retry sees 409 IdempotencyInProgressError
        async def _unused(_completion: IdempotencyCompletion) -> JSONResponse:
            return JSONResponse(status_code=201, content={"ok": True})

        with pytest.raises(IdempotencyInProgressError):
            await execute_idempotent(
                request=req,
                caller=caller,
                route="POST /v1/appointments",
                raw_idempotency_key=key,
                request_payload=payload,
                success_status=201,
                event_type="booked",
                store=harness.idempotency_store,
                hasher=harness.hasher,
                clock=harness.clock,
                execute_action=_unused,
                replay_completed=_never_replay,
            )


@pytest.mark.unit
async def test_completed_change_replays_shortly_after_token_expiry_but_new_writes_do_not(
    harness: HarnessProtocol,
) -> None:
    """F-03: a reconciliation retry that crosses the 15-minute token expiry must get the
    already-committed result back instead of verification_expired. Only replays of completed
    keys are allowed, only within a short grace, and new writes still need a valid token."""
    avail = await harness.client.get(
        "/v1/availability",
        params={"type": "lab-work", "from": "2026-12-03", "to": "2026-12-03", "limit": "10"},
    )
    slots = avail.json()["slots"]
    sess = harness.hasher.hash_session_ref("session-expiry")
    booked = []
    for idx, slot in enumerate(slots[:2]):
        resp = await harness.client.post(
            "/v1/appointments",
            headers={"Idempotency-Key": f"k-book-exp-{idx}", "X-Session-Ref-Hash": sess},
            json={
                "slot_id": slot["slot_id"],
                "patient": {"name": f"Pat {idx}", "dob": "1990-01-01"},
            },
        )
        assert resp.status_code == 201
        booked.append(resp.json())
    appt_a, token_a = booked[0]["appointment"]["id"], booked[0]["verification_token"]
    appt_b, token_b = booked[1]["appointment"]["id"], booked[1]["verification_token"]

    cancel_headers = {
        "X-Appointment-Token": token_a,
        "If-Match": '"1"',
        "Idempotency-Key": "k-cancel-exp",
        "X-Session-Ref-Hash": sess,
    }
    first = await harness.client.post(f"/v1/appointments/{appt_a}:cancel", headers=cancel_headers)
    assert first.status_code == 200

    # Both tokens are now 10 s past their 15-minute expiry.
    harness.clock.advance(timedelta(minutes=15, seconds=10))

    replay = await harness.client.post(f"/v1/appointments/{appt_a}:cancel", headers=cancel_headers)
    assert replay.status_code == 200
    assert replay.json()["appointment"]["status"] == "cancelled"

    new_write = await harness.client.post(
        f"/v1/appointments/{appt_b}:confirm",
        headers={
            "X-Appointment-Token": token_b,
            "If-Match": '"1"',
            "Idempotency-Key": "k-confirm-exp",
            "X-Session-Ref-Hash": sess,
        },
    )
    _assert_problem(new_write, status=403, code=ErrorCode.VERIFICATION_EXPIRED)

    # Past the replay grace even a completed key needs a fresh verification.
    harness.clock.advance(timedelta(seconds=60))
    late = await harness.client.post(f"/v1/appointments/{appt_a}:cancel", headers=cancel_headers)
    _assert_problem(late, status=403, code=ErrorCode.VERIFICATION_EXPIRED)


@pytest.mark.unit
def test_error_status_map_covers_every_code_scheduling_api_can_raise() -> None:
    """F-10: every shared ErrorCode except the gateway-only access-code errors has an HTTP
    status here, so a new code cannot reach problem_response() and fail with a KeyError."""
    from scheduling_api.adapters.http.errors import ERROR_STATUS_MAP

    gateway_only = {ErrorCode.ACCESS_CODE_REQUIRED, ErrorCode.ACCESS_CODE_INVALID}
    assert set(ErrorCode) - set(ERROR_STATUS_MAP) == gateway_only
