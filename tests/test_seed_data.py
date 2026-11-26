"""Checksum and schema validation tests for the immutable seed data file."""

from __future__ import annotations

import hashlib
import json
from datetime import date, time
from pathlib import Path

import pytest
from pydantic import ValidationError

from riverbend_contracts import AppointmentTypeId, SeedData

REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
# SHA-256 of the immutable brief seed file (downloaded verbatim from the brief
# and first committed in 3fb8be4: "docs: add brief, seed data, and source-of-truth overrides").
EXPECTED_SEED_SHA256 = "5bd8104b6eb9c6bb345ec3a92969e61e085e766b68f2ba3ee6c9565bcf97a253"


@pytest.mark.unit
def test_seed_file_sha256_matches_brief_unchanged() -> None:
    """The committed seed JSON must remain byte-for-byte identical to the brief."""
    assert SEED_PATH.is_file(), f"Missing seed file: {SEED_PATH}"
    actual_sha256 = hashlib.sha256(SEED_PATH.read_bytes()).hexdigest()
    assert actual_sha256 == EXPECTED_SEED_SHA256


@pytest.mark.unit
def test_seed_file_validates_against_schema_and_brief_facts() -> None:
    """Seed JSON must satisfy SeedData schema and match all brief invariants."""
    seed = SeedData.model_validate_json(SEED_PATH.read_bytes())

    assert seed.hospital.name == "Riverbend General Hospital"
    assert seed.hospital.department == "Outpatient Scheduling"
    assert seed.hospital.time_zone == "America/Denver"
    assert seed.hospital.phone == "(303) 555-0142"
    assert seed.hospital.address.postal_code == "80000"

    assert seed.office_hours.thursday is not None
    assert seed.office_hours.thursday.open == time(8, 0)
    assert seed.office_hours.thursday.close == time(19, 0)
    assert seed.office_hours.saturday is not None
    assert seed.office_hours.saturday.open == time(9, 0)
    assert seed.office_hours.saturday.close == time(13, 0)
    assert seed.office_hours.sunday is None
    assert seed.office_hours.closed_dates == [date(2026, 12, 25), date(2027, 1, 1)]

    by_id = {t.id: t.duration_minutes for t in seed.appointment_types}
    assert by_id == {
        AppointmentTypeId.NEW_PATIENT: 60,
        AppointmentTypeId.FOLLOW_UP: 30,
        AppointmentTypeId.ANNUAL_PHYSICAL: 45,
        AppointmentTypeId.LAB_WORK: 15,
    }

    assert seed.insurance.accepted_plans == [
        "Aetna",
        "Anthem Blue Cross Blue Shield",
        "Cigna",
        "Humana",
        "Medicare",
        "Colorado Medicaid (Health First Colorado)",
        "UnitedHealthcare",
    ]
    assert "Medicaid" not in seed.insurance.accepted_plans
    assert len(seed.faq) == 3


@pytest.mark.unit
def test_seed_schema_forbids_unknown_fields() -> None:
    """Unexpected keys in seed JSON must be rejected strictly."""
    raw = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    raw["unexpectedField"] = True
    with pytest.raises(ValidationError):
        SeedData.model_validate(raw)
