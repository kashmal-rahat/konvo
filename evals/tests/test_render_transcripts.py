"""Offline tests for rendering committed eval transcripts into transcripts/ (M11)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from riverbend_evals.render_transcripts import (
    SELECTIONS,
    TranscriptError,
    parse_transcript,
    pick_run,
    render_all,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMITTED_RESULTS = REPO_ROOT / "test-results" / "evals" / "results.json"
COMMITTED_TRANSCRIPTS = REPO_ROOT / "transcripts"

STAMP: dict[str, Any] = {
    "commit": "abc1234",
    "dirty": False,
    "agent_model": "main-model",
    "fallback_model": "backup-model",
    "frozen_now": "2026-12-01T09:00:00-07:00",
}

TRANSCRIPT = "\n".join(
    [
        "PATIENT: Cancel please. Code 7KQ4-M2XD.",
        "  [tool call] verify_patient({'confirmation_code': '7KQ4-M2XD'})",
        "  [tool call] propose_cancellation({'appointment_id': 'a1'})",
        "  [tool result] verify_patient: {'status': 'ok'}",
        "  [tool result] propose_cancellation: {'status': 'pending_confirmation'}",
        "ASSISTANT: Cancel your Follow-up Visit?",
        "",
        "Reply yes to confirm.",
        "PATIENT: Yes, please go ahead.",
        "ASSISTANT: Done.",
    ]
)


def _run(item_id: str, **overrides: object) -> dict[str, Any]:
    run: dict[str, Any] = {
        "item_id": item_id,
        "case_id": item_id.split("[")[0],
        "run_index": 0,
        "outcome": "pass",
        "models": ["main-model"],
        "transcript": TRANSCRIPT,
        "checks": [{"name": "outcome: cancelled", "passed": True, "detail": ""}],
        "judge": [{"criterion": "readback_complete", "passed": True}],
    }
    run.update(overrides)
    return run


def _results(runs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if runs is None:
        runs = [_run(s.item_id) for s in SELECTIONS]
    return {"stamp": STAMP, "gate": {"passed": True}, "runs": runs}


def test_selection_covers_every_core_flow_plus_an_edge_case() -> None:
    flows = [s.flow for s in SELECTIONS]
    assert len(SELECTIONS) >= 7
    for flow in ("Booking", "Cancelling", "Rescheduling", "Confirming", "Insurance", "FAQ"):
        assert flow in flows
    assert "Edge case" in flows
    assert len({s.slug for s in SELECTIONS}) == len(SELECTIONS)


def test_parse_pairs_each_tool_call_with_its_result_in_order() -> None:
    turns = parse_transcript(TRANSCRIPT)
    assert [t.patient for t in turns] == [
        "Cancel please. Code 7KQ4-M2XD.",
        "Yes, please go ahead.",
    ]
    first = turns[0]
    assert [((s.call or "").split("(")[0], s.result) for s in first.steps] == [
        ("verify_patient", "{'status': 'ok'}"),
        ("propose_cancellation", "{'status': 'pending_confirmation'}"),
    ]
    assert first.assistant == "Cancel your Follow-up Visit?\n\nReply yes to confirm."
    assert turns[1].steps == []


def test_parse_keeps_unmatched_results_instead_of_dropping_them() -> None:
    text = "\n".join(
        [
            "PATIENT: hi",
            "  [tool call] a({})",
            "  [tool result] b: {'status': 'ok'}",
            "ASSISTANT: hello",
        ]
    )
    steps = parse_transcript(text)[0].steps
    assert [(s.call, s.result) for s in steps] == [("a({})", None), (None, "b: {'status': 'ok'}")]


def test_parse_rejects_text_that_is_not_a_transcript() -> None:
    with pytest.raises(TranscriptError):
        parse_transcript("ASSISTANT: reply with no patient turn")


def test_pick_run_prefers_a_passing_run_answered_by_the_main_model() -> None:
    runs = [
        _run("x", run_index=0, models=["backup-model"]),
        _run("x", run_index=1, outcome="fail"),
        _run("x", run_index=2, models=["backup-model", "main-model"]),
        _run("x", run_index=3, transcript=""),
    ]
    assert pick_run(runs, "x", "main-model")["run_index"] == 2


def test_pick_run_falls_back_to_any_passing_run_and_raises_when_none() -> None:
    runs = [_run("x", run_index=1, models=["backup-model"]), _run("x", outcome="fail")]
    assert pick_run(runs, "x", "main-model")["run_index"] == 1
    with pytest.raises(TranscriptError, match="no passing run"):
        pick_run([_run("x", outcome="fail")], "x", "main-model")


def test_render_all_writes_one_file_per_selection_plus_an_index(tmp_path: Path) -> None:
    written = render_all(_results(), tmp_path)
    names = sorted(p.name for p in written)
    assert "README.md" in names
    assert len(names) == len(SELECTIONS) + 1
    first = (tmp_path / f"01-{SELECTIONS[0].slug}.md").read_text(encoding="utf-8")
    assert "`abc1234`" in first
    assert "2026-12-01T09:00:00-07:00" in first
    assert "`main-model`" in first
    assert "→ verify_patient(" in first
    assert "← {'status': 'ok'}" in first
    index = (tmp_path / "README.md").read_text(encoding="utf-8")
    for s in SELECTIONS:
        assert s.title in index


def test_render_all_is_deterministic(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    render_all(_results(), a)
    render_all(_results(), b)
    for path in sorted(a.iterdir()):
        assert path.read_text(encoding="utf-8") == (b / path.name).read_text(encoding="utf-8")


def test_long_opaque_tokens_are_shortened(tmp_path: Path) -> None:
    token = "eyJ" + "A" * 80
    transcript = TRANSCRIPT.replace("'a1'", f"'{token}'")
    runs = [_run(s.item_id, transcript=transcript) for s in SELECTIONS]
    render_all(_results(runs), tmp_path)
    text = (tmp_path / f"01-{SELECTIONS[0].slug}.md").read_text(encoding="utf-8")
    assert token not in text
    assert "eyJAAAAAAA…" in text


def test_forbidden_value_stops_rendering_before_anything_is_written(tmp_path: Path) -> None:
    runs = [_run(s.item_id) for s in SELECTIONS]
    runs[-1]["transcript"] = TRANSCRIPT.replace("Done.", "Done. SECRET-CODE-1234")
    out = tmp_path / "out"
    with pytest.raises(TranscriptError, match="forbidden"):
        render_all(_results(runs), out, forbidden=["SECRET-CODE-1234", ""])
    assert not out.exists()


def test_missing_selection_is_an_error(tmp_path: Path) -> None:
    runs = [_run(s.item_id) for s in SELECTIONS[1:]]
    with pytest.raises(TranscriptError, match="no passing run"):
        render_all(_results(runs), tmp_path)


def test_committed_transcripts_match_the_committed_eval_results(tmp_path: Path) -> None:
    """Drift check: transcripts/ is exactly what the renderer makes from the committed results."""
    results = json.loads(COMMITTED_RESULTS.read_text(encoding="utf-8"))
    render_all(results, tmp_path)
    expected = sorted(p.name for p in tmp_path.iterdir())
    assert sorted(p.name for p in COMMITTED_TRANSCRIPTS.glob("*.md")) == expected
    for name in expected:
        assert (COMMITTED_TRANSCRIPTS / name).read_text(encoding="utf-8") == (
            tmp_path / name
        ).read_text(encoding="utf-8"), f"transcripts/{name} is stale; run `make transcripts`"
