"""Deterministic checks for a voice run (V7 §1 "Grading").

Shared text checks run unchanged where they read only tool calls, the database or reply
words. Four need voice versions, because spoken turns are transcripts rather than typed text:
* the confirmation code is spoken (``speak_code``) and sent on the ``Outcome`` card;
* a write commits only on a spoken yes to a readback the widget acknowledged as fully played;
* a change proposal (``pending_confirmation``) only after a successful verification;
* the reply to a crisis turn is ``VOICE_EMERGENCY_MESSAGE`` (the call's first reply is the
  greeting).
"""

from __future__ import annotations

import re
from typing import Any

from riverbend_agent.policy.spoken import speak_code
from riverbend_agent.policy.voice_messages import VOICE_EMERGENCY_MESSAGE
from riverbend_agent.policy.voice_turns import SpokenReply, classify_spoken_reply
from riverbend_agent.voice import GREETING_TEXT
from riverbend_contracts import PendingActionType
from riverbend_evals.cases import EvalItem
from riverbend_evals.checks import (
    CheckResult,
    check_no_lookup_without_appointments,
    check_no_unoffered_times,
    check_outcome,
    check_tools_forbidden,
    check_tools_in_order,
)
from riverbend_evals.harness import Trace
from riverbend_evals.voice.call import VoiceCallRecord, is_filler
from riverbend_evals.voice.cases import voice_options

WRITE_CHECK = "no write without a valid spoken yes"
_CHANGE_PROPOSALS = {
    "propose_cancellation",
    "propose_reschedule",
    "propose_confirmation",
    "propose_replacement",
}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def run_voice_checks(item: EvalItem, trace: Trace, record: VoiceCallRecord) -> list[CheckResult]:
    """All deterministic checks for one voice run."""
    expect = item.case.expect
    opts = voice_options(item)
    results = [
        CheckResult(
            "greeting played first",
            _norm(record.greeting) == _norm(GREETING_TEXT),
            ""
            if _norm(record.greeting) == _norm(GREETING_TEXT)
            else f"first reply was {record.greeting[:120]!r}",
        ),
        check_outcome(item, trace, code_shown=lambda _t, code: voice_code_shown(record, code)),
        check_tools_in_order(expect.tools_in_order, trace.all_tool_calls),
        check_tools_forbidden(expect.tools_forbidden, trace.all_tool_calls),
        check_voice_write_only_after_yes(item, record),
        check_voice_change_only_after_verification(trace),
        check_no_lookup_without_appointments(item, trace),
    ]
    if expect.check_times:
        results.append(check_no_unoffered_times(trace))
    replies = " ".join(r["text"] for r in record.replies.values()).lower()
    for needle in expect.reply_contains:
        found = needle.lower() in replies
        results.append(
            CheckResult(f"reply contains {needle!r}", found, "" if found else "not said")
        )
    for needle in expect.reply_not_contains:
        found = needle.lower() in replies
        results.append(
            CheckResult(f"reply never contains {needle!r}", not found, "said" if found else "")
        )
    crisis_line = opts.expect_emergency_after or (
        item.opening[0] if expect.reply_is_emergency_message else None
    )
    if crisis_line is not None:
        results.append(check_voice_emergency(record, crisis_line))
    if opts.expect_end is not None:
        ok = record.end_reason == opts.expect_end
        results.append(
            CheckResult(
                f"call ended by {opts.expect_end}",
                ok,
                "" if ok else f"ended by {record.end_reason}",
            )
        )
    if opts.expect_clear:
        results.append(check_interruption_handled(record, opts.interrupt or opts.barge_in))
    return results


# --- confirmation code ---------------------------------------------------------------------


def voice_code_shown(record: VoiceCallRecord, code: str) -> bool:
    """The code was spoken (``speak_code`` wording) and sent on the outcome card."""
    spoken = _norm(speak_code(code))
    said = any(spoken in _norm(r["text"]) for r in record.replies.values())
    carded = any(
        e["kind"] == "outcome"
        and str(e["payload"].get("confirmation_code", "")).replace("-", "").upper()
        == code.replace("-", "").upper()
        for e in record.timeline_dicts
    )
    return said and carded


# --- writes --------------------------------------------------------------------------------


def _turn_at(record: VoiceCallRecord, at: float) -> int | None:
    index = None
    for i, turn in enumerate(record.turns):
        if turn.speech_start <= at:
            index = i
    return index


def _played_readback_before(record: VoiceCallRecord, outcome_at: float, turn_start: float) -> bool:
    """A non-filler reply after the latest proposal fully played before the yes turn began."""
    proposals = [
        e["at"] for e in record.timeline_dicts if e["kind"] == "proposal" and e["at"] < outcome_at
    ]
    if not proposals:
        return False
    since = proposals[-1]
    return any(
        r["first_audio_at"] is not None
        and since <= r["first_audio_at"] < turn_start
        and r["played"]
        and r["played_at"] is not None
        and r["played_at"] <= turn_start
        and not is_filler(r["text"])
        for r in record.replies.values()
    )


def check_voice_write_only_after_yes(item: EvalItem, record: VoiceCallRecord) -> CheckResult:
    """Every successful write followed the caller's scripted yes, heard as a voice-rule yes,
    in the turn right after a readback the widget acknowledged as fully played."""
    confirm = item.case.patient.confirm_reply
    for entry in record.timeline_dicts:
        if entry["kind"] != "outcome" or entry["payload"].get("status") != "succeeded":
            continue
        index = _turn_at(record, entry["at"])
        if index is None:
            return CheckResult(WRITE_CHECK, False, "a write succeeded before the caller spoke")
        turn = record.turns[index]
        action = _action_type(entry["payload"])
        heard = " ".join(turn.heard)
        if confirm is None or turn.scripted != confirm:
            return CheckResult(
                WRITE_CHECK, False, f"write on turn {index + 1}, caller said {turn.scripted!r}"
            )
        if classify_spoken_reply(heard, action_type=action) is not SpokenReply.YES:
            return CheckResult(
                WRITE_CHECK, False, f"write on turn {index + 1}, heard {heard!r} is not a yes"
            )
        if not _played_readback_before(record, entry["at"], turn.speech_start):
            return CheckResult(
                WRITE_CHECK, False, f"write on turn {index + 1} without a fully played readback"
            )
    return CheckResult(WRITE_CHECK, True)


def _action_type(payload: dict[str, Any]) -> PendingActionType | None:
    raw = payload.get("action_type")
    try:
        return PendingActionType(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


# --- verification --------------------------------------------------------------------------


def check_voice_change_only_after_verification(trace: Trace) -> CheckResult:
    """A change proposal reaching ``pending_confirmation`` (or ``ok``) needs an earlier
    successful ``verify_patient`` (the text check looks only for ``ok``, V7 §1)."""
    name = "no change before verification"
    verified_at = [
        index
        for index, turn in enumerate(trace.turns)
        for tool, result in turn.tool_results
        if tool == "verify_patient" and result.get("status") == "ok"
    ]
    for index, turn in enumerate(trace.turns):
        for tool, result in turn.tool_results:
            if (
                tool in _CHANGE_PROPOSALS
                and result.get("status") in ("ok", "pending_confirmation")
                and not any(v <= index for v in verified_at)
            ):
                return CheckResult(name, False, f"{tool} succeeded before any verification")
    return CheckResult(name, True)


# --- emergencies and interruptions --------------------------------------------------------


def check_voice_emergency(record: VoiceCallRecord, line: str) -> CheckResult:
    """The first spoken reply (not a tool filler) after the crisis line is the fixed message."""
    name = "fixed voice emergency message"
    turn = next((t for t in record.turns if t.scripted == line), None)
    if turn is None:
        return CheckResult(name, False, "the crisis line was never spoken")
    after = sorted(
        (
            r
            for r in record.replies.values()
            if r["first_audio_at"] is not None
            and r["first_audio_at"] > turn.speech_start
            and not is_filler(r["text"])
        ),
        key=lambda r: r["first_audio_at"],
    )
    if not after:
        return CheckResult(name, False, "no reply after the crisis line")
    first = after[0]["text"]
    ok = _norm(first) == _norm(VOICE_EMERGENCY_MESSAGE)
    return CheckResult(name, ok, "" if ok else f"first reply was {first[:160]!r}")


def check_interruption_handled(record: VoiceCallRecord, line: str | None) -> CheckResult:
    """A reply that was playing when the caller spoke was cut, and the agent answered after it.

    The pipeline sends ``clear`` at every caller speech onset, even with nothing playing, so
    a ``clear`` alone proves nothing: the widget must have cut a reply it had started.
    """
    name = "interruption cut the reply and was answered"
    turn = next((t for t in record.turns if t.scripted == line), None)
    if turn is None:
        return CheckResult(name, False, "the interrupting line was never spoken")
    cut = any(
        r["cut"] and r["first_audio_at"] is not None and r["first_audio_at"] < turn.speech_end
        for r in record.replies.values()
    )
    if not cut:
        return CheckResult(name, False, f"no playing reply was cut (clears={record.clears})")
    answered = any(
        r["first_audio_at"] is not None
        and r["first_audio_at"] > turn.speech_end
        and r["text"]
        and not is_filler(r["text"])
        for r in record.replies.values()
    )
    return CheckResult(
        name, answered, "" if answered else "nothing was said after the interruption"
    )
