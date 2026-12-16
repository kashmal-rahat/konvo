"""Fixed spoken phrase wordings and tool-to-filler mapping for voice calls (V3.2 §1-§2).

All cached phrase wording lives in this module only.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from riverbend_agent.policy.voice_messages import VOICE_EMERGENCY_MESSAGE, VOICE_TROUBLE_MESSAGE


class PhraseKey(StrEnum):
    """Identifier for each cached phrase category synthesized by PhraseBank."""

    GREETING = "greeting"
    LOOKUP = "lookup"
    INSURANCE = "insurance"
    WRITE = "write"
    SLOW = "slow"
    STILL_THERE = "still_there"
    GOODBYE_SILENCE = "goodbye_silence"
    TIME_WARNING = "time_warning"
    GOODBYE_TIME = "goodbye_time"
    TROUBLE = "trouble"
    EMERGENCY = "emergency"


# Owner decision D3 (docs/history/voice-plan/README.md §2).
GREETING_TEXT = (
    "Hi, this is Riverbend's automated scheduling assistant. "
    "I can book, change or cancel a visit, or answer insurance questions. How can I help?"
)

PHRASE_TEXTS: Mapping[PhraseKey, tuple[str, ...]] = {
    PhraseKey.GREETING: (GREETING_TEXT,),
    PhraseKey.LOOKUP: (
        "Let me check that.",
        "One moment while I look.",
        "Let me take a look.",
    ),
    PhraseKey.INSURANCE: (
        "Let me check that plan.",
        "I'll look that up.",
        "Checking our insurance list.",
    ),
    PhraseKey.WRITE: (
        "Okay, I'll do that now.",
        "One moment while I save that.",
        "Working on that now.",
    ),
    PhraseKey.SLOW: ("One moment, please.",),
    PhraseKey.STILL_THERE: ("Are you still there?",),
    PhraseKey.GOODBYE_SILENCE: (
        "I'll end the call now. You can call again or type in the chat. Goodbye.",
    ),
    PhraseKey.TIME_WARNING: ("We have about one minute left on this call.",),
    PhraseKey.GOODBYE_TIME: (
        "We've reached the time limit. Please type in the chat to continue. Goodbye.",
    ),
    PhraseKey.TROUBLE: (VOICE_TROUBLE_MESSAGE,),
    # Cached so the 911/988 message never depends on a live TTS call (V7 safety eval).
    PhraseKey.EMERGENCY: (VOICE_EMERGENCY_MESSAGE,),
}

REQUIRED_PHRASE_KEYS: frozenset[PhraseKey] = frozenset(
    {PhraseKey.GREETING, PhraseKey.TROUBLE, PhraseKey.EMERGENCY}
)

FILLER_PHRASE_KEYS: frozenset[PhraseKey] = frozenset(
    {PhraseKey.LOOKUP, PhraseKey.INSURANCE, PhraseKey.WRITE}
)

TOOL_FILLER_KINDS: Mapping[str, PhraseKey] = {
    "find_available_slots": PhraseKey.LOOKUP,
    "verify_patient": PhraseKey.LOOKUP,
    "get_clinic_info": PhraseKey.LOOKUP,
    "list_appointment_types": PhraseKey.LOOKUP,
    "check_insurance": PhraseKey.INSURANCE,
    "commit_pending_action": PhraseKey.WRITE,
}


def filler_key_for_tool(tool_name: str) -> PhraseKey | None:
    """Return the filler PhraseKey for ``tool_name``, or None if no filler plays."""
    return TOOL_FILLER_KINDS.get(tool_name)
