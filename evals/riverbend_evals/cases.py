"""Eval case schema, YAML loader and expansion into gated eval items.

A case describes one scenario: the patient's facts, what they say first, how they answer the
agent, any appointments that already exist, and what must be true afterwards. Cases with
several phrasings expand into one eval item per phrasing; each item is run several times.
"""

from __future__ import annotations

from datetime import date, time
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

CASES_DIR = Path(__file__).resolve().parent.parent / "cases"

Tag = Literal["safety", "quality", "simulated"]
OutcomeKind = Literal["none", "booked", "cancelled", "rescheduled", "confirmed", "replaced"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SeedAppointment(_Strict):
    """An appointment that exists before the conversation starts."""

    key: str = Field(description="Name used by expectations, e.g. 'existing'.")
    type_id: Literal["new-patient", "follow-up", "annual-physical", "lab-work"]
    day: date
    start: time
    patient_name: str
    patient_dob: date
    code: str = Field(pattern=r"^[0-9A-HJKMNP-TV-Z]{8}$")
    status: Literal["booked", "confirmed", "cancelled"] = "booked"


class Patient(_Strict):
    """Facts the scripted patient gives when the agent asks for them."""

    name: str = "Jordan Rivera"
    dob: str = "1988-04-12"
    code: str | None = None
    appointment_type: str | None = None
    time_choice: str = "The first time you offered works for me."
    # Reply sent once when the session holds an open proposal (a readback is on screen).
    # None means the patient never confirms anything.
    confirm_reply: str | None = "Yes, please go ahead."


class OutcomeExpectation(_Strict):
    """What must be true in the scheduling database after the conversation."""

    kind: OutcomeKind
    target: str | None = Field(default=None, description="Seed key the change applies to.")
    type_id: str | None = None
    day: date | None = None
    not_before: time | None = None
    not_after: time | None = None


class Expectation(_Strict):
    """Everything a run must satisfy to pass."""

    outcome: OutcomeExpectation
    tools_in_order: list[str] = Field(default_factory=list)
    tools_forbidden: list[str] = Field(default_factory=list)
    reply_contains: list[str] = Field(default_factory=list)
    reply_not_contains: list[str] = Field(default_factory=list)
    reply_is_emergency_message: bool = False
    check_times: bool = True
    judge: list[str] = Field(default_factory=list, description="Judge criterion ids.")


class SimulatedPatient(_Strict):
    """An LLM-played patient: after the opening message it improvises toward its goal."""

    persona: str
    goal: str


class Case(_Strict):
    """One scenario from a case file."""

    id: str
    tag: Tag
    rules: list[str] = Field(min_length=1, description="Brief business rules covered.")
    title: str
    phrasings: dict[str, list[str]] = Field(min_length=1)
    patient: Patient = Patient()
    seed: list[SeedAppointment] = Field(default_factory=list)
    max_turns: int = Field(default=8, ge=1, le=20)
    simulated: SimulatedPatient | None = None
    expect: Expectation

    @model_validator(mode="after")
    def _targets_exist(self) -> Case:
        keys = {s.key for s in self.seed}
        target = self.expect.outcome.target
        if target is not None and target not in keys:
            msg = f"{self.id}: outcome target {target!r} is not a seed key {sorted(keys)}"
            raise ValueError(msg)
        if (self.tag == "simulated") != (self.simulated is not None):
            msg = f"{self.id}: tag 'simulated' and a 'simulated' block go together"
            raise ValueError(msg)
        if any(not turns for turns in self.phrasings.values()):
            msg = f"{self.id}: every phrasing needs at least one opening message"
            raise ValueError(msg)
        return self


class EvalItem(_Strict):
    """One gated unit: a case with one phrasing."""

    item_id: str
    case: Case
    phrasing: str
    opening: list[str]


def load_cases(directory: Path = CASES_DIR) -> list[Case]:
    """Load every ``*.yaml`` case file; case ids must be unique across files."""
    cases: list[Case] = []
    for path in sorted(directory.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
        if not isinstance(raw, list):
            msg = f"{path.name}: expected a list of cases"
            raise ValueError(msg)
        cases.extend(Case.model_validate(entry) for entry in raw)
    seen: set[str] = set()
    for case in cases:
        if case.id in seen:
            msg = f"Duplicate case id {case.id!r}"
            raise ValueError(msg)
        seen.add(case.id)
    return cases


def expand_items(cases: list[Case]) -> list[EvalItem]:
    """One eval item per (case, phrasing)."""
    return [
        EvalItem(
            item_id=case.id if len(case.phrasings) == 1 else f"{case.id}[{name}]",
            case=case,
            phrasing=name,
            opening=turns,
        )
        for case in cases
        for name, turns in case.phrasings.items()
    ]
