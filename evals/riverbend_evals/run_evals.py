"""``make evals`` entry point: run the live suite, apply the gate, write the report.

Examples (environment from ``.env``; see docs/EVALS.md):
    uv run python -m riverbend_evals.run_evals                     # full suite
    uv run python -m riverbend_evals.run_evals --only booking/ --runs 1   # smoke subset
    uv run python -m riverbend_evals.run_evals calibrate            # judge vs human labels
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from riverbend_agent.clock import SystemClock
from riverbend_evals.cases import EvalItem, expand_items, load_cases
from riverbend_evals.gate import evaluate_gate
from riverbend_evals.harness import eval_agent_settings, require_live_screening
from riverbend_evals.judge import GeminiJsonBackend, JudgeAnswer, calibrate, load_labels
from riverbend_evals.report import write_results
from riverbend_evals.runner import (
    RunResult,
    default_overrides_factory,
    rejudge_results,
    run_suite,
)
from riverbend_evals.simulate import LlmPatient, patient_model
from riverbend_evals.world import FROZEN_NOW

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = REPO_ROOT / "test-results" / "evals"


def _git(*args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed git arguments, no shell
        ["git", *args],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()


def build_stamp(out_dir: Path) -> dict[str, Any]:
    """Commit, models, location, judge agreement and date for the report header."""
    settings = eval_agent_settings()
    calibration = out_dir / "calibration.json"
    agreement = "not measured"
    if calibration.exists():
        data = json.loads(calibration.read_text(encoding="utf-8"))
        agreement = f"{data['agreement']:.0%} of {data['total']} labels"
    return {
        "commit": _git("rev-parse", "--short", "HEAD"),
        "dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
        "date": SystemClock().now().isoformat(timespec="seconds"),
        "agent_model": settings.agent_model,
        "fallback_model": settings.agent_fallback_model,
        "screen_model": settings.screen_model,
        "location": settings.google_cloud_location,
        "judge_model": os.environ.get("EVAL_JUDGE_MODEL", "gemini-3.5-flash-lite"),
        "patient_model": patient_model(),
        "judge_agreement": agreement,
        "frozen_now": FROZEN_NOW.isoformat(),
    }


def judge_backend_from_env() -> GeminiJsonBackend:
    """The judge, paced for a burst of judging after all conversations: at most 2 calls at a
    time and 6 attempts with an 8 s backoff base (the second full run hit 429 bursts)."""
    backend = GeminiJsonBackend(schema=JudgeAnswer, concurrency=2, backoff_seconds=8.0)
    backend.ATTEMPTS = 6
    return backend


def select(items: list[EvalItem], patterns: list[str]) -> list[EvalItem]:
    """Keep items whose id contains, or glob-matches, any pattern (all items if none)."""
    if not patterns:
        return items
    return [
        item
        for item in items
        if any(p in item.item_id or fnmatch.fnmatch(item.item_id, p) for p in patterns)
    ]


async def _run(args: argparse.Namespace) -> int:
    settings = eval_agent_settings()
    require_live_screening(settings)
    items = select(expand_items(load_cases()), args.only)
    if not items:
        print("No eval items matched.", file=sys.stderr)
        return 2
    judge_backend = judge_backend_from_env()
    patient = LlmPatient(GeminiJsonBackend(model=patient_model(), concurrency=args.concurrency))
    results = await run_suite(
        items,
        overrides_factory=default_overrides_factory(patient),
        judge_backend=judge_backend,
        concurrency=args.concurrency,
        runs=args.runs,
        infra_retry_wait_seconds=30.0,
    )
    gate = evaluate_gate([r.to_record() for r in results])
    out_dir = Path(args.out)
    json_path, md_path = write_results(
        out_dir, stamp=build_stamp(out_dir), gate=gate, results=results
    )
    verdict = "PASSED" if gate.passed else "FAILED"
    print(f"Gate {verdict}: {'; '.join(gate.reasons) or 'all thresholds met'}")
    print(f"Report: {md_path}\nDetails: {json_path}")
    if args.runs is not None:
        print("Note: --runs overrides the approved repeats; this is not a gated run.")
        return 0
    return 0 if gate.passed else 1


async def _rejudge(args: argparse.Namespace) -> int:
    """Re-judge runs that ended only because the judge was rate-limited, from saved results."""
    out_dir = Path(args.out)
    payload = json.loads((out_dir / "results.json").read_text(encoding="utf-8"))
    results = [RunResult(**row) for row in payload["runs"]]
    results = await rejudge_results(
        results, cases=load_cases(), judge_backend=judge_backend_from_env()
    )
    gate = evaluate_gate([r.to_record() for r in results])
    stamp = dict(payload["stamp"])
    stamp["rejudged"] = (
        f"{SystemClock().now().isoformat(timespec='seconds')}: judge outages re-judged from the "
        "saved transcripts; conversations and deterministic checks unchanged"
    )
    _, md_path = write_results(out_dir, stamp=stamp, gate=gate, results=results)
    verdict = "PASSED" if gate.passed else "FAILED"
    print(f"Gate {verdict}: {'; '.join(gate.reasons) or 'all thresholds met'}")
    print(f"Report: {md_path}")
    return 0 if gate.passed else 1


async def _calibrate(args: argparse.Namespace) -> int:
    labels = load_labels()
    report = await calibrate(judge_backend_from_env(), labels)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "calibration.json").write_text(
        json.dumps(
            {
                "agreement": report.agreement,
                "total": report.total,
                "disagreements": report.disagreements,
                "judge_model": os.environ.get("EVAL_JUDGE_MODEL", "gemini-3.5-flash-lite"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Judge agreement: {report.agreement:.0%} on {report.total} labels")
    for label_id, expected, reasons in report.disagreements:
        print(f"  DISAGREE {label_id}: expected {expected}; judge said {reasons}")
    return 0 if report.agreement >= 0.9 else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", nargs="?", default="run", choices=["run", "calibrate", "rejudge"]
    )
    parser.add_argument("--only", action="append", default=[], help="item id substring or glob")
    parser.add_argument("--runs", type=int, default=None, help="override repeats (smoke runs)")
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    runner = {"calibrate": _calibrate, "rejudge": _rejudge}.get(args.command, _run)
    sys.exit(asyncio.run(runner(args)))


if __name__ == "__main__":  # pragma: no cover
    main()
