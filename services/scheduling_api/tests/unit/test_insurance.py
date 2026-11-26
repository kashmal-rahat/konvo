"""Unit tests for deterministic, never-guessing insurance matching."""

from __future__ import annotations

from pathlib import Path

import pytest

from riverbend_contracts import InsuranceConfig, InsuranceStatus
from scheduling_api.adapters.catalog.seed_catalog import SeedFileClinicCatalog
from scheduling_api.domain.errors import ValidationDomainError
from scheduling_api.domain.insurance import match_insurance_plan

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"


@pytest.fixture
def insurance_config() -> InsuranceConfig:
    """Loaded InsuranceConfig from immutable seed data."""
    return SeedFileClinicCatalog.from_file(SEED_PATH).get_insurance_config()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("query", "expected_plan"),
    [
        ("Aetna", "Aetna"),
        ("aetna insurance", "Aetna"),
        ("Aetna Plan", "Aetna"),
        ("Anthem", "Anthem Blue Cross Blue Shield"),
        ("Anthem BCBS", "Anthem Blue Cross Blue Shield"),
        ("Anthem Blue Cross", "Anthem Blue Cross Blue Shield"),
        ("Blue Cross Anthem", "Anthem Blue Cross Blue Shield"),
        ("Anthem Blue Cross Blue Shield", "Anthem Blue Cross Blue Shield"),
        ("Anthem Blue Cross and Blue Shield", "Anthem Blue Cross Blue Shield"),
        ("Anthem Blue Cross Blue Shield of Colorado", "Anthem Blue Cross Blue Shield"),
        ("Cigna", "Cigna"),
        ("Cigna Health Plan", "Cigna"),
        ("Humana", "Humana"),
        ("Medicare", "Medicare"),
        ("Original Medicare", "Medicare"),
        ("Colorado Medicaid", "Colorado Medicaid (Health First Colorado)"),
        ("Medicaid Colorado", "Colorado Medicaid (Health First Colorado)"),
        ("Health First Colorado", "Colorado Medicaid (Health First Colorado)"),
        ("Health First Colorado Medicaid", "Colorado Medicaid (Health First Colorado)"),
        ("Colorado Medicaid (Health First Colorado)", "Colorado Medicaid (Health First Colorado)"),
        ("UnitedHealthcare", "UnitedHealthcare"),
        ("United Healthcare", "UnitedHealthcare"),
        ("UHC", "UnitedHealthcare"),
        ("UHC insurance plan", "UnitedHealthcare"),
    ],
)
def test_accepted_plans_and_aliases(
    insurance_config: InsuranceConfig,
    query: str,
    expected_plan: str,
) -> None:
    """Accepted plans and curated word-set aliases resolve deterministically."""
    result = match_insurance_plan(query, insurance_config)
    assert result.status is InsuranceStatus.ACCEPTED
    assert result.matched_plan == expected_plan
    assert result.candidates == ()
    assert result.notes == insurance_config.notes


@pytest.mark.unit
@pytest.mark.parametrize(
    ("query", "expected_candidate"),
    [
        ("BCBS", "Anthem Blue Cross Blue Shield"),
        ("bcbs insurance", "Anthem Blue Cross Blue Shield"),
        ("BCBS PPO", "Anthem Blue Cross Blue Shield"),
        ("Blue Cross", "Anthem Blue Cross Blue Shield"),
        ("Blue Shield", "Anthem Blue Cross Blue Shield"),
        ("Blue Cross Blue Shield", "Anthem Blue Cross Blue Shield"),
        ("Blue Cross and Blue Shield", "Anthem Blue Cross Blue Shield"),
        ("Blue Cross Blue Shield of Colorado", "Anthem Blue Cross Blue Shield"),
        ("Blue Shield of California", "Anthem Blue Cross Blue Shield"),
        ("Empire BlueCross", "Anthem Blue Cross Blue Shield"),
        ("Blue Cross of Texas", "Anthem Blue Cross Blue Shield"),
        ("Medicaid", "Colorado Medicaid (Health First Colorado)"),
        ("medicaid plan", "Colorado Medicaid (Health First Colorado)"),
        ("Texas Medicaid", "Colorado Medicaid (Health First Colorado)"),
        ("Health First Colorado CHP+", "Colorado Medicaid (Health First Colorado)"),
        ("Medicare Advantage", "Medicare"),
        ("Medicare Part C", "Medicare"),
        ("Medicare Part B", "Medicare"),
        ("Aetna PPO", "Aetna"),
        ("Cigna HMO", "Cigna"),
        ("Aetna Medicare Advantage", "Aetna"),
        ("UHC Medicare Advantage", "UnitedHealthcare"),
        ("United Healthcare PPO", "UnitedHealthcare"),
        ("Humana Gold Plus", "Humana"),
        ("Anthem Pathways", "Anthem Blue Cross Blue Shield"),
    ],
)
def test_ambiguous_plans_never_guess(
    insurance_config: InsuranceConfig,
    query: str,
    expected_candidate: str,
) -> None:
    """Bare regional/program terms and carrier plan variants return ambiguous with one candidate."""
    result = match_insurance_plan(query, insurance_config)
    assert result.status is InsuranceStatus.AMBIGUOUS
    assert result.matched_plan is None
    assert result.candidates == (expected_candidate,)


@pytest.mark.unit
@pytest.mark.parametrize(
    "query",
    [
        "Kaiser",
        "Kaiser Permanente",
        "Tricare",
        "Oscar",
        "Unknown Mutual",
    ],
)
def test_not_accepted_plans_fallback(insurance_config: InsuranceConfig, query: str) -> None:
    """Unlisted plans without an accepted carrier return not_accepted without guessing."""
    result = match_insurance_plan(query, insurance_config)
    assert result.status is InsuranceStatus.NOT_ACCEPTED
    assert result.matched_plan is None
    assert result.candidates == ()


@pytest.mark.unit
@pytest.mark.parametrize("query", ["", "   ", "insurance", "plan", "insurance plan!!!"])
def test_empty_or_noise_only_query_rejected(insurance_config: InsuranceConfig, query: str) -> None:
    """Blank or noise-only plan queries raise ValidationDomainError."""
    with pytest.raises(ValidationDomainError):
        match_insurance_plan(query, insurance_config)


@pytest.mark.unit
def test_alias_filtered_if_plan_not_in_config() -> None:
    """If an alias or carrier target is absent from accepted_plans, it falls back cleanly."""
    limited = InsuranceConfig(accepted_plans=["Aetna"], notes="Only Aetna.")
    assert match_insurance_plan("UHC", limited).status is InsuranceStatus.NOT_ACCEPTED
    assert match_insurance_plan("BCBS", limited).status is InsuranceStatus.NOT_ACCEPTED
    assert match_insurance_plan("Cigna HMO", limited).status is InsuranceStatus.NOT_ACCEPTED
