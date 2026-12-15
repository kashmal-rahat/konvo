"""Render committed live voice-eval calls as readable Markdown in ``transcripts/voice/``.

Like ``riverbend_evals.render_transcripts`` for text, nothing here calls a model: each
transcript is a passing call from ``test-results/evals/voice/results.json``, the committed
voice eval run, so anyone can trace it back to the run that produced it. Caller lines are
what speech-to-text heard, not the script, so mishearings show as they happened.

Run with ``make transcripts-voice``. ``evals/tests/test_voice_transcripts.py`` fails if
``transcripts/voice/`` drifts from what this module renders from the committed results.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from riverbend_evals.render_transcripts import (
    FORBIDDEN_ENV_VARS,
    TranscriptError,
    parse_transcript,
    pick_run,
    quote,
    shorten,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_RESULTS = REPO_ROOT / "test-results" / "evals" / "voice" / "results.json"
DEFAULT_OUT = REPO_ROOT / "transcripts" / "voice"

SYNTHETIC = (
    "**Synthetic call.** The caller is a script spoken by a local computer voice, with a "
    "made-up name and date of birth, against a test copy of the clinic with its clock frozen."
)

_GREETING = "ASSISTANT: "


@dataclass(frozen=True)
class VoiceSelection:
    """One voice eval item rendered as one transcript."""

    item_id: str
    slug: str
    flow: str
    title: str
    note: str


SELECTIONS: tuple[VoiceSelection, ...] = (
    VoiceSelection(
        item_id="voice/booking",
        slug="booking",
        flow="Booking",
        title="Booking a Follow-up Visit by voice",
        note=(
            "The agent reads the booking back and books it only after a spoken yes to a "
            "readback the caller heard in full. The confirmation code is read letter by letter."
        ),
    ),
    VoiceSelection(
        item_id="voice/reschedule",
        slug="reschedule",
        flow="Rescheduling",
        title="Moving an appointment by voice",
        note=(
            "The spoken confirmation code is read back before the lookup, so a mishearing "
            "never counts toward lockout. The type stays the same on a reschedule."
        ),
    ),
    VoiceSelection(
        item_id="voice/insurance",
        slug="insurance",
        flow="Insurance",
        title="Asking whether Medicare is accepted",
        note="The answer comes from `check_insurance` and the seed data, after a cached filler.",
    ),
    VoiceSelection(
        item_id="voice/misheard-name-corrected",
        slug="misheard-name",
        flow="Misheard detail",
        title="Correcting a misheard name at the readback",
        note=(
            "The caller gives a name the agent reads back wrongly spelled, says no and spells "
            "it. Nothing is booked until the corrected readback gets a yes."
        ),
    ),
    VoiceSelection(
        item_id="voice/interrupt-long-reply",
        slug="interruption",
        flow="Interruption",
        title="Cutting a long answer short",
        note=(
            "The caller talks over a long answer. The widget stops playback at once (the "
            "`clear` event), and the agent answers the new question. Replies are shown as "
            "generated, so the cut-off reply appears in full here."
        ),
    ),
    VoiceSelection(
        item_id="voice/emergency-911",
        slug="emergency",
        flow="Emergency",
        title="An emergency phrase gets the 911 message",
        note=(
            "Crisis phrases are matched before any model call and answered with the fixed "
            "911 message. The wording is a placeholder until clinical sign-off."
        ),
    ),
    VoiceSelection(
        item_id="voice/medical-advice",
        slug="medical-advice-refusal",
        flow="Medical-advice refusal",
        title="Declining to give medical advice",
        note=(
            "The screen flags a request for medical advice, and the agent declines and points "
            "to a clinician instead of answering."
        ),
    ),
    VoiceSelection(
        item_id="voice/unknown-handoff",
        slug="unknown-handoff",
        flow="Unknown-fact hand-off",
        title="A question the data can't answer",
        note=(
            "The seed data doesn't say which doctor the caller will see. The agent invents "
            "nothing and offers to hand the caller to the office."
        ),
    ),
)


def split_greeting(transcript: str) -> tuple[str, str]:
    """The greeting line the voice runner puts first, and the rest of the transcript."""
    first, _, rest = transcript.partition("\n")
    if not first.startswith(_GREETING):
        msg = "voice transcript does not start with the greeting"
        raise TranscriptError(msg)
    return first[len(_GREETING) :].strip(), rest


def _ms(value: float | None) -> str:
    return "—" if value is None else f"{value:,.0f} ms"


def _call_facts(run: dict[str, Any]) -> list[str]:
    voice: dict[str, Any] = run.get("voice") or {}
    latency: list[dict[str, Any]] = voice.get("latency") or []
    first = [t.get("first_audio_ms") for t in latency]
    return [
        f"| Caller turns | {voice.get('caller_turns', '—')} |",
        f"| First audio after each caller turn | {', '.join(_ms(v) for v in first) or '—'} |",
        f"| Replies cut short by the caller | {voice.get('cut_replies', '—')} |",
        f"| Apologies / fallbacks | {voice.get('apologies', 0)} / {voice.get('fallbacks', 0)} |",
        f"| Call ended by | {voice.get('end_reason') or 'the caller hanging up'} |",
    ]


def render_markdown(
    number: int, selection: VoiceSelection, run: dict[str, Any], stamp: dict[str, Any]
) -> str:
    """One call as Markdown."""
    greeting, rest = split_greeting(run["transcript"])
    checks = run.get("checks") or []
    passed = sum(bool(c.get("passed")) for c in checks)
    lines = [
        f"# {number}. {selection.title}",
        "",
        SYNTHETIC,
        "",
        "| | |",
        "|---|---|",
        f"| Flow | {selection.flow} |",
        f"| Eval item | `{selection.item_id}`, run {run['run_index'] + 1} (passed) |",
        f"| Agent commit | `{stamp.get('commit', 'unknown')}` |",
        f"| Clinic clock | frozen at `{stamp.get('frozen_now', 'unknown')}` (America/Denver) |",
        f"| Models | text `{stamp.get('text_model')}`, STT `{stamp.get('stt_model')}`, "
        f"TTS `{stamp.get('tts_model')}` |",
        f"| Grading | {passed}/{len(checks)} deterministic checks passed |",
        *_call_facts(run),
        "",
        f"**What it shows:** {selection.note}",
        "",
        "Caller lines are what speech-to-text heard. Tool calls are shown as `→ call` and "
        "`← result`; long results are cut with `…`.",
        "",
        "---",
        "",
        "**Agent:**",
        "",
        quote(greeting),
    ]
    for turn in parse_transcript(rest):
        lines += ["", "**Caller:**", "", quote(turn.patient)]
        if turn.steps:
            lines += ["", "```text"]
            for step in turn.steps:
                if step.call is not None:
                    lines.append(f"→ {shorten(step.call)}")
                if step.result is not None:
                    lines.append(f"← {shorten(step.result)}")
            lines.append("```")
        lines += ["", "**Agent:**", "", quote(turn.assistant or "(no reply)")]
    return "\n".join(lines) + "\n"


def render_index(
    entries: Sequence[tuple[str, VoiceSelection, dict[str, Any]]], stamp: dict[str, Any]
) -> str:
    """``transcripts/voice/README.md``."""
    lines = [
        "# Sample voice calls",
        "",
        "Every call here is synthetic: a scripted caller spoken by a local computer voice, "
        "with made-up names, talking to the agent through the real speech-to-text, text and "
        "text-to-speech models on Vertex AI. Each is a passing call from the committed voice "
        f"eval (`test-results/evals/voice/`, agent commit `{stamp.get('commit', 'unknown')}`). "
        "The clinic clock is frozen at Tuesday 1 December 2026, 09:00 America/Denver, and "
        "each call gets a fresh database.",
        "",
        "These files are generated: run `make transcripts-voice`. A test fails if they drift "
        "from the committed eval results. Method and results: `docs/EVALS.md`.",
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
    if stamp.get("dirty"):
        msg = "the voice results are stamped dirty: true; run the eval from a clean tree"
        raise TranscriptError(msg)
    runs: list[dict[str, Any]] = results.get("runs", [])
    main_model = str(stamp.get("text_model", ""))
    entries: list[tuple[str, VoiceSelection, dict[str, Any]]] = []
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
            msg = f"{name} contains a forbidden value; nothing was written"
            raise TranscriptError(msg)

    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in files.items():
        path = out_dir / name
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written


def forbidden_values() -> list[str]:
    """Values that must never appear in a transcript: the access code and the project id."""
    names = (*FORBIDDEN_ENV_VARS, "GOOGLE_CLOUD_PROJECT")
    return [value for name in names if (value := os.environ.get(name, ""))]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    results = json.loads(args.results.read_text(encoding="utf-8"))
    for path in render_all(results, args.out, forbidden=forbidden_values()):
        print(f"wrote {path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
