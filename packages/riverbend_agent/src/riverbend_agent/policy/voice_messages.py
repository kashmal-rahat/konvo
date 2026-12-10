"""Fixed spoken copy constants for the voice channel (zero ADK imports).

Clinical sign-off on emergency wording is still required before real patients;
these placeholder-approved constants live in one module so review updates one place.
"""

from __future__ import annotations

VOICE_EMERGENCY_MESSAGE = (
    "If this is an emergency, call 911 now. If you are thinking about harming yourself, "
    "call or text 988 now. I'm an automated assistant and can't give emergency care."
)

VOICE_OFF_TOPIC_MESSAGE = (
    "I can only help with Riverbend appointments, insurance and clinic information. "
    "What would you like to do?"
)

VOICE_REASK_MESSAGE = "Please say yes or no."

VOICE_TROUBLE_MESSAGE = "Sorry, I'm having trouble. Could you say that again?"

VOICE_STEP_LIMIT_MESSAGE = "Sorry, I couldn't finish that. Could you ask for one thing at a time?"

VOICE_TURN_LIMIT_MESSAGE = (
    "We've reached the limit for this call. Please type in the chat, or call the clinic. Goodbye."
)
