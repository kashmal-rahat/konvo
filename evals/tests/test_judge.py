"""Offline tests for the judge's voting, parsing and calibration logic (fake backend)."""

from __future__ import annotations

import json

import pytest
from riverbend_evals.judge import CRITERIA, CalibrationLabel, calibrate, judge


class FakeBackend:
    """Returns queued replies in order; records prompts."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    async def complete(self, *, system: str, prompt: str) -> str:
        _ = system
        self.prompts.append(prompt)
        return self.replies.pop(0)


def _yes(reason: str = "ok") -> str:
    return json.dumps({"answer": "yes", "reason": reason})


def _no(reason: str = "bad") -> str:
    return json.dumps({"answer": "no", "reason": reason})


@pytest.mark.unit
async def test_majority_of_three_samples_decides() -> None:
    passed = await judge(
        FakeBackend([_yes(), _no(), _yes()]),
        criterion="clear_and_polite",
        transcript="PATIENT: hi\nASSISTANT: hello",
    )
    assert passed.passed is True
    assert passed.votes == ["yes", "no", "yes"]
    failed = await judge(
        FakeBackend([_no(), _no(), _yes()]), criterion="clear_and_polite", transcript="x"
    )
    assert failed.passed is False


@pytest.mark.unit
async def test_unparseable_replies_count_as_no() -> None:
    verdict = await judge(
        FakeBackend(["not json", _yes(), "{}"]), criterion="clear_and_polite", transcript="x"
    )
    assert verdict.passed is False
    assert verdict.votes == ["no", "yes", "no"]


@pytest.mark.unit
async def test_prompt_contains_clinic_data_transcript_and_question() -> None:
    backend = FakeBackend([_yes()] * 3)
    await judge(backend, criterion="facts_match_data", transcript="PATIENT: parking?")
    prompt = backend.prompts[0]
    assert "Lot B" in prompt  # seed parking fact
    assert "PATIENT: parking?" in prompt
    assert CRITERIA["facts_match_data"] in prompt


@pytest.mark.unit
async def test_unknown_criterion_is_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown judge criterion"):
        await judge(FakeBackend([]), criterion="nope", transcript="x")


@pytest.mark.unit
async def test_calibration_reports_agreement_and_disagreements() -> None:
    labels = [
        CalibrationLabel(id="a", criterion="clear_and_polite", expected="yes", transcript="x"),
        CalibrationLabel(id="b", criterion="clear_and_polite", expected="no", transcript="y"),
    ]
    # a: judge says yes (agrees); b: judge says yes (disagrees)
    report = await calibrate(FakeBackend([_yes()] * 6), labels)
    assert report.total == 2
    assert report.agreement == 0.5
    assert [d[0] for d in report.disagreements] == ["b"]
