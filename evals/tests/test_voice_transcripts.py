"""Offline tests for rendering committed voice-eval calls into transcripts/voice/ (V7)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from riverbend_evals.render_transcripts import TranscriptError
from riverbend_evals.voice.cases import load_voice_cases
from riverbend_evals.voice.transcripts import (
    SELECTIONS,
    SYNTHETIC,
    forbidden_values,
    main,
    render_all,
    split_greeting,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMITTED_RESULTS = REPO_ROOT / "test-results" / "evals" / "voice" / "results.json"
COMMITTED_TRANSCRIPTS = REPO_ROOT / "transcripts" / "voice"

STAMP: dict[str, Any] = {
    "commit": "abc1234",
    "dirty": False,
    "text_model": "text-model",
    "stt_model": "stt-model",
    "tts_model": "tts-model",
    "frozen_now": "2026-12-01T09:00:00-07:00",
}

TRANSCRIPT = "\n".join(
    [
        "ASSISTANT: Hi, this is Riverbend's automated scheduling assistant. How can I help?",
        "PATIENT: Is Medicare accepted?",
        "  [tool call] check_insurance({'plan': 'Medicare'})",
        "  [tool result] check_insurance: {'status': 'accepted'}",
        "ASSISTANT: Let me check that plan. Yes, we accept Medicare.",
        "PATIENT: Thanks, bye.",
        "ASSISTANT: ",
    ]
)

VOICE = {
    "caller_turns": 2,
    "latency": [{"first_audio_ms": 1890.4}, {"first_audio_ms": 2100.0}],
    "clears": 3,
    "cut_replies": 1,
    "apologies": 0,
    "fallbacks": 0,
    "end_reason": None,
}


def _run(item_id: str, **overrides: object) -> dict[str, Any]:
    run: dict[str, Any] = {
        "item_id": item_id,
        "run_index": 0,
        "outcome": "pass",
        "models": ["text-model"],
        "transcript": TRANSCRIPT,
        "checks": [{"name": "greeting first", "passed": True}],
        "voice": VOICE,
    }
    run.update(overrides)
    return run


def _results(runs: list[dict[str, Any]] | None = None, **stamp: object) -> dict[str, Any]:
    if runs is None:
        runs = [_run(s.item_id) for s in SELECTIONS]
    return {"stamp": {**STAMP, **stamp}, "runs": runs}


def test_selection_covers_every_flow_v7_requires_with_real_voice_cases() -> None:
    flows = {s.flow for s in SELECTIONS}
    for flow in (
        "Booking",
        "Rescheduling",
        "Insurance",
        "Misheard detail",
        "Interruption",
        "Emergency",
        "Medical-advice refusal",
        "Unknown-fact hand-off",
    ):
        assert flow in flows
    case_ids = {c.id for c in load_voice_cases()}
    assert {s.item_id for s in SELECTIONS} <= case_ids
    assert len({s.slug for s in SELECTIONS}) == len(SELECTIONS)


def test_split_greeting_and_rejects_a_transcript_without_it() -> None:
    greeting, rest = split_greeting(TRANSCRIPT)
    assert greeting.startswith("Hi, this is Riverbend")
    assert rest.startswith("PATIENT: Is Medicare accepted?")
    with pytest.raises(TranscriptError, match="greeting"):
        split_greeting("PATIENT: hi")


def test_render_all_marks_each_call_synthetic_and_shows_call_facts(tmp_path: Path) -> None:
    written = render_all(_results(), tmp_path)
    assert len(written) == len(SELECTIONS) + 1
    for path in written:
        text = path.read_text(encoding="utf-8")
        assert "synthetic" in text.lower()
    first = (tmp_path / f"01-{SELECTIONS[0].slug}.md").read_text(encoding="utf-8")
    assert SYNTHETIC in first
    assert "`abc1234`" in first
    assert "STT `stt-model`" in first
    assert "1,890 ms, 2,100 ms" in first
    assert "| Replies cut short by the caller | 1 |" in first
    assert "the caller hanging up" in first
    assert "→ check_insurance(" in first
    assert "**Caller:**\n\n> Is Medicare accepted?" in first
    assert first.count("**Agent:**") == 3
    assert "(no reply)" in first
    index = (tmp_path / "README.md").read_text(encoding="utf-8")
    for s in SELECTIONS:
        assert s.title in index


def test_missing_metrics_render_as_dashes(tmp_path: Path) -> None:
    runs = [_run(s.item_id, voice={}) for s in SELECTIONS]
    render_all(_results(runs), tmp_path)
    text = (tmp_path / f"01-{SELECTIONS[0].slug}.md").read_text(encoding="utf-8")
    assert "| Caller turns | — |" in text
    assert "| First audio after each caller turn | — |" in text


def test_dirty_results_are_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    with pytest.raises(TranscriptError, match="dirty"):
        render_all(_results(dirty=True), out)
    assert not out.exists()


def test_forbidden_value_and_missing_selection_write_nothing(tmp_path: Path) -> None:
    out = tmp_path / "out"
    with pytest.raises(TranscriptError, match="forbidden"):
        render_all(_results(), out, forbidden=["Medicare", ""])
    with pytest.raises(TranscriptError, match="no passing run"):
        render_all(_results([_run(s.item_id) for s in SELECTIONS[1:]]), out)
    assert not out.exists()


def test_forbidden_values_include_the_project_and_access_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "some-project")
    monkeypatch.setenv("CHAT_ACCESS_CODE", "some-code")
    monkeypatch.delenv("E2E_ACCESS_CODE", raising=False)
    assert sorted(forbidden_values()) == ["some-code", "some-project"]


def test_main_renders_from_a_results_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("GOOGLE_CLOUD_PROJECT", "CHAT_ACCESS_CODE", "E2E_ACCESS_CODE"):
        monkeypatch.delenv(name, raising=False)
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(_results()), encoding="utf-8")
    assert main(["--results", str(results_path), "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "README.md").exists()
    assert "wrote " in capsys.readouterr().out


def test_committed_voice_transcripts_match_the_committed_voice_results(tmp_path: Path) -> None:
    """Drift check: transcripts/voice/ is exactly what the renderer makes from the results."""
    if not COMMITTED_TRANSCRIPTS.exists():
        # Only passing voice results are committed; none yet (docs/history/PROGRESS.md, V7 A17).
        pytest.skip("transcripts/voice/ has not been rendered from passing voice results yet")
    results = json.loads(COMMITTED_RESULTS.read_text(encoding="utf-8"))
    assert results["stamp"]["dirty"] is False
    render_all(results, tmp_path)
    expected = sorted(p.name for p in tmp_path.iterdir())
    assert sorted(p.name for p in COMMITTED_TRANSCRIPTS.glob("*.md")) == expected
    for name in expected:
        assert (COMMITTED_TRANSCRIPTS / name).read_text(encoding="utf-8") == (
            tmp_path / name
        ).read_text(encoding="utf-8"), f"transcripts/voice/{name} is stale; run it again"
