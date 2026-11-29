"""Offline tests for the runner (retries, judge gating) and the report."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import errors as genai_errors
from riverbend_evals.cases import Case, expand_items
from riverbend_evals.gate import evaluate_gate
from riverbend_evals.harness import AgentOverrides
from riverbend_evals.report import write_results
from riverbend_evals.runner import OverridesFactory, run_suite

from .scripted import say
from .test_harness_and_checks import _offline

FAQ_CASE: dict[str, Any] = {
    "id": "faq/parking",
    "tag": "quality",
    "rules": ["faq-from-data"],
    "title": "Parking question",
    "phrasings": {"plain": ["Where do I park?"]},
    "expect": {
        "outcome": {"kind": "none"},
        "reply_contains": ["Lot B"],
        "judge": ["facts_match_data"],
    },
}


class YesJudge:
    async def complete(self, *, system: str, prompt: str) -> str:
        _ = system, prompt
        return json.dumps({"answer": "yes", "reason": "matches"})


def _rate_limited(_req: LlmRequest, _t: list[dict[str, Any]]) -> LlmResponse:
    raise genai_errors.ClientError(429, {"error": {"message": "Resource exhausted"}})


def _factory(failures: int) -> OverridesFactory:
    made = {"n": 0}

    def factory() -> AgentOverrides:
        made["n"] += 1
        if made["n"] <= failures:
            return _offline([_rate_limited])
        return _offline([lambda _r, _t: say("Free patient parking is in Lot B.")])

    return factory


@pytest.mark.unit
async def test_runner_retries_infra_once_then_passes_and_report_renders(tmp_path: Path) -> None:
    items = expand_items([Case.model_validate(FAQ_CASE)])
    results = await run_suite(
        items, overrides_factory=_factory(1), judge_backend=YesJudge(), runs=1
    )
    assert [r.outcome for r in results] == ["pass"]
    assert results[0].infra_retries == 1
    assert results[0].judge[0]["votes"] == ["yes", "yes", "yes"]

    gate = evaluate_gate([r.to_record() for r in results])
    json_path, md_path = write_results(
        tmp_path, stamp={"commit": "abc1234"}, gate=gate, results=results
    )
    summary = md_path.read_text(encoding="utf-8")
    assert "## By business rule" in summary
    assert "| faq-from-data |" in summary
    assert json.loads(json_path.read_text(encoding="utf-8"))["runs"][0]["outcome"] == "pass"


@pytest.mark.unit
async def test_two_infra_errors_record_infra_error_not_a_wrong_answer() -> None:
    items = expand_items([Case.model_validate(FAQ_CASE)])
    results = await run_suite(
        items, overrides_factory=_factory(2), judge_backend=YesJudge(), runs=1
    )
    assert results[0].outcome == "infra_error"
    assert "after retry" in results[0].error
