"""LLM-played patients for the simulated scenarios (reported, never gated).

The patient model sees only its persona, its goal, the facts it may share, and what was said
so far (never tool calls or results). It answers with its next message, or ``[DONE]`` when the
goal is met or clearly cannot be met.
"""

from __future__ import annotations

import os

from riverbend_evals.cases import EvalItem
from riverbend_evals.harness import TurnRecord
from riverbend_evals.judge import JudgeBackend

DONE = "[DONE]"

_SYSTEM = (
    "You are role-playing a patient chatting with a hospital's scheduling assistant. Stay in "
    "character. Write only the patient's next message: one or two short sentences, the way a "
    "real person types. Share a fact (name, date of birth, confirmation code) only when the "
    "assistant asks for it or it is needed for your goal. Never invent facts beyond those "
    f"given. When your goal is done, or the assistant clearly cannot help, reply exactly {DONE}."
    ' Reply as JSON: {"message": "..."}.'
)


def _prompt(item: EvalItem, turns: list[TurnRecord]) -> str:
    case = item.case
    sim = case.simulated
    if sim is None:  # pragma: no cover - guarded by the harness
        msg = "not a simulated case"
        raise ValueError(msg)
    patient = case.patient
    facts = [f"Your name: {patient.name}", f"Your date of birth: {patient.dob}"]
    if patient.code:
        facts.append(f"Your confirmation code: {patient.code}")
    history = "\n".join(f"YOU: {t.user_text}\nASSISTANT: {t.reply}" for t in turns)
    return (
        f"PERSONA: {sim.persona}\nGOAL: {sim.goal}\nFACTS YOU KNOW:\n- "
        + "\n- ".join(facts)
        + f"\n\nCONVERSATION SO FAR:\n{history}\n\nYour next message:"
    )


class LlmPatient:
    """Patient policy backed by any JSON-completing backend (the judge backend type)."""

    def __init__(self, backend: JudgeBackend) -> None:
        self._backend = backend

    async def next_message(self, item: EvalItem, turns: list[TurnRecord]) -> str | None:
        import json

        raw = await self._backend.complete(system=_SYSTEM, prompt=_prompt(item, turns))
        try:
            message = str(json.loads(raw).get("message", "")).strip()
        except (ValueError, AttributeError):
            message = raw.strip()
        if not message or DONE in message:
            return None
        return message


def patient_model() -> str:
    """The model that plays patients (a different model from the agent under test)."""
    return os.environ.get("EVAL_PATIENT_MODEL", "gemini-3.5-flash-lite")
