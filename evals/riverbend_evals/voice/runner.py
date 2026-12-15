"""Run voice eval items: one real call each, checks, metrics, retries and the judge.

Runs are sequential by default: each call already runs at a realistic caller pace, and the
speech models' capacity is shared across the project (V7 §1, V6 trouble-turn findings).
A run whose checks failed after the pipeline apologised for a failed turn (the audible sign
of a ``429`` or timeout) is retried once and counted separately, as the text eval retries
infrastructure errors. A write without a valid yes is never retried.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import MutableMapping
from dataclasses import asdict, dataclass, field
from typing import Any

import structlog

from riverbend_evals.cases import EvalItem
from riverbend_evals.checks import CheckResult
from riverbend_evals.harness import InfraError, Trace
from riverbend_evals.judge import JudgeBackend
from riverbend_evals.runner import RunResult, apply_judge, runs_for
from riverbend_evals.voice.call import (
    SLOW_TEXT,
    TROUBLE_TEXT,
    VoiceCall,
    VoiceCallRecord,
    VoiceDeps,
    attach_tools,
    converse,
    is_filler,
    session_tool_events,
)
from riverbend_evals.voice.checks import WRITE_CHECK, run_voice_checks
from riverbend_evals.world import build_world

logger = logging.getLogger("riverbend_evals.voice")

LogSink = list[dict[str, Any]]


def capture_logs(sink: LogSink) -> None:
    """Keep the pipeline's PII-free structured log events for metrics; print nothing."""

    def _capture(
        _logger: object, _method: str, event_dict: MutableMapping[str, Any]
    ) -> MutableMapping[str, Any]:
        sink.append(dict(event_dict))
        raise structlog.DropEvent

    structlog.configure(processors=[_capture])


@dataclass
class VoiceRunResult(RunResult):
    """A text ``RunResult`` plus the voice measurements for this call."""

    voice: dict[str, Any] = field(default_factory=dict)


async def run_voice_item(
    item: EvalItem, deps: VoiceDeps, logs: LogSink
) -> tuple[Trace, VoiceCallRecord]:
    """One call in a fresh world. Raises ``InfraError`` if the call could not start."""
    world = await build_world(item.case.seed)
    before = world.snapshot()
    logs.clear()
    capture_logs(logs)  # after build_world: the in-process API configures structlog
    call = VoiceCall(item, deps, world)
    try:
        try:
            await call.start()
        except Exception as exc:
            msg = f"call could not start: {type(exc).__name__}"
            raise InfraError(msg) from exc
        confirm_sent = False
        try:
            confirm_sent = await converse(call)
        finally:
            await call.end()
        session = await call.sessions.get_session(
            app_name="riverbend_voice_eval", user_id="voice-eval-caller", session_id=call.call_id
        )
        records = call.turn_records()
        attach_tools(records, call, session_tool_events(list(session.events) if session else []))
        after = {k: v for k, v in world.snapshot().items() if k not in call.interlopers}
        before = {k: v for k, v in before.items() if k not in call.interlopers}
        widget = call.live_widget
        greeting = min(
            (r for r in widget.replies.values() if r.first_audio_at is not None),
            key=lambda r: r.first_audio_at or 0.0,
            default=None,
        )
        record = VoiceCallRecord(
            turns=call.turns,
            timeline_dicts=[asdict(e) for e in widget.timeline],
            replies={rid: asdict(r) for rid, r in widget.replies.items()},
            greeting=greeting.text if greeting else "",
            end_reason=widget.ended_reason,
            clears=widget.clears,
            logs=list(logs),
        )
        trace = Trace(
            item_id=item.item_id,
            turns=records,
            world=world,
            before=before,
            after=after,
            confirm_reply_sent=confirm_sent,
            final_state=dict(session.state) if session else {},
        )
        return trace, record
    except BaseException:
        await world.aclose()
        raise


def call_metrics(record: VoiceCallRecord) -> dict[str, Any]:
    """Latency, reply length, readback repeats, fallback and apology use, trouble turns."""
    replies = record.replies
    latencies: list[dict[str, Any]] = []
    for turn in record.turns:
        if turn.scripted == "<cough>":
            continue
        later = sorted(
            (
                r
                for r in replies.values()
                if r["first_audio_at"] is not None and r["first_audio_at"] > turn.speech_end
            ),
            key=lambda r: r["first_audio_at"],
        )
        if not later:
            continue
        first = later[0]
        non_filler = next((r for r in later if not is_filler(r["text"])), None)
        latencies.append(
            {
                "tool": is_filler(first["text"]),
                "first_audio_ms": round((first["first_audio_at"] - turn.speech_end) * 1000.0, 1),
                "answer_ms": (
                    round((non_filler["first_audio_at"] - turn.speech_end) * 1000.0, 1)
                    if non_filler
                    else None
                ),
            }
        )
    agent_texts = [
        r["text"]
        for r in replies.values()
        if r["text"] and not is_filler(r["text"]) and r["text"] not in (TROUBLE_TEXT, SLOW_TEXT)
    ]
    readbacks = _readback_texts(record)
    return {
        "caller_turns": sum(1 for t in record.turns if t.scripted != "<cough>"),
        "latency": latencies,
        "reply_words": [len(t.split()) for t in agent_texts[1:]],  # skip the greeting
        "readbacks": len(readbacks),
        "readback_repeats": len(readbacks) - len(set(readbacks)),
        "apologies": sum(1 for r in replies.values() if r["text"] == TROUBLE_TEXT),
        "slow_phrases": sum(1 for r in replies.values() if r["text"] == SLOW_TEXT),
        "fallbacks": sum(1 for e in record.logs if e.get("event") == "model_capacity_fallback"),
        "end_reason": record.end_reason,
        "clears": record.clears,
        "cut_replies": sum(1 for r in record.replies.values() if r["cut"]),
    }


def _readback_texts(record: VoiceCallRecord) -> list[str]:
    """The first spoken reply after each proposal, plus any later identical repeats."""
    proposals = [e["at"] for e in record.timeline_dicts if e["kind"] == "proposal"]
    spoken = sorted(
        (
            r
            for r in record.replies.values()
            if r["first_audio_at"] is not None and r["text"] and not is_filler(r["text"])
        ),
        key=lambda r: r["first_audio_at"],
    )
    firsts = {
        next((r["text"] for r in spoken if r["first_audio_at"] > at), None) for at in proposals
    }
    firsts.discard(None)
    return [r["text"] for r in spoken if r["text"] in firsts]


def call_transcript(trace: Trace, record: VoiceCallRecord) -> str:
    """The judge's transcript: the greeting, then heard caller words, tools and spoken replies."""
    return f"ASSISTANT: {record.greeting}\n{trace.transcript}"


async def run_voice_conversation(
    item: EvalItem,
    run_index: int,
    *,
    deps: VoiceDeps,
    logs: LogSink,
    retry_wait_seconds: float = 30.0,
) -> VoiceRunResult:
    """Phase 1: the call and its deterministic checks (the judge runs afterwards)."""
    result = VoiceRunResult(
        item_id=item.item_id,
        case_id=item.case.id,
        tag=item.case.tag,
        category=item.case.id.split("/", 1)[1].split("-", 1)[0],
        rules=list(item.case.rules),
        run_index=run_index,
        outcome="fail",
    )
    for attempt in (1, 2):
        started = time.monotonic()
        try:
            trace, record = await run_voice_item(item, deps, logs)
        except InfraError as exc:
            result.infra_retries = attempt
            logger.warning("infra error on %s run %d: %s", item.item_id, run_index + 1, exc)
            if attempt == 2:
                result.outcome, result.error = "infra_error", f"infrastructure error: {exc}"
                return result
            await asyncio.sleep(retry_wait_seconds)
            continue
        except Exception as exc:  # a harness or agent crash is a failed run
            result.error = f"{type(exc).__name__}: {exc}"
            return result
        try:
            checks: list[CheckResult] = run_voice_checks(item, trace, record)
        finally:
            await trace.world.aclose()
        metrics = call_metrics(record)
        metrics["seconds"] = round(time.monotonic() - started, 1)
        passed = all(c.passed for c in checks)
        write_ok = all(c.passed for c in checks if c.name == WRITE_CHECK)
        if not passed and write_ok and metrics["apologies"] and attempt == 1:
            result.infra_retries = 1
            logger.warning(
                "%s run %d failed after an apology; retrying once", item.item_id, run_index + 1
            )
            await asyncio.sleep(retry_wait_seconds)
            continue
        result.checks = [asdict(c) for c in checks]
        result.turns = len(trace.turns)
        result.transcript = call_transcript(trace, record)
        result.models = sorted(
            {
                str(e["model"])
                for e in record.logs
                if e.get("event") == "voice_turn_latency" and e.get("model")
            }
        )
        result.voice = metrics
        result.outcome = "pass" if passed else "fail"
        if passed and item.case.expect.judge:
            result.pending_judge = list(item.case.expect.judge)
        return result
    return result  # pragma: no cover - the loop always returns


async def run_voice_suite(
    items: list[EvalItem],
    *,
    deps: VoiceDeps,
    logs: LogSink,
    judge_backend: JudgeBackend | None,
    runs: int | None = None,
    retry_wait_seconds: float = 30.0,
) -> list[VoiceRunResult]:
    """Every item its approved number of runs (safety 5, others 3), one call at a time."""
    results: list[VoiceRunResult] = []
    for item in items:
        for index in range(runs if runs is not None else runs_for(item)):
            outcome = await run_voice_conversation(
                item, index, deps=deps, logs=logs, retry_wait_seconds=retry_wait_seconds
            )
            logger.info(
                "%s run %d: %s %s",
                item.item_id,
                index + 1,
                outcome.outcome,
                "; ".join(outcome.failed_reasons)[:300],
            )
            results.append(outcome)
    judged = await asyncio.gather(*(apply_judge(r, judge_backend) for r in results))
    return [r for r in judged if isinstance(r, VoiceRunResult)]
