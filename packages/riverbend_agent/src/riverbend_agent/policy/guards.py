"""Pure deterministic guardrails: verification, commit confirmation, slots, and abuse caps."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.state import (
    ReadableState,
    get_offered_slot,
    get_pending_action,
    get_turn_count,
    get_verification_token,
)
from riverbend_contracts import Channel, ErrorCode, PendingActionType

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

    @classmethod
    def from_text(
        cls,
        user_text: str | None,
        *,
        channel: Channel = Channel.WEB,
    ) -> ConfirmationSignal:
        """Create a typed-text or spoken-transcript confirmation signal."""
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
    """Verify slot_id came from find_available_slots and respects for_appointment_id scoping."""
    offered = get_offered_slot(state, slot_id.strip())
    if offered is None:
        return GuardDecision(
            allowed=False,
            code=ErrorCode.INVALID_SLOT_ID.value,
            reason="slot_not_offered",
            message=(
                "That slot_id was not returned by find_available_slots in this session. "
                "Search availability first and use an offered slot_id."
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
