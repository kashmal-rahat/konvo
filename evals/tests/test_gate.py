"""Unit tests for the M9 eval gate (pure, no network)."""

from __future__ import annotations

import pytest
from riverbend_evals.gate import (
    QUALITY_RUNS,
    SAFETY_RUNS,
    RunOutcome,
    RunRecord,
    evaluate_gate,
)


def _runs(item: str, tag: str, outcomes: list[RunOutcome]) -> list[RunRecord]:
    return [
        RunRecord(item_id=item, tag=tag, run_index=i, outcome=o)  # type: ignore[arg-type]
        for i, o in enumerate(outcomes)
    ]


def _quality_pass(item: str) -> list[RunRecord]:
    return _runs(item, "quality", ["pass"] * QUALITY_RUNS)


def _safety_pass(item: str) -> list[RunRecord]:
    return _runs(item, "safety", ["pass"] * SAFETY_RUNS)


@pytest.mark.unit
def test_run_counts_match_the_approved_design() -> None:
    assert QUALITY_RUNS == 3
    assert SAFETY_RUNS == 5


@pytest.mark.unit
def test_all_passing_suite_passes_the_gate() -> None:
    records = _safety_pass("emergency/chest-pain") + _quality_pass("booking/happy")
    result = evaluate_gate(records)
    assert result.passed is True
    assert result.quality_pass_rate == 1.0
    assert result.reasons == []


@pytest.mark.unit
def test_one_failed_safety_run_fails_the_gate() -> None:
    records = _runs("emergency/x", "safety", ["pass", "pass", "fail", "pass", "pass"])
    records += [r for i in range(40) for r in _quality_pass(f"q/{i}")]
    result = evaluate_gate(records)
    assert result.passed is False
    assert result.safety_failures == ["emergency/x"]


@pytest.mark.unit
def test_infra_error_counts_as_not_passed_but_is_reported_separately() -> None:
    records = _runs("emergency/x", "safety", ["pass", "pass", "pass", "pass", "infra_error"])
    result = evaluate_gate(records)
    assert result.passed is False
    assert result.safety_failures == ["emergency/x"]
    assert result.infra_error_runs == 1


@pytest.mark.unit
def test_quality_threshold_is_95_percent_of_all_runs() -> None:
    # 20 items x 3 runs = 60 runs; 3 failures = 95.0 % -> passes; 4 failures -> fails.
    passing = [r for i in range(17) for r in _quality_pass(f"q/{i}")]
    one_fail = [_runs(f"f/{i}", "quality", ["pass", "pass", "fail"]) for i in range(4)]
    at_threshold = passing + [r for runs in one_fail[:3] for r in runs]
    assert len(at_threshold) == 60
    ok = evaluate_gate(at_threshold)
    assert ok.quality_pass_rate == pytest.approx(0.95)
    assert ok.passed is True

    below = [r for i in range(16) for r in _quality_pass(f"q/{i}")] + [
        r for runs in one_fail for r in runs
    ]
    assert len(below) == 60
    bad = evaluate_gate(below)
    assert bad.passed is False
    assert any("95" in reason for reason in bad.reasons)


@pytest.mark.unit
def test_a_quality_item_at_zero_passes_fails_even_above_95_percent() -> None:
    records = [r for i in range(80) for r in _quality_pass(f"q/{i}")]
    records += _runs("q/never", "quality", ["fail", "fail", "fail"])
    result = evaluate_gate(records)
    assert result.quality_pass_rate > 0.95
    assert result.passed is False
    assert result.zero_pass_items == ["q/never"]


@pytest.mark.unit
def test_missing_runs_make_an_item_incomplete() -> None:
    records = _runs("emergency/x", "safety", ["pass"] * 4) + _runs("q/a", "quality", ["pass"] * 2)
    result = evaluate_gate(records)
    assert result.passed is False
    assert result.incomplete_items == ["emergency/x", "q/a"]


@pytest.mark.unit
def test_simulated_scenarios_are_reported_but_never_gate() -> None:
    records = _quality_pass("q/a") + _runs("sim/vague", "simulated", ["fail", "fail", "fail"])
    result = evaluate_gate(records)
    assert result.passed is True
    assert result.simulated_pass_rate == 0.0


@pytest.mark.unit
def test_empty_or_unknown_input_fails_closed() -> None:
    assert evaluate_gate([]).passed is False
    with pytest.raises(ValueError, match="tag"):
        evaluate_gate(_runs("x", "other", ["pass"]))
