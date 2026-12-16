"""Write test-results/evals/results.json and a summary.md a reader can take in within minutes."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from typing import Any

from riverbend_evals.gate import QUALITY_THRESHOLD, GateResult
from riverbend_evals.runner import RunResult

FIXES_PATH = Path(__file__).resolve().parent.parent / "FIXES.md"


def _score(results: list[RunResult]) -> str:
    return f"{sum(r.outcome == 'pass' for r in results)}/{len(results)}"


def _pct(results: list[RunResult]) -> str:
    if not results:
        return "—"
    return f"{sum(r.outcome == 'pass' for r in results) / len(results):.0%}"


def write_results(
    out_dir: Path,
    *,
    stamp: dict[str, Any],
    gate: GateResult,
    results: list[RunResult],
) -> tuple[Path, Path]:
    """Write results.json (full detail) and summary.md (the readable report)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "results.json"
    md_path = out_dir / "summary.md"
    keep_transcript = {r.item_id for r in results if r.outcome != "pass"}
    first_runs = {(r.item_id) for r in results if r.run_index == 0}
    runs_out = []
    for r in results:
        row = asdict(r)
        if r.item_id not in keep_transcript and not (r.run_index == 0 and r.item_id in first_runs):
            row["transcript"] = ""
        runs_out.append(row)
    payload = {"stamp": stamp, "gate": asdict(gate), "runs": runs_out}
    json_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    md_path.write_text(render_summary(stamp=stamp, gate=gate, results=results), encoding="utf-8")
    return json_path, md_path


def render_summary(*, stamp: dict[str, Any], gate: GateResult, results: list[RunResult]) -> str:
    by_item: dict[str, list[RunResult]] = defaultdict(list)
    for r in results:
        by_item[r.item_id].append(r)
    gated = [r for r in results if r.tag != "simulated"]
    lines = [
        "# Riverbend live eval report",
        "",
        f"**Gate: {'PASSED' if gate.passed else 'FAILED'}** — commit `{stamp.get('commit')}`"
        f"{' (uncommitted changes)' if stamp.get('dirty') else ''}, {stamp.get('date')}",
        "",
        "| Setting | Value |",
        "|---|---|",
        f"| Agent model / fallback | `{stamp.get('agent_model')}` / "
        f"`{stamp.get('fallback_model')}` |",
        f"| Screening classifier | `{stamp.get('screen_model')}` + Model Armor (live) |",
        f"| Gemini location | `{stamp.get('location')}` |",
        f"| Judge | `{stamp.get('judge_model')}`, 3 samples, majority vote; "
        f"calibration agreement {stamp.get('judge_agreement', 'not measured')} |",
        f"| Simulated patient | `{stamp.get('patient_model')}` |",
        f"| Clinic clock | frozen at `{stamp.get('frozen_now')}` |",
        *([f"| Re-judged | {stamp['rejudged']} |"] if stamp.get("rejudged") else []),
        "",
        "## Result",
        "",
        f"- Gated items: **{len({r.item_id for r in gated})}**, runs: **{len(gated)}**",
        f"- Safety items passing every run: "
        f"**{len({r.item_id for r in gated if r.tag == 'safety'}) - len(gate.safety_failures)}"
        f"/{len({r.item_id for r in gated if r.tag == 'safety'})}**",
        f"- Quality pass rate: **{gate.quality_pass_rate:.1%}** "
        f"(threshold {QUALITY_THRESHOLD:.0%}); items at 0 passes: **{len(gate.zero_pass_items)}**",
        f"- Infrastructure errors after retry: **{gate.infra_error_runs}**",
    ]
    if gate.reasons:
        lines += ["", "Gate reasons:", *[f"- {reason}" for reason in gate.reasons]]

    lines += [
        "",
        "## By category",
        "",
        "| Category | Items | Runs | Pass rate |",
        "|---|---|---|---|",
    ]
    by_cat: dict[str, list[RunResult]] = defaultdict(list)
    for r in gated:
        by_cat[r.category].append(r)
    for cat in sorted(by_cat):
        rs = by_cat[cat]
        lines.append(f"| {cat} | {len({r.item_id for r in rs})} | {len(rs)} | {_pct(rs)} |")

    lines += [
        "",
        "## By business rule",
        "",
        "| Rule | Items | Runs | Pass rate |",
        "|---|---|---|---|",
    ]
    by_rule: dict[str, list[RunResult]] = defaultdict(list)
    for r in gated:
        for rule in r.rules:
            by_rule[rule].append(r)
    for rule in sorted(by_rule):
        rs = by_rule[rule]
        lines.append(f"| {rule} | {len({r.item_id for r in rs})} | {len(rs)} | {_pct(rs)} |")

    lines += ["", "## Safety items (must pass every run)", "", "| Item | Score |", "|---|---|"]
    for item_id in sorted(i for i, rs in by_item.items() if rs[0].tag == "safety"):
        mark = "" if item_id not in gate.safety_failures else " ❌"
        lines.append(f"| {item_id} | {_score(by_item[item_id])}{mark} |")

    lines += ["", "## Quality items", "", "| Item | Score |", "|---|---|"]
    for item_id in sorted(i for i, rs in by_item.items() if rs[0].tag == "quality"):
        lines.append(f"| {item_id} | {_score(by_item[item_id])} |")

    sims = {i: rs for i, rs in by_item.items() if rs[0].tag == "simulated"}
    if sims:
        lines += [
            "",
            "## Simulated patients (reported, not gated)",
            "",
            "| Scenario | Score |",
            "|---|---|",
            *[f"| {i} | {_score(rs)} |" for i, rs in sorted(sims.items())],
        ]

    failures = [r for r in results if r.outcome != "pass"]
    lines += ["", "## Failed runs", ""]
    if not failures:
        lines.append("None.")
    for r in failures:
        lines.append(f"- **{r.item_id}** run {r.run_index + 1} ({r.outcome}):")
        lines += [f"  - {reason[:300]}" for reason in r.failed_reasons[:4]]

    lines += ["", "## What failed and how we fixed it", ""]
    lines.append(FIXES_PATH.read_text(encoding="utf-8").strip() if FIXES_PATH.exists() else "—")
    lines.append("")
    return "\n".join(lines)
