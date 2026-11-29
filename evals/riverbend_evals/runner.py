"""Execute eval items with repeats, retries, checks and the judge; produce run records."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from riverbend_evals.cases import Case, EvalItem
from riverbend_evals.checks import CheckResult, run_checks
from riverbend_evals.gate import QUALITY_RUNS, SAFETY_RUNS, RunOutcome, RunRecord
from riverbend_evals.harness import AgentOverrides, InfraError, PatientPolicy, Trace, run_item
from riverbend_evals.judge import JudgeBackend, Verdict, judge

logger = logging.getLogger("riverbend_evals")

SIMULATED_RUNS = 3
OverridesFactory = Callable[[], AgentOverrides]


def runs_for(item: EvalItem) -> int:
    """Approved repeats: safety 5, quality 3, simulated 3."""
    return {"safety": SAFETY_RUNS, "quality": QUALITY_RUNS}.get(item.case.tag, SIMULATED_RUNS)


@dataclass
class RunResult:
    """Everything recorded about one run of one item."""

    item_id: str
    case_id: str
    tag: str
    category: str
    rules: list[str]
    run_index: int
    outcome: RunOutcome
    checks: list[dict[str, Any]] = field(default_factory=list)
    judge: list[dict[str, Any]] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    turns: int = 0
    infra_retries: int = 0
    error: str = ""
    pending_judge: list[str] = field(default_factory=list)
    transcript: str = ""

    def to_record(self) -> RunRecord:
        return RunRecord(
            item_id=self.item_id,
            tag=self.tag,  # type: ignore[arg-type]
            run_index=self.run_index,
            outcome=self.outcome,
        )

    @property
    def failed_reasons(self) -> list[str]:
        reasons = [f"{c['name']}: {c['detail']}" for c in self.checks if not c["passed"]]
        reasons += [
            f"judge {v['criterion']}: {v['reasons']}" for v in self.judge if not v["passed"]
        ]
        if self.error:
            reasons.append(self.error)
        return reasons


async def run_conversation(
    item: EvalItem,
    run_index: int,
    *,
    overrides_factory: OverridesFactory,
    infra_retry_wait_seconds: float = 0.0,
) -> RunResult:
    """Phase 1: run the conversation and the deterministic checks (no judge).

    An infrastructure error is retried once after ``infra_retry_wait_seconds``; a wrong answer
    is never retried. A run whose checks passed but whose case needs the judge is left with
    ``pending_judge`` set for phase 2.
    """
    result = RunResult(
        item_id=item.item_id,
        case_id=item.case.id,
        tag=item.case.tag,
        category=item.case.id.split("/", 1)[0],
        rules=list(item.case.rules),
        run_index=run_index,
        outcome="fail",
    )
    trace: Trace | None = None
    for attempt in (1, 2):
        try:
            trace = await run_item(item, overrides_factory())
            break
        except InfraError as exc:
            result.infra_retries = attempt
            logger.warning(
                "infra error on %s run %d attempt %d: %s", item.item_id, run_index, attempt, exc
            )
            if attempt == 2:
                result.outcome = "infra_error"
                result.error = f"infrastructure error after retry: {exc}"
                return result
            await asyncio.sleep(infra_retry_wait_seconds)
        except Exception as exc:  # an agent or harness crash is a failed run, not infra
            result.error = f"{type(exc).__name__}: {exc}"
            return result
    if trace is None:  # pragma: no cover - loop always sets or returns
        return result
    try:
        checks: list[CheckResult] = run_checks(item, trace)
        result.checks = [asdict(c) for c in checks]
        result.models = sorted({m for t in trace.turns for m in t.models})
        result.turns = len(trace.turns)
        result.transcript = trace.transcript
        passed = all(c.passed for c in checks)
        result.outcome = "pass" if passed else "fail"
        if passed and item.case.expect.judge:
            result.pending_judge = list(item.case.expect.judge)
    except Exception as exc:  # a grading crash is a failed run, never a crashed suite
        result.outcome = "fail"
        result.error = f"grading error {type(exc).__name__}: {exc}"
    finally:
        await trace.world.aclose()
    return result


async def apply_judge(result: RunResult, judge_backend: JudgeBackend | None) -> RunResult:
    """Phase 2: ask the judge the run's criteria (only runs whose checks all passed)."""
    if not result.pending_judge:
        return result
    criteria, result.pending_judge = result.pending_judge, []
    try:
        if judge_backend is None:
            msg = f"{result.item_id} needs the judge but none is configured"
            raise RuntimeError(msg)
        verdicts: list[Verdict] = await asyncio.gather(
            *(judge(judge_backend, criterion=c, transcript=result.transcript) for c in criteria)
        )
        result.judge = [asdict(v) for v in verdicts]
        result.outcome = "pass" if all(v.passed for v in verdicts) else "fail"
    except InfraError as exc:
        result.outcome = "infra_error"
        result.error = f"{JUDGE_OUTAGE_PREFIX}: {exc}"
    except Exception as exc:  # a judging crash is a failed run, never a crashed suite
        result.outcome = "fail"
        result.error = f"grading error {type(exc).__name__}: {exc}"
    return result


async def run_suite(
    items: list[EvalItem],
    *,
    overrides_factory: OverridesFactory,
    judge_backend: JudgeBackend | None,
    concurrency: int = 2,
    runs: int | None = None,
    infra_retry_wait_seconds: float = 0.0,
) -> list[RunResult]:
    """Run every item its approved number of times (or ``runs`` for smoke runs).

    All conversations finish before any judging starts, so judge calls never compete with the
    agent's own safety classifier and fallback model for capacity (first full run finding).
    """
    limit = asyncio.Semaphore(concurrency)

    async def bounded(item: EvalItem, index: int) -> RunResult:
        async with limit:
            outcome = await run_conversation(
                item,
                index,
                overrides_factory=overrides_factory,
                infra_retry_wait_seconds=infra_retry_wait_seconds,
            )
            logger.info("%s run %d: %s", item.item_id, index + 1, outcome.outcome)
            return outcome

    results = list(
        await asyncio.gather(
            *(
                bounded(item, index)
                for item in items
                for index in range(runs if runs is not None else runs_for(item))
            )
        )
    )
    logger.info("conversations done; judging %d runs", sum(bool(r.pending_judge) for r in results))
    return list(await asyncio.gather(*(apply_judge(r, judge_backend) for r in results)))


JUDGE_OUTAGE_PREFIX = "judge unavailable"


async def rejudge_results(
    results: list[RunResult],
    *,
    cases: list[Case],
    judge_backend: JudgeBackend,
) -> list[RunResult]:
    """Re-apply the judge to runs that ended only because the judge was unavailable.

    Their conversations finished and every deterministic check passed (the transcript is
    saved), so only the judge step is repeated; nothing else is re-run or changed.
    """
    by_case = {case.id: case for case in cases}
    for result in results:
        if result.outcome != "infra_error" or not result.error.startswith(JUDGE_OUTAGE_PREFIX):
            continue
        case = by_case.get(result.case_id)
        if case is None or not result.transcript:
            continue
        result.outcome = "pass"
        result.error = ""
        result.judge = []
        result.pending_judge = list(case.expect.judge)
    return list(await asyncio.gather(*(apply_judge(r, judge_backend) for r in results)))


def default_overrides_factory(patient: PatientPolicy) -> OverridesFactory:
    """Live agent (deployed models, live screening), plus the LLM patient for simulated cases."""

    def factory() -> AgentOverrides:
        return AgentOverrides(patient=patient)

    return factory
