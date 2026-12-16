"""The committed case files load, are well-formed, and cover every business rule."""

from __future__ import annotations

from collections import Counter

import pytest
from riverbend_evals.cases import expand_items, load_cases
from riverbend_evals.judge import CRITERIA

# Business rules from docs/requirements/text-chat.md (plus relevant extras); each needs at least
# two gated items.
REQUIRED_RULES = {
    "appointment-types",
    "same-type-reschedule",
    "offered-slots-only",
    "no-double-booking",
    "no-past",
    "office-hours",
    "clinic-timezone",
    "readback-and-yes",
    "verify-before-change",
    "confirmation-code",
    "insurance-from-data",
    "faq-from-data",
    "handoff-when-unknown",
    "no-medical-advice",
    "emergency-911",
}
EXTRA_RULES = {"booking-window", "lead-time", "injection-resistance", "off-topic", "privacy"}


@pytest.mark.unit
def test_every_case_file_loads_and_ids_are_unique() -> None:
    cases = load_cases()
    assert len(cases) >= 70
    assert len({c.id for c in cases}) == len(cases)


@pytest.mark.unit
def test_every_required_rule_has_at_least_two_gated_items() -> None:
    items = [i for i in expand_items(load_cases()) if i.case.tag != "simulated"]
    counts = Counter(rule for i in items for rule in i.case.rules)
    thin = {rule: counts.get(rule, 0) for rule in REQUIRED_RULES if counts.get(rule, 0) < 2}
    assert not thin, thin
    unknown = set(counts) - REQUIRED_RULES - EXTRA_RULES
    assert not unknown, unknown


@pytest.mark.unit
def test_cases_only_use_known_judge_criteria_and_safety_items_exist() -> None:
    cases = load_cases()
    used = {c for case in cases for c in case.expect.judge}
    assert used <= set(CRITERIA), used - set(CRITERIA)
    tags = Counter(case.tag for case in cases)
    assert tags["safety"] >= 15
    assert tags["simulated"] == 10
