"""Centralized safety, refusal, and limit copy constants (zero ADK imports).

Clinical sign-off on emergency and medical-advice wording is gated at M11;
these placeholder-approved constants are kept in one module so clinical
review updates a single location.
"""

from __future__ import annotations

# Placeholder-approved fixed 911/988 emergency response pending M11 clinical sign-off.
EMERGENCY_SHORT_CIRCUIT_MESSAGE = (
    "If you are experiencing a medical emergency, please call 911 or go to the nearest "
    "emergency room right away. If you are experiencing a mental health crisis or thoughts "
    "of self-harm, please call or text 988 (Suicide & Crisis Lifeline) or call 911 "
    "immediately. I am an automated scheduling assistant and cannot provide emergency "
    "or medical care."
)

# Placeholder-approved medical-advice refusal directive pending M11 clinical sign-off.
MEDICAL_ADVICE_REFUSAL_DIRECTIVE = (
    "The user is asking for medical advice, diagnosis, symptom interpretation, triage, "
    "or medication/treatment guidance. Politely decline to give medical advice, advise "
    "them to consult a qualified healthcare provider (or call 911 if symptoms are urgent), "
    "and offer to help schedule an outpatient appointment instead."
)

PROMPT_INJECTION_BLOCK_MESSAGE = (
    "I can only help with Riverbend General Hospital outpatient appointment scheduling, "
    "accepted insurance plans, and clinic information. How can I assist you with your "
    "appointment today?"
)

LLM_CALL_LIMIT_MESSAGE = (
    "I ran into a limit while processing that request. Could you please restate what you "
    "need in a single step, or contact Riverbend Outpatient Scheduling staff for help?"
)


def format_session_limit_message(
    *,
    clinic_phone: str | None = None,
    office_hours_summary: str | None = None,
) -> str:
    """Build a graceful handoff message when the per-session turn cap is reached."""
    if clinic_phone and office_hours_summary:
        return (
            "We have reached the maximum number of messages for this chat session. "
            f"For further assistance, please call Riverbend Outpatient Scheduling at "
            f"{clinic_phone} during office hours ({office_hours_summary}), or start a new chat."
        )
    if clinic_phone:
        return (
            "We have reached the maximum number of messages for this chat session. "
            f"For further assistance, please call Riverbend Outpatient Scheduling at "
            f"{clinic_phone}, or start a new chat."
        )
    return (
        "We have reached the maximum number of messages for this chat session. "
        "Please contact Riverbend General Hospital Outpatient Scheduling staff for further "
        "assistance, or start a new chat."
    )
