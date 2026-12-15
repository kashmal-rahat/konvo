"""Pure deterministic guardrails: verification, commit confirmation, slots, and abuse caps."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from uuid import UUID

from pydantic import ValidationError

from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.policy.dates import parse_iso_date
from riverbend_agent.policy.voice_turns import (
    ReadbackKind,
    ReadbackStatus,
    VoiceTurnState,
    lookup_key,
)
from riverbend_agent.state import (
    ReadableState,
    get_pending_action,
    get_turn_count,
    get_verification_token,
    resolve_slot_ref,
)
from riverbend_contracts import (
    Channel,
    ErrorCode,
    PendingActionType,
    SearchAppointmentsRequest,
    is_valid_confirmation_code,
    normalize_confirmation_code,
)

DEFAULT_MAX_TURNS_PER_SESSION = 40
DEFAULT_MAX_LLM_CALLS_PER_TURN = 8
_MAX_AFFIRMATION_LENGTH = 80

_APOSTROPHE_TRANS = str.maketrans({"\u2019": "'", "\u2018": "'", "`": "'"})

# Any qualifier, negation, question, time/date edit, or appointment-type change invalidates yes.
_DISQUALIFYING_AFFIRMATION_RE = re.compile(
    r"\?|\b(?:"
    r"but|however|except|unless|if|wait|hold|actually|instead|change|modify|move|"
    r"different|another|no|nope|nah|not|don'?t|never|stop|maybe|might|probably|"
    r"tomorrow|today|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"morning|afternoon|evening|physical|follow[- ]?up|lab\s+work|new\s+patient|"
    r"make\s+it|can\s+we|could\s+we|what\s+about|how\s+about|thanks|thank\s+you"
    r")\b|\b\d{1,2}\s*(?:a\.?m\.?|p\.?m\.?|:\d{2})\b",
    re.IGNORECASE,
)

_LEAD_AFFIRM = r"(?:yes|yeah|yep|yup|sure|ok|okay|correct)"
_GENERIC_TAIL = (
    r"(?:confirm|confirmed|confirm\s+it|please\s+confirm|please\s+confirm\s+it|"
    r"go\s+ahead|please\s+go\s+ahead|do\s+it|please\s+do|proceed|please\s+proceed|"
    r"that'?s\s+right|that\s+is\s+right|that'?s\s+correct|that\s+is\s+correct|"
    r"that\s+works|works\s+for\s+me|sounds\s+good|looks\s+good)"
)

# Unqualified generic confirmations (including "confirm"/"confirm it"/"confirmed") valid for
# every PendingActionType. Rejects polite filler ("thanks", "thank you", bare "please") and
# bare "right".
_GENERIC_AFFIRMATION_RE = re.compile(
    rf"^(?:{_LEAD_AFFIRM}(?:[\s,]+(?:please|{_GENERIC_TAIL}))?|{_GENERIC_TAIL})[.!\s]*$",
    re.IGNORECASE,
)

# Bidirectional action-verb confirmations: book/cancel/reschedule/replace must match their
# own PendingActionType.
_ACTION_VERB_PATTERNS: dict[PendingActionType, re.Pattern[str]] = {
    PendingActionType.BOOK: re.compile(
        rf"^(?:{_LEAD_AFFIRM}[\s,]+)?(?:please\s+)?book\s+it[.!\s]*$",
        re.IGNORECASE,
    ),
    PendingActionType.CANCEL: re.compile(
        rf"^(?:{_LEAD_AFFIRM}[\s,]+)?(?:please\s+)?cancel\s+it[.!\s]*$",
        re.IGNORECASE,
    ),
    PendingActionType.RESCHEDULE: re.compile(
        rf"^(?:{_LEAD_AFFIRM}[\s,]+)?(?:please\s+)?reschedule\s+it[.!\s]*$",
        re.IGNORECASE,
    ),
    PendingActionType.REPLACE: re.compile(
        rf"^(?:{_LEAD_AFFIRM}[\s,]+)?(?:please\s+)?replace\s+it[.!\s]*$",
        re.IGNORECASE,
    ),
}


@dataclass(frozen=True, slots=True)
class GuardDecision:
    """Structured allow/block verdict returned by pure policy guards."""

    allowed: bool
    code: str | None = None
    reason: str | None = None
    message: str | None = None
    clear_expired_token: bool = False
    clear_pending: bool = False


@dataclass(frozen=True, slots=True)
class ConfirmationSignal:
    """Channel-agnostic confirmation port shared by web buttons, web chat text, and Part 2 voice."""

    channel: Channel
    is_button_confirm: bool
    user_text: str | None = None
    pending_action_id: str | None = None
    spoken: ReadbackStatus | None = None

    @classmethod
    def from_text(
        cls,
        user_text: str | None,
        *,
        channel: Channel = Channel.WEB,
    ) -> ConfirmationSignal:
        """Create a typed-text confirmation signal."""
        return cls(channel=channel, is_button_confirm=False, user_text=user_text)

    @classmethod
    def from_button(
        cls,
        *,
        pending_action_id: str,
        channel: Channel = Channel.WEB,
    ) -> ConfirmationSignal:
        """Create a structured web Confirm-button signal (no LLM / text matcher needed)."""
        return cls(
            channel=channel,
            is_button_confirm=True,
            user_text=None,
            pending_action_id=pending_action_id,
        )

    @classmethod
    def from_spoken(
        cls,
        status: ReadbackStatus,
        user_text: str | None = None,
        *,
        channel: Channel = Channel.VOICE,
    ) -> ConfirmationSignal:
        """Create a voice readback confirmation signal evaluated by VoiceTurnState."""
        return cls(
            channel=channel,
            is_button_confirm=False,
            user_text=user_text,
            spoken=status,
        )


def is_strict_affirmation(
    user_text: str | None,
    *,
    action_type: PendingActionType | None = None,
) -> bool:
    """Return True only for short, unqualified patient confirmations (rejects 'yes, but...').

    Rejects polite filler ('thanks', 'thank you', bare 'please') and bare 'right' (only
    accepting "that's right" / "that is right"). Action-specific verbs (book, cancel,
    reschedule, replace, confirm) must match ``action_type`` when provided.
    """
    if not user_text:
        return False
    normalized = " ".join(user_text.translate(_APOSTROPHE_TRANS).strip().split())
    if not normalized or len(normalized) > _MAX_AFFIRMATION_LENGTH:
        return False
    if _DISQUALIFYING_AFFIRMATION_RE.search(normalized):
        return False
    if _GENERIC_AFFIRMATION_RE.match(normalized) is not None:
        return True
    if action_type is not None:
        pattern = _ACTION_VERB_PATTERNS.get(action_type)
        return pattern is not None and pattern.match(normalized) is not None
    return any(pattern.match(normalized) is not None for pattern in _ACTION_VERB_PATTERNS.values())


def check_verified(
    state: ReadableState,
    appointment_id: UUID,
    *,
    now: datetime,
) -> GuardDecision:
    """Verify an unexpired opaque verification token exists in state for appointment_id."""
    entry = get_verification_token(state, appointment_id)
    if entry is None:
        return GuardDecision(
            allowed=False,
            code=ErrorCode.VERIFICATION_FAILED.value,
            reason="unverified_appointment",
            message=(
                "Patient verification is required for this appointment. "
                "Call verify_patient with a confirmation code or full name and date of birth."
            ),
        )
    if entry.is_expired(now):
        return GuardDecision(
            allowed=False,
            code=ErrorCode.VERIFICATION_EXPIRED.value,
            reason="verification_expired",
            message=(
                "Verification for this appointment has expired. Please ask the patient "
                "to re-verify with their confirmation code or name and date of birth."
            ),
            clear_expired_token=True,
        )
    return GuardDecision(allowed=True)


def _check_spoken_commit(status: ReadbackStatus) -> GuardDecision:
    if status is ReadbackStatus.CONFIRMED:
        return GuardDecision(allowed=True)
    if status is ReadbackStatus.NOT_HEARD:
        return GuardDecision(
            allowed=False,
            code="readback_required",
            reason="readback_required",
            message=(
                "Read the proposed details back to the caller completely and wait for "
                "a clear 'yes' before calling commit_pending_action."
            ),
            clear_pending=False,
        )
    return GuardDecision(
        allowed=False,
        code="awaiting_explicit_confirmation",
        reason="awaiting_explicit_confirmation",
        message=(
            "The caller did not give an unqualified explicit 'yes' to the pending "
            "proposal. Clarify or propose updated details again before committing."
        ),
        clear_pending=True,
    )


def check_commit_allowed(
    state: ReadableState,
    *,
    pending_action_id: str,
    confirmation: ConfirmationSignal,
    now: datetime,
    sealer: PendingActionSealer | None = None,
) -> GuardDecision:
    """Enforce two-phase commit preconditions: existence, TTL, integrity, next-turn, strict yes."""
    cleaned_id = pending_action_id.strip()
    pending = get_pending_action(state)
    if pending is None or pending.pending_action_id != cleaned_id:
        return GuardDecision(
            allowed=False,
            code="no_pending_action",
            reason="no_pending_action",
            message=(
                "No matching pending action exists. Call the appropriate propose_* tool "
                "and read the details back to the patient first."
            ),
        )

    if pending.is_expired(now):
        return GuardDecision(
            allowed=False,
            code="pending_action_expired",
            reason="pending_action_expired",
            message=(
                "The pending proposal has expired (over 10 minutes old). "
                "Please propose the action again and confirm fresh details."
            ),
            clear_pending=True,
        )

    if not pending.verify_integrity(sealer):
        return GuardDecision(
            allowed=False,
            code="pending_action_invalid",
            reason="pending_action_invalid",
            message=(
                "The pending proposal failed integrity verification. "
                "Please propose the action again."
            ),
            clear_pending=True,
        )

    if confirmation.spoken is not None:
        return _check_spoken_commit(confirmation.spoken)

    if confirmation.is_button_confirm:
        if (
            confirmation.pending_action_id is None
            or confirmation.pending_action_id.strip() != pending.pending_action_id
        ):
            return GuardDecision(
                allowed=False,
                code="no_pending_action",
                reason="no_pending_action",
                message="The confirmed button action does not match the active pending proposal.",
            )
        if get_turn_count(state) != pending.proposed_at_turn:
            return GuardDecision(
                allowed=False,
                code="pending_action_expired",
                reason="pending_action_stale",
                message=(
                    "That confirmation card is no longer active because the conversation has "
                    "moved on. Please ask again if you would still like to make that change."
                ),
                clear_pending=True,
            )
        return GuardDecision(allowed=True)

    # Same-turn commit: user has not yet seen the readback -> block without clearing proposal.
    current_turn = get_turn_count(state)
    if current_turn <= pending.proposed_at_turn:
        return GuardDecision(
            allowed=False,
            code="awaiting_explicit_confirmation",
            reason="awaiting_explicit_confirmation",
            message=(
                "Read the proposed details back to the patient and wait for an explicit "
                "'yes' in their next message before calling commit_pending_action."
            ),
            clear_pending=False,
        )

    # PLAN §5.3: affirmation must arrive in the user turn immediately after the proposal.
    # A stale later turn clears the pending action so the agent must re-propose fresh details.
    if current_turn != pending.proposed_at_turn + 1:
        return GuardDecision(
            allowed=False,
            code="awaiting_explicit_confirmation",
            reason="awaiting_explicit_confirmation",
            message=(
                "The previous proposal is no longer from the immediately preceding turn. "
                "Call the appropriate propose_* tool again and get a fresh explicit 'yes'."
            ),
            clear_pending=True,
        )

    # Immediate next turn did not pass strict affirmation (e.g. "Yes, but make it 3pm"):
    # block AND clear pending_action so a later "yes" cannot accidentally commit stale details.
    if not is_strict_affirmation(confirmation.user_text, action_type=pending.action_type):
        return GuardDecision(
            allowed=False,
            code="awaiting_explicit_confirmation",
            reason="awaiting_explicit_confirmation",
            message=(
                "The patient did not give an unqualified explicit 'yes' to the pending "
                "proposal. Clarify or propose updated details again before committing."
            ),
            clear_pending=True,
        )

    return GuardDecision(allowed=True)


@dataclass(frozen=True, slots=True)
class CleanedLookupArgs:
    """Cleaned verification lookup arguments shared by guards, tools, and the voice gate."""

    code: str | None = field(repr=False)
    name: str | None = field(repr=False)
    dob_str: str | None = field(repr=False)
    dob: date | None = field(repr=False)


def clean_lookup_args(
    code: object = None,
    name: object = None,
    dob: object = None,
) -> CleanedLookupArgs:
    """Strip lookup strings and parse ISO date without inventing defaults.

    Non-string or empty inputs become ``None``; whitespace-only strings strip to ``""``
    so callers that distinguish blank input from omitted input keep their exact behaviour.
    """
    cleaned_code = code.strip() if isinstance(code, str) and code else None
    cleaned_name = name.strip() if isinstance(name, str) and name else None
    cleaned_dob_str = dob.strip() if isinstance(dob, str) and dob else None
    parsed_dob = parse_iso_date(cleaned_dob_str) if cleaned_dob_str is not None else None
    return CleanedLookupArgs(
        code=cleaned_code,
        name=cleaned_name,
        dob_str=cleaned_dob_str,
        dob=parsed_dob,
    )


def check_lookup_allowed(
    turn: VoiceTurnState,
    *,
    code: str | None = None,
    name: str | None = None,
    dob: str | None = None,
) -> GuardDecision:
    """Require a confirmed voice readback before verify_patient runs (owner decision D4)."""
    cleaned = clean_lookup_args(code=code, name=name, dob=dob)
    if cleaned.dob_str is not None and cleaned.dob is None:
        return GuardDecision(allowed=True)

    code_only = cleaned.code is not None and cleaned.name is None and cleaned.dob is None
    if (
        code_only
        and cleaned.code is not None
        and not is_valid_confirmation_code(normalize_confirmation_code(cleaned.code))
    ):
        return GuardDecision(
            allowed=False,
            code="code_not_understood",
            reason="code_not_understood",
            message=(
                "That confirmation code was not understood as a valid 8-character code. "
                "Ask the caller for the confirmation code again, and offer to look up "
                "by full name and date of birth if it happens twice."
            ),
        )

    try:
        search_req = SearchAppointmentsRequest(
            code=cleaned.code,
            name=cleaned.name,
            dob=cleaned.dob,
        )
    except ValidationError:
        return GuardDecision(allowed=True)

    key = lookup_key(code=search_req.code, name=search_req.name, dob=search_req.dob)
    if turn.readback_status(ReadbackKind.LOOKUP, key) is ReadbackStatus.CONFIRMED:
        return GuardDecision(allowed=True)
    return GuardDecision(
        allowed=False,
        code="lookup_readback_required",
        reason="lookup_readback_required",
        message=(
            "The caller must confirm the lookup details before verifying. "
            "Wait for their 'yes', then call verify_patient again with the same details."
        ),
    )


def should_clear_stale_pending_action(
    state: ReadableState,
    *,
    now: datetime,
    include_current_turn: bool = False,
) -> bool:
    """Return True if a pending action is expired or came from an earlier typed turn.

    Called at the end of a typed user turn. A proposal created during the current turn
    has ``proposed_at_turn == get_turn_count(state)`` and is kept; any proposal from an
    earlier turn that was not committed or replaced during this turn is stale and cleared.

    ``include_current_turn=True`` is for turns that failed (timeout, model error, cancel)
    before the readback card was shown: the patient never saw that proposal, so it must
    not stay confirmable by a later "okay" or a Confirm button.
    """
    pending = get_pending_action(state)
    if pending is None:
        return False
    if include_current_turn:
        return True
    return pending.is_expired(now) or get_turn_count(state) > pending.proposed_at_turn


def check_slot_offered(
    state: ReadableState,
    *,
    slot_id: str,
    for_appointment_id: UUID | None = None,
) -> GuardDecision:
    """Verify slot_ref / slot_id came from find_available_slots and respects appointment scoping."""
    offered = resolve_slot_ref(state, slot_id)
    if offered is None:
        return GuardDecision(
            allowed=False,
            code=ErrorCode.INVALID_SLOT_ID.value,
            reason="slot_not_offered",
            message=(
                "That slot_ref was not returned by find_available_slots in this session. "
                "Search availability first and use an offered slot_ref."
            ),
        )
    if for_appointment_id is None:
        if offered.for_appointment_id is not None:
            return GuardDecision(
                allowed=False,
                code=ErrorCode.SLOT_SCOPE_MISMATCH.value,
                reason="slot_scope_mismatch",
                message=(
                    "That slot is scoped to modifying an existing appointment and cannot be "
                    "used for a new booking. Call find_available_slots without for_appointment_id."
                ),
            )
    elif (
        offered.for_appointment_id is not None and offered.for_appointment_id != for_appointment_id
    ):
        return GuardDecision(
            allowed=False,
            code=ErrorCode.SLOT_SCOPE_MISMATCH.value,
            reason="slot_scope_mismatch",
            message="That slot is scoped to a different appointment.",
        )
    return GuardDecision(allowed=True)


def check_turn_limit(
    *,
    current_turn_count: int,
    max_turns: int = DEFAULT_MAX_TURNS_PER_SESSION,
) -> GuardDecision:
    """Enforce the per-session user-turn abuse cap (default 40 turns)."""
    if current_turn_count >= max_turns:
        return GuardDecision(
            allowed=False,
            code="turn_limit_exceeded",
            reason="turn_limit_exceeded",
            message="Maximum number of turns for this chat session has been reached.",
        )
    return GuardDecision(allowed=True)


def check_llm_call_limit(
    *,
    current_llm_calls: int,
    max_llm_calls: int = DEFAULT_MAX_LLM_CALLS_PER_TURN,
) -> GuardDecision:
    """Enforce the per-turn LLM call abuse cap (default 8 calls/turn)."""
    if current_llm_calls > max_llm_calls:
        return GuardDecision(
            allowed=False,
            code="llm_call_limit_exceeded",
            reason="llm_call_limit_exceeded",
            message="Maximum number of model steps for this turn has been reached.",
        )
    return GuardDecision(allowed=True)


# --- booking identity provenance (M9 live finding) ----------------------------------------

_MONTHS = {
    name: index
    for index, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))
_ISO_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_NUMERIC_RE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{2}|\d{4})\b")
_MONTH_FIRST_RE = re.compile(
    rf"\b({_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.IGNORECASE
)
_DAY_FIRST_RE = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_ALT})\.?,?\s+(\d{{4}})\b", re.IGNORECASE
)


def _normalize_words(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(c for c in folded if not unicodedata.combining(c)).lower()
    return re.findall(r"[a-z0-9]+", ascii_text)


def _full_year(year: int) -> int:
    return year if year >= 100 else (1900 + year if year > 30 else 2000 + year)


def _dates_in(text: str) -> set[date]:
    """Every calendar date written in ``text`` in a common format (both m/d and d/m orders)."""
    found: set[date] = set()

    def add(year: int, month: int, day: int) -> None:
        try:
            found.add(date(_full_year(year), month, day))
        except ValueError:
            return

    for y, m, d in _ISO_RE.findall(text):
        add(int(y), int(m), int(d))
    for a, b, y in _NUMERIC_RE.findall(text):
        add(int(y), int(a), int(b))
        add(int(y), int(b), int(a))
    for month, d, y in _MONTH_FIRST_RE.findall(text):
        add(int(y), _MONTHS[month.lower()], int(d))
    for d, month, y in _DAY_FIRST_RE.findall(text):
        add(int(y), _MONTHS[month.lower()], int(d))
    return found


def check_identity_from_patient(
    *,
    patient_name: str,
    patient_dob: str,
    patient_texts: Sequence[str],
) -> GuardDecision:
    """A booking's name and date of birth must be ones the patient actually typed.

    The live M9 run caught the model proposing bookings for an invented identity ("Jane Doe,
    born January 1, 1990") before asking; the Confirm card does not show the name, so one click
    would book under it. Every word of the name and the exact date of birth must appear in the
    patient's own messages in this conversation.
    """
    blocked = GuardDecision(
        allowed=False,
        code="patient_identity_not_provided",
        reason="identity_not_from_patient",
        message=(
            "Ask the patient for their full name and date of birth and use exactly what they "
            "type. Never invent, assume or use placeholder patient details."
        ),
    )
    try:
        dob = date.fromisoformat(patient_dob.strip())
    except ValueError:
        return blocked
    name_words = _normalize_words(patient_name)
    patient_words = {w for text in patient_texts for w in _normalize_words(text)}
    if not name_words or not all(word in patient_words for word in name_words):
        return blocked
    if not any(dob in _dates_in(text) for text in patient_texts):
        return blocked
    return GuardDecision(allowed=True)
