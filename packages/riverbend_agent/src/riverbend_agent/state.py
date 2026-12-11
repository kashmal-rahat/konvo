"""Pydantic-typed ADK session state schema and exclusive state accessors.

All session state reads and writes across riverbend_agent, callbacks, and gateway
MUST go through this module (zero raw dict key access elsewhere).
No raw patient names or dates of birth are ever persisted in session state.
Per-turn ephemeral values strictly use the ADK ``temp:`` prefix.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from riverbend_agent.pending import PendingAction
from riverbend_contracts import AppointmentSlot, AppointmentTypeId, Channel, PendingActionType


class ReadableState(Protocol):
    """Minimal read-only mapping protocol matching ADK State, dict, and MappingProxyType."""

    def __contains__(self, key: str, /) -> bool:
        """Return True if key exists in state."""
        ...

    def __getitem__(self, key: str, /) -> object:
        """Return value for key."""
        ...


class WritableState(ReadableState, Protocol):
    """Minimal writable state protocol matching ADK State and Python dict."""

    def __setitem__(self, key: str, value: object, /) -> None:
        """Assign value for key in state."""
        ...


def _get(state: ReadableState, key: str, default: object = None) -> object:
    try:
        return state[key]
    except KeyError:
        return default


def _as_non_negative_int(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


_MAX_TRACKED_OFFERED_SLOTS = 100

# Persistent session state keys
_KEY_CHANNEL = "channel"
_KEY_VERIFICATION_TOKENS = "verification_tokens"
_KEY_PENDING_ACTION = "pending_action"
_KEY_OFFERED_SLOT_IDS = "offered_slot_ids"
_KEY_OFFERED_SLOTS = "offered_slots"
_KEY_SLOT_REFS = "slot_refs"
_KEY_NEXT_SLOT_REF_SEQ = "next_slot_ref_seq"
_KEY_FAILED_VERIFICATIONS = "failed_verifications"
_KEY_TURN_COUNT = "turn_count"
_KEY_HANDOFF_REQUESTED = "handoff_requested"
_KEY_LAST_ACTION_OUTCOME = "last_action_outcome"
_KEY_CLINIC_CONTACT = "clinic_contact"

# Per-turn ephemeral keys (discarded automatically by ADK after each invocation)
_TEMP_CLIENT_IP_HASH = "temp:client_ip_hash"
_TEMP_SESSION_REF_HASH = "temp:session_ref_hash"
_TEMP_MEDICAL_ADVICE_REFUSAL = "temp:medical_advice_refusal"
_TEMP_USER_MESSAGE_TEXT = "temp:user_message_text"
_TEMP_LAST_SLOTS = "temp:last_slots"
_TEMP_CLINIC_CONTACT = "temp:clinic_contact"
_TEMP_INSTRUCTION_HASH = "temp:instruction_hash"
_TEMP_LLM_CALL_COUNT = "temp:llm_call_count"


class VerificationTokenEntry(BaseModel):
    """Opaque appointment-scoped verification token stored in session state."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    appointment_id: UUID
    token: str = Field(min_length=1, repr=False)
    expires_at: AwareDatetime
    starts_at: AwareDatetime | None = None

    def is_expired(self, now: datetime) -> bool:
        """Return True when the verification token has reached or passed expiry."""
        return now >= self.expires_at


class OfferedSlotEntry(BaseModel):
    """Non-PII metadata for a slot previously returned by find_available_slots."""

    model_config = ConfigDict(extra="forbid")

    slot_id: str = Field(min_length=1)
    slot_ref: str | None = None
    type_id: AppointmentTypeId
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    duration_minutes: int = Field(gt=0)
    display_label: str = Field(min_length=1)
    for_appointment_id: UUID | None = None


class LastActionOutcome(BaseModel):
    """Non-PII summary of the most recent completed or declined write action."""

    model_config = ConfigDict(extra="forbid")

    action_type: PendingActionType
    status: Literal["succeeded", "declined", "failed", "unknown"]
    summary: str = Field(min_length=1)
    appointment_id: UUID | None = None
    code_last4: str | None = Field(default=None, min_length=4, max_length=4)
    occurred_at: AwareDatetime


class TempRequestContext(BaseModel):
    """Per-turn request-scoping headers forwarded from gateway to scheduling-api."""

    model_config = ConfigDict(extra="forbid")

    client_ip_hash: str | None = None
    session_ref_hash: str | None = None


class TempClinicContact(BaseModel):
    """Per-turn cached clinic phone and office hours from get_clinic_info (non-PII)."""

    model_config = ConfigDict(extra="forbid")

    clinic_phone: str = Field(min_length=1)
    office_hours_summary: str = Field(min_length=1)


class AgentSessionState(BaseModel):
    """Typed view of persisted ADK session state (zero raw patient name/DOB)."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    channel: Channel = Channel.WEB
    verification_tokens: dict[str, VerificationTokenEntry] = Field(default_factory=dict)
    pending_action: PendingAction | None = None
    offered_slot_ids: list[str] = Field(default_factory=list)
    offered_slots: dict[str, OfferedSlotEntry] = Field(default_factory=dict)
    slot_refs: dict[str, str] = Field(default_factory=dict)
    next_slot_ref_seq: int = Field(default=1, ge=1)
    failed_verifications: int = Field(default=0, ge=0)
    turn_count: int = Field(default=0, ge=0)
    handoff_requested: bool = False
    last_action_outcome: LastActionOutcome | None = None
    clinic_contact: TempClinicContact | None = None

    def has_active_verification(self, now: datetime) -> bool:
        """Return True if at least one verification token is unexpired."""
        return any(not entry.is_expired(now) for entry in self.verification_tokens.values())


def read_session_state(state: ReadableState) -> AgentSessionState:
    """Parse and validate persisted keys from ADK session state into AgentSessionState."""
    payload: dict[str, Any] = {}
    for key in (
        _KEY_CHANNEL,
        _KEY_VERIFICATION_TOKENS,
        _KEY_PENDING_ACTION,
        _KEY_OFFERED_SLOT_IDS,
        _KEY_OFFERED_SLOTS,
        _KEY_SLOT_REFS,
        _KEY_NEXT_SLOT_REF_SEQ,
        _KEY_FAILED_VERIFICATIONS,
        _KEY_TURN_COUNT,
        _KEY_HANDOFF_REQUESTED,
        _KEY_LAST_ACTION_OUTCOME,
        _KEY_CLINIC_CONTACT,
    ):
        if key in state and state[key] is not None:
            payload[key] = state[key]
    return AgentSessionState.model_validate(payload)


def get_channel(state: ReadableState) -> Channel:
    """Return the session's active interaction channel (defaults to WEB)."""
    raw = _get(state, _KEY_CHANNEL)
    if raw is None:
        return Channel.WEB
    return Channel(str(raw))


def set_channel(state: WritableState, channel: Channel) -> None:
    """Persist the interaction channel."""
    state[_KEY_CHANNEL] = channel.value


def get_verification_token(
    state: ReadableState,
    appointment_id: UUID,
) -> VerificationTokenEntry | None:
    """Return the stored VerificationTokenEntry (even if expired) for appointment_id, or None."""
    tokens = _get(state, _KEY_VERIFICATION_TOKENS)
    if not isinstance(tokens, Mapping):
        return None
    raw = tokens.get(str(appointment_id))
    if raw is None:
        return None
    return VerificationTokenEntry.model_validate(raw)


def get_valid_verification_token(
    state: ReadableState,
    appointment_id: UUID,
    *,
    now: datetime,
) -> VerificationTokenEntry | None:
    """Return the verification token for appointment_id only if present and unexpired."""
    entry = get_verification_token(state, appointment_id)
    if entry is None or entry.is_expired(now):
        return None
    return entry


def store_verification_token(
    state: WritableState,
    appointment_id: UUID,
    token: str,
    expires_at: datetime,
    *,
    starts_at: datetime | None = None,
) -> None:
    """Store an opaque appointment verification token (never stores patient name/DOB)."""
    existing = _get(state, _KEY_VERIFICATION_TOKENS)
    updated: dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}
    entry = VerificationTokenEntry(
        appointment_id=appointment_id,
        token=token,
        expires_at=expires_at,
        starts_at=starts_at,
    )
    updated[str(appointment_id)] = entry.model_dump(mode="json")
    state[_KEY_VERIFICATION_TOKENS] = updated


def clear_verification_token(state: WritableState, appointment_id: UUID) -> None:
    """Remove an expired or invalidated verification token from session state."""
    existing = _get(state, _KEY_VERIFICATION_TOKENS)
    if not isinstance(existing, Mapping):
        return
    key = str(appointment_id)
    if key not in existing:
        return
    updated = dict(existing)
    del updated[key]
    state[_KEY_VERIFICATION_TOKENS] = updated


def get_pending_action(state: ReadableState) -> PendingAction | None:
    """Return the current PendingAction if set, else None."""
    raw = _get(state, _KEY_PENDING_ACTION)
    if raw is None:
        return None
    return PendingAction.model_validate(raw)


def set_pending_action(state: WritableState, pending: PendingAction | None) -> None:
    """Store or clear the active PendingAction in session state."""
    state[_KEY_PENDING_ACTION] = pending.model_dump(mode="json") if pending is not None else None


def record_offered_slots(
    state: WritableState,
    slots: Sequence[AppointmentSlot],
    *,
    for_appointment_id: UUID | None = None,
) -> dict[str, str]:
    """Record offered slots from find_available_slots with monotonic short slot_refs (S1, S2...).

    Returns a mapping ``{signed_slot_id: slot_ref}`` for the recorded slots.
    Evicting slots past ``_MAX_TRACKED_OFFERED_SLOTS`` also removes their ``slot_ref`` entries
    without reusing old ref numbers, so stale refs fail cleanly with ``invalid_slot_id``.
    """
    existing_ids_raw = _get(state, _KEY_OFFERED_SLOT_IDS)
    slot_ids: list[str] = list(existing_ids_raw) if isinstance(existing_ids_raw, list) else []

    existing_slots_raw = _get(state, _KEY_OFFERED_SLOTS)
    slot_map: dict[str, Any] = (
        dict(existing_slots_raw) if isinstance(existing_slots_raw, Mapping) else {}
    )

    existing_refs_raw = _get(state, _KEY_SLOT_REFS)
    slot_refs: dict[str, str] = (
        {str(k): str(v) for k, v in existing_refs_raw.items()}
        if isinstance(existing_refs_raw, Mapping)
        else {}
    )
    raw_seq = _get(state, _KEY_NEXT_SLOT_REF_SEQ, 1)
    next_seq = (
        raw_seq
        if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 1
        else 1
    )

    # Reverse lookup for reusing an existing ref when the exact same signed slot_id is re-offered.
    ref_by_slot_id: dict[str, str] = {sid: ref for ref, sid in slot_refs.items()}
    assigned: dict[str, str] = {}

    for slot in slots:
        ref = ref_by_slot_id.get(slot.slot_id)
        if ref is None:
            ref = f"S{next_seq}"
            next_seq += 1
            slot_refs[ref] = slot.slot_id
            ref_by_slot_id[slot.slot_id] = ref
        assigned[slot.slot_id] = ref

        entry = OfferedSlotEntry(
            slot_id=slot.slot_id,
            slot_ref=ref,
            type_id=slot.type_id,
            starts_at=slot.starts_at,
            ends_at=slot.ends_at,
            duration_minutes=slot.duration_minutes,
            display_label=slot.display_label,
            for_appointment_id=for_appointment_id,
        )
        if slot.slot_id in slot_ids:
            slot_ids.remove(slot.slot_id)
        slot_ids.append(slot.slot_id)
        slot_map[slot.slot_id] = entry.model_dump(mode="json")

    while len(slot_ids) > _MAX_TRACKED_OFFERED_SLOTS:
        evicted = slot_ids.pop(0)
        slot_map.pop(evicted, None)
        evicted_ref = ref_by_slot_id.pop(evicted, None)
        if evicted_ref is not None:
            slot_refs.pop(evicted_ref, None)

    state[_KEY_OFFERED_SLOT_IDS] = slot_ids
    state[_KEY_OFFERED_SLOTS] = slot_map
    state[_KEY_SLOT_REFS] = slot_refs
    state[_KEY_NEXT_SLOT_REF_SEQ] = next_seq
    return assigned


def get_offered_slot(state: ReadableState, slot_id: str) -> OfferedSlotEntry | None:
    """Look up a previously offered slot's metadata by signed slot_id."""
    raw_map = _get(state, _KEY_OFFERED_SLOTS)
    if not isinstance(raw_map, Mapping):
        return None
    raw = raw_map.get(slot_id)
    if raw is None:
        return None
    return OfferedSlotEntry.model_validate(raw)


def resolve_slot_ref(state: ReadableState, slot_ref_or_id: str) -> OfferedSlotEntry | None:
    """Resolve a short per-session slot_ref (e.g. ``S1``) or offered raw slot_id to its entry.

    Checks the per-session ``slot_refs`` table first (case-insensitive, trimmed), then falls
    back to direct lookup in ``offered_slots`` so in-flight sessions or legacy callers passing
    an offered signed ``slot_id`` still pass through the exact same offered/scope gate.
    """
    cleaned = slot_ref_or_id.strip()
    if not cleaned:
        return None
    raw_refs = _get(state, _KEY_SLOT_REFS)
    if isinstance(raw_refs, Mapping):
        mapped = raw_refs.get(cleaned.upper())
        if isinstance(mapped, str):
            return get_offered_slot(state, mapped)
    return get_offered_slot(state, cleaned)


def get_offered_slot_ids(state: ReadableState) -> list[str]:
    """Return all currently tracked offered slot IDs."""
    raw = _get(state, _KEY_OFFERED_SLOT_IDS)
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw]


def get_offered_slots(state: ReadableState) -> list[OfferedSlotEntry]:
    """Return all currently tracked OfferedSlotEntry objects."""
    raw_map = _get(state, _KEY_OFFERED_SLOTS)
    if not isinstance(raw_map, Mapping):
        return []
    return [OfferedSlotEntry.model_validate(item) for item in raw_map.values()]


def get_verified_appointment_times(state: ReadableState, *, now: datetime) -> list[datetime]:
    """Return start timestamps for all currently verified appointments in session state."""
    tokens = _get(state, _KEY_VERIFICATION_TOKENS)
    if not isinstance(tokens, Mapping):
        return []
    times: list[datetime] = []
    for raw in tokens.values():
        entry = VerificationTokenEntry.model_validate(raw)
        if not entry.is_expired(now) and entry.starts_at is not None:
            times.append(entry.starts_at)
    return times


def increment_failed_verifications(state: WritableState) -> int:
    """Increment and return the session's consecutive failed verification count."""
    current = _as_non_negative_int(_get(state, _KEY_FAILED_VERIFICATIONS, 0))
    updated = current + 1
    state[_KEY_FAILED_VERIFICATIONS] = updated
    return updated


def reset_failed_verifications(state: WritableState) -> None:
    """Reset the session's failed verification count after a successful lookup."""
    state[_KEY_FAILED_VERIFICATIONS] = 0


def get_turn_count(state: ReadableState) -> int:
    """Return the session's persisted user-turn count."""
    return _as_non_negative_int(_get(state, _KEY_TURN_COUNT, 0))


def increment_turn_count(state: WritableState) -> int:
    """Increment and return the session's persisted user-turn count."""
    updated = get_turn_count(state) + 1
    state[_KEY_TURN_COUNT] = updated
    return updated


def set_turn_count(state: WritableState, count: int) -> None:
    """Persist the session's user-turn count directly (used by VoiceTurnSource)."""
    if count < 0:
        msg = "turn_count must be non-negative."
        raise ValueError(msg)
    state[_KEY_TURN_COUNT] = count


def mark_handoff_requested(state: WritableState) -> None:
    """Record that a staff handoff was requested during this session."""
    state[_KEY_HANDOFF_REQUESTED] = True


def get_last_action_outcome(state: ReadableState) -> LastActionOutcome | None:
    """Return the most recent action outcome, or None."""
    raw = _get(state, _KEY_LAST_ACTION_OUTCOME)
    if raw is None:
        return None
    return LastActionOutcome.model_validate(raw)


def set_last_action_outcome(
    state: WritableState,
    outcome: LastActionOutcome | None,
) -> None:
    """Persist or clear the most recent action outcome."""
    serialized = outcome.model_dump(mode="json") if outcome is not None else None
    state[_KEY_LAST_ACTION_OUTCOME] = serialized


def get_temp_request_context(state: ReadableState) -> TempRequestContext:
    """Read per-turn hashed IP and session reference headers from temp: state."""
    ip_hash = _get(state, _TEMP_CLIENT_IP_HASH)
    session_hash = _get(state, _TEMP_SESSION_REF_HASH)
    return TempRequestContext(
        client_ip_hash=str(ip_hash) if isinstance(ip_hash, str) and ip_hash else None,
        session_ref_hash=str(session_hash)
        if isinstance(session_hash, str) and session_hash
        else None,
    )


def set_temp_request_context(
    state: WritableState,
    *,
    client_ip_hash: str | None = None,
    session_ref_hash: str | None = None,
) -> None:
    """Store per-turn hashed client IP and session reference under temp: keys."""
    if client_ip_hash is not None:
        state[_TEMP_CLIENT_IP_HASH] = client_ip_hash
    if session_ref_hash is not None:
        state[_TEMP_SESSION_REF_HASH] = session_ref_hash


def get_temp_medical_advice_refusal(state: ReadableState) -> str | None:
    """Read any per-turn medical-advice refusal directive set by screening."""
    val = _get(state, _TEMP_MEDICAL_ADVICE_REFUSAL)
    return str(val) if isinstance(val, str) and val.strip() else None


def set_temp_medical_advice_refusal(
    state: WritableState,
    directive: str | None,
) -> None:
    """Set or clear the per-turn medical-advice refusal directive."""
    state[_TEMP_MEDICAL_ADVICE_REFUSAL] = directive


def get_temp_user_message_text(state: ReadableState) -> str | None:
    """Read the current turn's raw user message text stored transiently for M6 commit matching."""
    val = _get(state, _TEMP_USER_MESSAGE_TEXT)
    return str(val) if isinstance(val, str) else None


def set_temp_user_message_text(state: WritableState, text: str | None) -> None:
    """Store the current turn's user message text under temp: state."""
    state[_TEMP_USER_MESSAGE_TEXT] = text


def get_temp_last_slots(state: ReadableState) -> list[dict[str, Any]]:
    """Read slots emitted during the current turn for gateway SSE slots-card rendering."""
    raw = _get(state, _TEMP_LAST_SLOTS)
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def set_temp_last_slots(
    state: WritableState,
    slots: Sequence[Mapping[str, Any]],
) -> None:
    """Append current-turn slots under temp: state, de-duplicating by slot_id or slot_ref."""
    merged: list[dict[str, Any]] = get_temp_last_slots(state)
    index_by_key: dict[str, int] = {}
    for idx, item in enumerate(merged):
        key = item.get("slot_id") or item.get("slot_ref")
        if key is not None:
            index_by_key[str(key)] = idx
    for raw_slot in slots:
        slot_dict = dict(raw_slot)
        key = slot_dict.get("slot_id") or slot_dict.get("slot_ref")
        if key is not None and str(key) in index_by_key:
            merged[index_by_key[str(key)]] = slot_dict
        else:
            if key is not None:
                index_by_key[str(key)] = len(merged)
            merged.append(slot_dict)
    state[_TEMP_LAST_SLOTS] = merged


def get_temp_clinic_contact(state: ReadableState) -> TempClinicContact | None:
    """Read per-turn cached clinic phone and office hours if get_clinic_info ran this turn."""
    raw = _get(state, _TEMP_CLINIC_CONTACT)
    if raw is None:
        return None
    return TempClinicContact.model_validate(raw)


def get_clinic_contact(state: ReadableState) -> TempClinicContact | None:
    """Read cached non-PII clinic phone/hours (prefers temp:, falls back to session cache)."""
    temp_contact = get_temp_clinic_contact(state)
    if temp_contact is not None:
        return temp_contact
    raw = _get(state, _KEY_CLINIC_CONTACT)
    if raw is None:
        return None
    return TempClinicContact.model_validate(raw)


def set_clinic_contact(
    state: WritableState,
    *,
    clinic_phone: str,
    office_hours_summary: str,
) -> None:
    """Persist grounded non-PII clinic phone and office hours across turns and in temp: state."""
    contact = TempClinicContact(
        clinic_phone=clinic_phone,
        office_hours_summary=office_hours_summary,
    )
    serialized = contact.model_dump(mode="json")
    state[_TEMP_CLINIC_CONTACT] = serialized
    state[_KEY_CLINIC_CONTACT] = serialized


def get_temp_instruction_hash(state: ReadableState) -> str | None:
    """Read the SHA-256 instruction hash recorded for the current turn."""
    val = _get(state, _TEMP_INSTRUCTION_HASH)
    return str(val) if isinstance(val, str) and val else None


def set_temp_instruction_hash(state: WritableState, digest: str) -> None:
    """Store the SHA-256 instruction hash under temp: state."""
    state[_TEMP_INSTRUCTION_HASH] = digest


def get_temp_llm_call_count(state: ReadableState) -> int:
    """Return the per-turn LLM call counter used by M6 abuse caps."""
    return _as_non_negative_int(_get(state, _TEMP_LLM_CALL_COUNT, 0))


def reset_temp_llm_call_count(state: WritableState) -> None:
    """Reset the per-turn LLM call counter to zero at the start of a user turn."""
    state[_TEMP_LLM_CALL_COUNT] = 0


def increment_temp_llm_call_count(state: WritableState) -> int:
    """Increment and return the per-turn LLM call counter."""
    updated = get_temp_llm_call_count(state) + 1
    state[_TEMP_LLM_CALL_COUNT] = updated
    return updated


def build_temp_request_context_delta(
    *,
    client_ip_hash: str | None = None,
    session_ref_hash: str | None = None,
) -> dict[str, Any]:
    """Build a typed temp: state_delta dict for Runner.run_async without raw key access."""
    delta: dict[str, Any] = {}
    if client_ip_hash is not None:
        delta[_TEMP_CLIENT_IP_HASH] = client_ip_hash
    if session_ref_hash is not None:
        delta[_TEMP_SESSION_REF_HASH] = session_ref_hash
    return delta


def extract_commit_state_delta(state: ReadableState) -> dict[str, Any]:
    """Extract persistent non-PII commit state keys for ADK EventActions(state_delta=...)."""
    delta: dict[str, Any] = {}
    for key in (_KEY_PENDING_ACTION, _KEY_LAST_ACTION_OUTCOME, _KEY_VERIFICATION_TOKENS):
        if key in state:
            delta[key] = state[key]
    return delta


def build_decline_state_delta(*, outcome: LastActionOutcome) -> dict[str, Any]:
    """Build a state_delta clearing pending_action and recording a declined LastActionOutcome."""
    return {
        _KEY_PENDING_ACTION: None,
        _KEY_LAST_ACTION_OUTCOME: outcome.model_dump(mode="json"),
    }


def build_clear_pending_state_delta() -> dict[str, Any]:
    """Build a state_delta clearing pending_action."""
    return {_KEY_PENDING_ACTION: None}
