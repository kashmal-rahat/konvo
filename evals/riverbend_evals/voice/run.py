"""``make evals-voice`` entry point: live voice eval on Vertex AI, gate and report.

Examples (environment from ``.env``; see docs/EVALS.md "Voice eval"):
    uv run python -m riverbend_evals.voice.run --tag safety            # safety cases first
    uv run python -m riverbend_evals.voice.run --skip-tag safety --merge   # then the rest
    uv run python -m riverbend_evals.voice.run --only voice/booking --runs 1   # smoke

Run it only from a clean, committed tree: results stamped ``dirty: true`` are never committed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

from riverbend_agent.client.screening import build_default_screeners
from riverbend_agent.clock import SystemClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.voice import (
    PhraseBank,
    build_voice_stt,
    build_voice_text_model,
    build_voice_tts,
)
from riverbend_contracts import SeedData
from riverbend_evals.cases import EvalItem
from riverbend_evals.harness import eval_agent_settings, require_live_screening
from riverbend_evals.judge import SEED_PATH
from riverbend_evals.run_evals import REPO_ROOT, _git, judge_backend_from_env, select
from riverbend_evals.voice.audio import CallerVoice
from riverbend_evals.voice.call import TURN_INTERVAL_SECONDS, VoiceDeps
from riverbend_evals.voice.cases import load_voice_cases, voice_items
from riverbend_evals.voice.report import write_voice_results
from riverbend_evals.voice.runner import LogSink, VoiceRunResult, run_voice_suite
from riverbend_evals.world import FROZEN_NOW

DEFAULT_OUT = REPO_ROOT / "test-results" / "evals" / "voice"


def stt_vocabulary() -> list[str]:
    """Appointment type names and accepted plans, as the gateway passes to the STT model."""
    seed = SeedData.model_validate(json.loads(SEED_PATH.read_text(encoding="utf-8")))
    return [
        *(t.name for t in seed.appointment_types),
        *seed.insurance.accepted_plans,
    ]


def build_deps(settings: AgentSettings) -> VoiceDeps:
    """Process-shared live clients, built as the gateway builds them (V4.2 ``VoiceRuntime``)."""
    tts = build_voice_tts(settings)
    bank = PhraseBank(tts, min_interval_seconds=settings.voice_phrase_bank_min_interval_seconds)
    bank.start_loading()
    classifier, armor = build_default_screeners(settings)
    text_model = build_voice_text_model(settings)
    return VoiceDeps(
        settings=settings,
        stt=build_voice_stt(settings, custom_vocabulary=stt_vocabulary()),
        tts=tts,
        phrase_bank=bank,
        text_model_factory=lambda: text_model,
        classifier=classifier,
        model_armor=armor,
        caller_voice=CallerVoice(),
    )


def build_stamp(settings: AgentSettings, scope: str) -> dict[str, Any]:
    """Commit, clean-tree flag, models and pace for the report header."""
    return {
        "commit": _git("rev-parse", "--short", "HEAD"),
        "dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
        "date": SystemClock().now().isoformat(timespec="seconds"),
        "text_model": settings.voice_text_model,
        "fallback_model": settings.voice_fallback_model,
        "stt_model": settings.voice_stt_model,
        "tts_model": settings.voice_tts_model,
        "tts_voice": settings.voice_tts_voice,
        "locations": f"{settings.voice_text_location} / {settings.voice_stt_location} / "
        f"{settings.voice_tts_location}",
        "screen_model": settings.screen_model,
        "judge_model": "gemini-3.5-flash-lite",
        "turn_interval_seconds": TURN_INTERVAL_SECONDS,
        "frozen_now": FROZEN_NOW.isoformat(),
        "scope": scope,
    }


def filter_items(
    items: list[EvalItem], *, only: list[str], tags: list[str], skip_tags: list[str]
) -> list[EvalItem]:
    """Apply ``--only``, ``--tag`` and ``--skip-tag``."""
    chosen = select(items, only)
    if tags:
        chosen = [i for i in chosen if i.case.tag in tags]
    return [i for i in chosen if i.case.tag not in skip_tags]


def merge_previous(
    out_dir: Path, stamp: dict[str, Any], new: list[VoiceRunResult]
) -> list[VoiceRunResult]:
    """Add earlier runs of other items from the same clean commit (safety first, then rest)."""
    path = out_dir / "results.json"
    if not path.exists():
        msg = "--merge needs an earlier results.json in the output folder"
        raise RuntimeError(msg)
    payload = json.loads(path.read_text(encoding="utf-8"))
    old = payload["stamp"]
    if old.get("commit") != stamp["commit"] or old.get("dirty") or stamp["dirty"]:
        msg = "--merge needs earlier results from the same clean commit"
        raise RuntimeError(msg)
    fresh = {r.item_id for r in new}
    kept = [VoiceRunResult(**row) for row in payload["runs"] if row["item_id"] not in fresh]
    stamp["scope"] = f"{old.get('scope', '')} (started {old.get('date')}) + {stamp['scope']}"
    return kept + new


async def _run(args: argparse.Namespace) -> int:
    logs: LogSink = []
    settings = eval_agent_settings()
    require_live_screening(settings)
    items = filter_items(
        voice_items(load_voice_cases()), only=args.only, tags=args.tag, skip_tags=args.skip_tag
    )
    if not items:
        print("No voice eval items matched.", file=sys.stderr)
        return 2
    scope_parts = [f"tag={t}" for t in args.tag] + [f"skip={t}" for t in args.skip_tag]
    stamp = build_stamp(settings, ", ".join(scope_parts + args.only) or "all items")
    if stamp["dirty"]:
        print("WARNING: uncommitted changes; this result must not be committed.", file=sys.stderr)
    results = await run_voice_suite(
        items,
        deps=build_deps(settings),
        logs=logs,
        judge_backend=judge_backend_from_env(),
        runs=args.runs,
    )
    out_dir = Path(args.out)
    if args.merge:
        results = merge_previous(out_dir, stamp, results)
    _, md_path, gate = write_voice_results(out_dir, stamp=stamp, results=results)
    print(
        f"Gate {'PASSED' if gate.passed else 'FAILED'}: "
        f"{'; '.join(gate.reasons) or 'all thresholds met'}"
    )
    print(f"Report: {md_path}")
    if args.runs is not None:
        print("Note: --runs overrides the approved repeats; this is not a gated run.")
        return 0
    return 0 if gate.passed else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", action="append", default=[], help="item id substring or glob")
    parser.add_argument("--tag", action="append", default=[], help="run only this tag")
    parser.add_argument("--skip-tag", action="append", default=[], help="skip this tag")
    parser.add_argument("--runs", type=int, default=None, help="override repeats (smoke runs)")
    parser.add_argument(
        "--merge",
        action="store_true",
        help="keep earlier runs of other items from the same clean commit",
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(asyncio.run(_run(args)))


if __name__ == "__main__":  # pragma: no cover
    main()
