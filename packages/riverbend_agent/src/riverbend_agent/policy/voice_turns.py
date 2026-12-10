"""Pure voice turn state, readback tracking, and spoken-yes classification (zero ADK imports)."""

from __future__ import annotations

import copy
import secrets
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum

from riverbend_agent.state import ReadableState
from riverbend_contracts import PendingActionType, normalize_confirmation_code

_RESUME_MARKER_PREFIX = "[No words were heard. Finish or repeat your last reply.]"
_CURLY_APOSTROPHE_TRANS = str.maketrans({"\u2018": "'", "\u2019": "'"})


class SpokenReply(StrEnum):
    """Classification of a spoken answer to an open readback (owner decision D9)."""

    YES = "yes"
    UNCLEAR = "unclear"
    OTHER = "other"


class ReadbackKind(StrEnum):
    """Kind of voice readback awaiting explicit spoken confirmation."""

    ACTION = "action"  # key = pending_action_id
    LOOKUP = "lookup"  # key = lookup_key(...)


class ReadbackStatus(StrEnum):
    """Confirmation status of a voice readback for commit and lookup gates."""

    CONFIRMED = "confirmed"
    NOT_HEARD = "not_heard"
    REJECTED = "rejected"


class TurnVerdict(StrEnum):
    """Turn-level verdict returned by VoiceTurnState.begin_turn."""

    CONTINUE = "continue"
    REASK = "reask"


_YES_PHRASES: tuple[str, ...] = (
    "yes",
    "yeah",
    "yep",
    "yup",
    "sure",
    "correct",
    "okay",
    "ok",
)

_AGREEMENT_PHRASES: tuple[str, ...] = (
    "right",
    "that's right",
    "that is right",
    "that's correct",
    "that is correct",
    "it is",
    "that works",
    "works for me",
    "sounds good",
    "looks good",
    "perfect",
    "great",
    "absolutely",
    "definitely",
    "of course",
    "exactly",
    "go ahead",
    "do it",
    "do",
    "proceed",
    "confirm",
    "confirm it",
    "confirmed",
    "uh huh",
    "mm hmm",
    "mhm",
    "mm",
)

_ACTION_PHRASES: dict[PendingActionType, tuple[str, ...]] = {
    PendingActionType.BOOK: ("book it", "book that"),
    PendingActionType.CANCEL: ("cancel it", "cancel that"),
    PendingActionType.RESCHEDULE: ("reschedule it", "reschedule that"),
    PendingActionType.REPLACE: ("replace it", "replace that"),
}

_POLITE_PHRASES: tuple[str, ...] = (
    "thank you",
    "thanks",
    "please",
)

_IGNORED_PHRASES: tuple[str, ...] = (
    "um",
    "uh",
    "oh",
    "and",
)


def _build_phrase_table(
    action_type: PendingActionType | None,
) -> tuple[tuple[tuple[str, ...], str], ...]:
    entries: list[tuple[tuple[str, ...], str]] = []
    entries.extend((tuple(p.split()), "yes") for p in _YES_PHRASES)
    entries.extend((tuple(p.split()), "agreement") for p in _AGREEMENT_PHRASES)
    if action_type is not None:
        entries.extend((tuple(p.split()), "action") for p in _ACTION_PHRASES.get(action_type, ()))
    entries.extend((tuple(p.split()), "polite") for p in _POLITE_PHRASES)
    entries.extend((tuple(p.split()), "ignored") for p in _IGNORED_PHRASES)
    entries.sort(key=lambda item: len(item[0]), reverse=True)
    return tuple(entries)


_PHRASE_TABLES: dict[PendingActionType | None, tuple[tuple[tuple[str, ...], str], ...]] = {
    action: _build_phrase_table(action) for action in (*PendingActionType, None)
}


def _normalize_spoken(text: str) -> list[str]:
    lowered = text.lower().translate(_CURLY_APOSTROPHE_TRANS)
    cleaned = "".join(
        " " if ch != "'" and unicodedata.category(ch).startswith("P") else ch for ch in lowered
    )
    return cleaned.split()


def _parse_phrases(
    tokens: tuple[str, ...],
    table: tuple[tuple[tuple[str, ...], str], ...],
) -> tuple[bool, bool] | None:
    """Parse the whole token sequence into allowed phrases, longest match first.

    Uses iterative bottom-up dynamic programming so arbitrarily long transcripts never
    hit Python's recursion limit. Returns ``(has_yes, has_agreement_or_action)`` or
    ``None`` if any token is unmatched.
    """
    n = len(tokens)
    dp: list[tuple[bool, bool] | None] = [None] * (n + 1)
    dp[n] = (False, False)

    for index in range(n - 1, -1, -1):
        for phrase_tokens, group in table:
            end = index + len(phrase_tokens)
            if end <= n:
                rest = dp[end]
                if rest is not None and tokens[index:end] == phrase_tokens:
                    has_yes = rest[0] or group == "yes"
                    has_agree = rest[1] or group in ("agreement", "action")
                    dp[index] = (has_yes, has_agree)
                    break

    return dp[0]


def classify_spoken_reply(
    text: str | None,
    *,
    action_type: PendingActionType | None = None,
) -> SpokenReply:
    """Classify a caller's spoken reply to an open readback (owner decision D9)."""
    if not text:
        return SpokenReply.OTHER
    has_question = any(ch in "?\uff1f\u00bf" for ch in text)
    tokens = tuple(_normalize_spoken(text))
    if not tokens:
        return SpokenReply.OTHER

    parsed = _parse_phrases(tokens, _PHRASE_TABLES[action_type])
    if parsed is None:
        return SpokenReply.OTHER

    has_yes, has_agree = parsed
    if has_yes and not has_question:
        return SpokenReply.YES
    if (has_yes and has_question) or has_agree:
        return SpokenReply.UNCLEAR
    return SpokenReply.OTHER


def lookup_key(
    code: str | None = None,
    name: str | None = None,
    dob: date | str | None = None,
) -> str:
    """Build a canonical readback key for a verification lookup (code or name + ISO date)."""
    if code is not None and code.strip():
        return normalize_confirmation_code(code)
    if name is None or dob is None:
        msg = "lookup_key requires either code or both name and dob."
        raise ValueError(msg)
    normalized_name = " ".join(name.lower().split())
    dob_iso = dob.isoformat() if isinstance(dob, date) else dob.strip()
    return f"{normalized_name}|{dob_iso}"


def _make_resume_marker() -> str:
    return f"{_RESUME_MARKER_PREFIX} {secrets.token_hex(8)}"


@dataclass
class _Readback:
    kind: ReadbackKind
    key: str = field(repr=False)
    text: str = field(repr=False)
    reply_id: int
    action_type: PendingActionType | None = None
    played: bool = False
    reask_used: bool = False
    accepted_turn: int | None = None


@dataclass
class VoiceTurnState:
    """Per-call voice turn state held in memory (never persisted or logged with PII)."""

    turn: int = 0
    caller_text: str = field(default="", repr=False)
    caller_texts: list[str] = field(default_factory=list, repr=False)
    llm_calls: int = 0
    session_state: ReadableState | None = field(default=None, repr=False)
    resume_marker: str = field(default_factory=_make_resume_marker)

    _readback: _Readback | None = field(default=None, init=False, repr=False)
    _saved_readback: _Readback | None = field(default=None, init=False, repr=False)
    _readback_texts: dict[tuple[ReadbackKind, str], str] = field(
        default_factory=dict, init=False, repr=False
    )
    _rejected: tuple[ReadbackKind, str] | None = field(default=None, init=False, repr=False)
    _saved_rejected: tuple[ReadbackKind, str] | None = field(default=None, init=False, repr=False)
    _last_reply: SpokenReply | None = field(default=None, init=False, repr=False)
    _consumed_this_turn: bool = field(default=False, init=False, repr=False)
    _outcome_text: str | None = field(default=None, init=False, repr=False)
    _outcome_reply_id: int | None = field(default=None, init=False, repr=False)
    _outcome_repeated: bool = field(default=False, init=False, repr=False)

    def begin_turn(self, text: str, *, is_new: bool) -> TurnVerdict:
        """Start a new caller turn or re-evaluate a grown turn against any open readback."""
        if is_new:
            self.turn += 1
            self.llm_calls = 0
            self.caller_text = text
            self.caller_texts.append(text)
            self._consumed_this_turn = False
            if self._readback is not None and (
                not self._readback.played or self._readback.accepted_turn is not None
            ):
                self._readback = None
            self._saved_readback = copy.copy(self._readback) if self._readback is not None else None
            self._saved_rejected = self._rejected
        else:
            self.caller_text = text
            if self.caller_texts:
                self.caller_texts[-1] = text
            else:
                self.caller_texts.append(text)
            self._readback = (
                copy.copy(self._saved_readback) if self._saved_readback is not None else None
            )
            self._rejected = self._saved_rejected

        return self._judge_reply(text)

    def _judge_reply(self, text: str) -> TurnVerdict:
        if self._readback is None:
            self._last_reply = None
            return TurnVerdict.CONTINUE

        reply = classify_spoken_reply(text, action_type=self._readback.action_type)
        self._last_reply = reply
        if reply is SpokenReply.YES:
            self._readback.accepted_turn = self.turn
            return TurnVerdict.CONTINUE
        if reply is SpokenReply.UNCLEAR and not self._readback.reask_used:
            self._readback.reask_used = True
            return TurnVerdict.REASK

        self._rejected = (self._readback.kind, self._readback.key)
        self._readback = None
        return TurnVerdict.CONTINUE

    def offer_readback(
        self,
        kind: ReadbackKind,
        key: str,
        text: str,
        reply_id: int,
        action_type: PendingActionType | None = None,
    ) -> None:
        """Offer a new readback, replacing any open one and remembering its text for the call."""
        self._readback_texts[(kind, key)] = text
        if self._rejected == (kind, key):
            self._rejected = None
        self._readback = _Readback(
            kind=kind,
            key=key,
            text=text,
            reply_id=reply_id,
            action_type=action_type,
        )
        self._saved_readback = None

    def readback_text(self, kind: ReadbackKind, key: str) -> str | None:
        """Return the text of any readback previously offered for (kind, key), or None."""
        return self._readback_texts.get((kind, key))

    def set_outcome(self, text: str, reply_id: int | None) -> None:
        """Record a commit result until it has fully played (reply_id=None if not spoken yet)."""
        self._outcome_text = text
        self._outcome_reply_id = reply_id
        self._outcome_repeated = False

    def take_unheard_outcome(self, reply_id: int) -> str | None:
        """Return an unheard outcome once for repeating and link it to reply_id."""
        if self._outcome_text is None or self._outcome_repeated:
            return None
        text = self._outcome_text
        self._outcome_reply_id = reply_id
        self._outcome_repeated = True
        return text

    def mark_played(self, reply_id: int) -> None:
        """Mark the matching open readback as played and clear any matching stored outcome."""
        if self._readback is not None and self._readback.reply_id == reply_id:
            self._readback.played = True
        if self._outcome_reply_id is not None and self._outcome_reply_id == reply_id:
            self._outcome_text = None
            self._outcome_reply_id = None

    def suspend_readback(self) -> None:
        """Remove the open readback and its saved copy so it must be read again."""
        self._readback = None
        self._saved_readback = None

    def readback_status(self, kind: ReadbackKind, key: str) -> ReadbackStatus:
        """Return CONFIRMED, REJECTED, or NOT_HEARD for (kind, key) in the current turn."""
        if (
            self._readback is not None
            and self._readback.kind is kind
            and self._readback.key == key
            and self._readback.accepted_turn == self.turn
        ):
            return ReadbackStatus.CONFIRMED
        if self._rejected == (kind, key):
            return ReadbackStatus.REJECTED
        return ReadbackStatus.NOT_HEARD

    def consume_readback(self) -> None:
        """Remove the open readback and its saved copy after a commit has been allowed."""
        self._readback = None
        self._saved_readback = None
        self._consumed_this_turn = True

    def fail_turn(self, *, spoke: bool) -> None:
        """Handle a turn ending in an apology, restoring the readback only under D10.

        ``spoke`` must be True if the gate released any model words or any function call
        during this turn (tool fillers only play after a function call is released, so
        ``spoke=False`` means only "One moment, please." and the apology were spoken).
        When the caller answered YES, nothing was consumed, and ``spoke`` is False, the
        saved readback is restored with ``reask_used=True`` so only a plain repeated yes
        is accepted on the next turn. Otherwise the readback is removed.
        """
        if (
            self._last_reply is SpokenReply.YES
            and not self._consumed_this_turn
            and not spoke
            and self._saved_readback is not None
        ):
            restored = copy.copy(self._saved_readback)
            restored.reask_used = True
            self._readback = restored
        else:
            self._readback = None
        self._saved_readback = None
        self._last_reply = None
