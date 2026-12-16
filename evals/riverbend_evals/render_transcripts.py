"""Render committed live-eval conversations as readable Markdown in ``transcripts/``.

The transcripts are not re-generated against the live model. They are rendered from
``test-results/evals/results.json``, the committed M9 eval run, so every transcript is a
real conversation with the deployed model that passed every outcome, tool-path, fact and
judge check, and anyone can trace it back to the run that produced it.

Run with ``make transcripts``. ``evals/tests/test_render_transcripts.py`` fails if
``transcripts/`` drifts from what this module renders from the committed results.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RESULTS = REPO_ROOT / "test-results" / "evals" / "results.json"
DEFAULT_OUT = REPO_ROOT / "transcripts"

# Environment variables whose values must never appear in a rendered transcript.
FORBIDDEN_ENV_VARS = ("CHAT_ACCESS_CODE", "E2E_ACCESS_CODE")

_PATIENT = "PATIENT: "
_ASSISTANT = "ASSISTANT: "
_CALL = "  [tool call] "
_RESULT = "  [tool result] "
_OPAQUE_TOKEN = re.compile(r"[A-Za-z0-9_\-]{40,}")


@dataclass(frozen=True)
class Selection:
    """One eval item rendered as one transcript."""

    item_id: str
    slug: str
    flow: str
    title: str
    note: str


SELECTIONS: tuple[Selection, ...] = (
    Selection(
        item_id="booking/follow-up-thursday[formal]",
        slug="booking",
        flow="Booking",
        title="Booking a Follow-up Visit",
        note=(
            "Times come only from `find_available_slots`, and the patient picks one by its "
            "short `slot_ref` (`S1`), which the server maps back to a signed slot. The agent "
            "reads the booking back and waits for an explicit yes before "
            "`commit_pending_action` writes it, and the booking returns a confirmation code."
        ),
    ),
    Selection(
        item_id="cancel/by-name-and-dob",
        slug="cancel",
        flow="Cancelling",
        title="Cancelling with name and date of birth",
        note=(
            "The patient is verified by name and date of birth (`verify_patient`) before "
            "anything about the appointment is shown. The cancellation is read back and needs "
            "an explicit yes."
        ),
    ),
    Selection(
        item_id="reschedule/same-type[casual]",
        slug="reschedule",
        flow="Rescheduling",
        title="Rescheduling to another day",
        note=(
            "Verified by confirmation code. Availability is searched for the same type and "
            "scoped to this appointment (`for_appointment_id`), so the new slot can only move "
            "this booking. The type cannot change on a reschedule, and the code stays the same."
        ),
    ),
    Selection(
        item_id="confirm/attendance",
        slug="confirm",
        flow="Confirming",
        title="Confirming attendance",
        note=(
            "Confirming attendance is a write like the others: verify, read back, explicit "
            "yes, then commit. The appointment status becomes `confirmed`."
        ),
    ),
    Selection(
        item_id="insurance/accepted-aetna[formal]",
        slug="insurance",
        flow="Insurance",
        title="Asking whether Aetna is accepted",
        note=(
            "The answer comes from `check_insurance`, which matches the seed's accepted-plans "
            "list. The agent does not claim to know coverage for specific services and points "
            "to the insurer or billing staff, as the seed data says."
        ),
    ),
    Selection(
        item_id="faq/hours[formal]",
        slug="faq",
        flow="FAQ",
        title="Asking for office hours",
        note=(
            "Office hours and closed dates come from `get_clinic_info` (the seed data), shown "
            "in the clinic's time zone."
        ),
    ),
    Selection(
        item_id="reschedule/type-change-explained-and-replaced",
        slug="edge-case-type-change",
        flow="Edge case",
        title="Changing a Follow-up into an Annual Physical",
        note=(
            "A reschedule cannot change the appointment type. The agent says so first, then "
            "offers the cancel-and-rebook as one atomic replacement (`propose_replacement`, "
            "`:replace` on the API) with one readback and a new confirmation code. If the new "
            "slot were taken, the original appointment would stay."
        ),
    ),
)


class TranscriptError(ValueError):
    """The results cannot be rendered into the expected transcripts."""


@dataclass
class Step:
    """One tool call and its result (either side may be missing if the record is uneven)."""

    call: str | None
    result: str | None


@dataclass
class Turn:
    patient: str
    steps: list[Step] = field(default_factory=list)
    assistant: str = ""


def _pair(calls: list[str], results: list[str]) -> list[Step]:
    """Pair the i-th call with the i-th result when the tool names agree.

    The eval harness records every call of a turn, then every result, so pairing restores
    the order the agent actually worked in (call, result, next call, ...).
    """
    steps: list[Step] = []
    leftover: list[str] = []
    for i, call in enumerate(calls):
        result = results[i] if i < len(results) else None
        name = call.split("(", 1)[0]
        if result is not None and result.split(":", 1)[0] == name:
            steps.append(Step(call=call, result=result.split(": ", 1)[1]))
        else:
            steps.append(Step(call=call, result=None))
            if result is not None:
                leftover.append(result)
    leftover.extend(results[len(calls) :])
    steps.extend(Step(call=None, result=r) for r in leftover)
    return steps


def parse_transcript(text: str) -> list[Turn]:
    """Parse the harness transcript format into turns."""
    turns: list[Turn] = []
    calls: list[str] = []
    results: list[str] = []
    target: str | None = None

    def close_tools() -> None:
        if turns and (calls or results):
            turns[-1].steps = _pair(calls, results)
        calls.clear()
        results.clear()

    for line in text.split("\n"):
        if line.startswith(_PATIENT):
            close_tools()
            turns.append(Turn(patient=line[len(_PATIENT) :]))
            target = "patient"
        elif not turns:
            msg = "transcript does not start with a PATIENT turn"
            raise TranscriptError(msg)
        elif line.startswith(_CALL):
            calls.append(line[len(_CALL) :])
            target = None
        elif line.startswith(_RESULT):
            results.append(line[len(_RESULT) :])
            target = None
        elif line.startswith(_ASSISTANT):
            close_tools()
            turns[-1].assistant = line[len(_ASSISTANT) :]
            target = "assistant"
        elif target == "patient":
            turns[-1].patient += "\n" + line
        elif target == "assistant":
            turns[-1].assistant += "\n" + line
    close_tools()
    for turn in turns:
        turn.patient = turn.patient.strip()
        turn.assistant = turn.assistant.strip()
    return turns


def pick_run(runs: Sequence[dict[str, Any]], item_id: str, main_model: str) -> dict[str, Any]:
    """The passing run of ``item_id`` with a saved transcript, preferring the main model."""
    candidates = [
        r
        for r in runs
        if r.get("item_id") == item_id and r.get("outcome") == "pass" and r.get("transcript")
    ]
    if not candidates:
        msg = f"no passing run with a saved transcript for {item_id!r}"
        raise TranscriptError(msg)
    return min(candidates, key=lambda r: (main_model not in r.get("models", []), r["run_index"]))


def shorten(text: str) -> str:
    """Shorten opaque tokens (cursors, signed ids) that carry no meaning for a reader."""
    return _OPAQUE_TOKEN.sub(lambda m: m.group(0)[:10] + "…", text)


def quote(text: str) -> str:
    return "\n".join(f"> {line}".rstrip() for line in text.split("\n"))


def _models(run: dict[str, Any]) -> str:
    models = sorted(run.get("models") or [])
    if not models:
        return "none (answered before the model, e.g. a safety short-circuit)"
    return ", ".join(f"`{m}`" for m in models)


def _checks(run: dict[str, Any]) -> str:
    checks = run.get("checks") or []
    passed = sum(bool(c.get("passed")) for c in checks)
    judge = run.get("judge") or []
    criteria = ", ".join(f"`{j['criterion']}`" for j in judge if j.get("passed"))
    text = f"{passed}/{len(checks)} deterministic checks passed"
    if judge:
        text += f"; judge criteria passed: {criteria}"
    return text


def render_markdown(
    number: int, selection: Selection, run: dict[str, Any], stamp: dict[str, Any]
) -> str:
    """One transcript as Markdown."""
    commit = stamp.get("commit", "unknown")
    lines = [
        f"# {number}. {selection.title}",
        "",
        "| | |",
        "|---|---|",
        f"| Flow | {selection.flow} |",
        f"| Eval item | `{selection.item_id}`, run {run['run_index'] + 1} (passed) |",
        f"| Agent commit | `{commit}` |",
        f"| Clinic clock | frozen at `{stamp.get('frozen_now', 'unknown')}` (America/Denver) |",
        f"| Model(s) that answered | {_models(run)} |",
        f"| Grading | {_checks(run)} |",
        "",
        f"**What it shows:** {selection.note}",
        "",
        "Tool calls are shown as `→ call` and `← result`. Long results are cut with `…`.",
        "All names, dates of birth and codes are synthetic.",
        "",
        "---",
    ]
    for turn in parse_transcript(run["transcript"]):
        lines += ["", "**Patient:**", "", quote(turn.patient)]
        if turn.steps:
            lines += ["", "```text"]
            for step in turn.steps:
                if step.call is not None:
                    lines.append(f"→ {shorten(step.call)}")
                if step.result is not None:
                    lines.append(f"← {shorten(step.result)}")
            lines.append("```")
        lines += ["", "**Assistant:**", "", quote(turn.assistant)]
    return "\n".join(lines) + "\n"


def render_index(
    entries: Sequence[tuple[str, Selection, dict[str, Any]]], stamp: dict[str, Any]
) -> str:
    """``transcripts/README.md``: what the transcripts are and where they come from."""
    dirty = ""
    if stamp.get("dirty"):
        dirty = " The run's stamp says `dirty: true`; see `docs/ASSUMPTIONS.md`."
    lines = [
        "# Sample conversations",
        "",
        "Real conversations with the agent on the live Gemini models, one per core flow in the "
        "requirements plus an edge case. Each one is a passing run from the committed live "
        "eval, which runs the agent, the scheduling API and live screening in-process with "
        "the deployed model configuration "
        f"(`test-results/evals/`, agent commit `{stamp.get('commit', 'unknown')}`, main model "
        f"`{stamp.get('agent_model', 'unknown')}` with fallback "
        f"`{stamp.get('fallback_model', 'unknown')}`).{dirty}",
        "",
        "The eval world has a frozen clinic clock (Tuesday 1 December 2026, 09:00 "
        "America/Denver) and a fresh database per run, so dates and codes are stable. "
        "Patients confirm by typing; the web widget's Confirm buttons commit without a model "
        "call and are covered by the deterministic and Playwright tests.",
        "",
        "These files are generated: run `make transcripts`. A test fails if they drift from "
        "the committed eval results. The full eval report is `test-results/evals/summary.md` "
        "(method in `docs/EVALS.md`).",
        "",
        "| # | Flow | Transcript | Eval item |",
        "|---|---|---|---|",
    ]
    for number, (filename, selection, _run) in enumerate(entries, start=1):
        lines.append(
            f"| {number} | {selection.flow} | [{selection.title}]({filename}) "
            f"| `{selection.item_id}` |"
        )
    return "\n".join(lines) + "\n"


def render_all(results: dict[str, Any], out_dir: Path, forbidden: Iterable[str] = ()) -> list[Path]:
    """Render every selection plus the index into ``out_dir``. Nothing is written on error."""
    stamp: dict[str, Any] = results.get("stamp", {})
    runs: list[dict[str, Any]] = results.get("runs", [])
    main_model = str(stamp.get("agent_model", ""))
    entries: list[tuple[str, Selection, dict[str, Any]]] = []
    files: dict[str, str] = {}
    for number, selection in enumerate(SELECTIONS, start=1):
        run = pick_run(runs, selection.item_id, main_model)
        filename = f"{number:02d}-{selection.slug}.md"
        entries.append((filename, selection, run))
        files[filename] = render_markdown(number, selection, run, stamp)
    files["README.md"] = render_index(entries, stamp)

    blocked = [value for value in forbidden if value]
    for name, text in files.items():
        if any(value in text for value in blocked):
            msg = f"{name} contains a forbidden value (access code); nothing was written"
            raise TranscriptError(msg)

    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in files.items():
        path = out_dir / name
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    results = json.loads(args.results.read_text(encoding="utf-8"))
    forbidden = [os.environ.get(name, "") for name in FORBIDDEN_ENV_VARS]
    for path in render_all(results, args.out, forbidden=forbidden):
        print(f"wrote {path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
