"""Voice eval case schema: a text eval ``Case`` plus how the caller speaks and behaves.

Voice cases live in ``evals/cases/voice/`` so the text suite (which loads only the top-level
``evals/cases/*.yaml``) is unchanged. Each voice case reuses the text schema for the patient,
seed appointments and expectations, so the world, outcome checks and judge are shared.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from riverbend_evals.cases import CASES_DIR, Case, EvalItem, expand_items

VOICE_CASES_DIR = CASES_DIR / "voice"

EndReasonName = Literal["silence", "caller_ended", "time_limit", "turn_limit", "error"]


class VoiceOptions(BaseModel):
    """How the scripted caller speaks, and the spoken behaviours a case exercises."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    speaker: str | None = Field(
        default=None, description="Local macOS voice name; None uses the system voice."
    )
    noise: bool = Field(default=False, description="Mix recorded-style noise into speech.")
    silent: bool = Field(default=False, description="Say nothing after the greeting.")
    barge_in: str | None = Field(
        default=None, description="Said over the first readback, about 1 s into its audio."
    )
    interrupt: str | None = Field(
        default=None,
        description="Said about 1.5 s into the first spoken reply to the opening request.",
    )
    cough_after_opening: bool = Field(
        default=False, description="A cough-like burst right after the opening request."
    )
    speak_when_working: str | None = Field(
        default=None, description="Said as soon as a tool starts after the openings are used."
    )
    correct_on_readback: str | None = Field(
        default=None, description="Said instead of the yes to the first readback (a correction)."
    )
    slow_lookup_seconds: float = Field(
        default=0.0,
        ge=0.0,
        lt=3.0,
        description="Delay for appointment lookups, so speech can start while one runs.",
    )
    take_slot_on_proposal: bool = Field(
        default=False, description="Another patient books the proposed slot before the yes."
    )
    expect_end: EndReasonName | None = None
    expect_clear: bool = Field(
        default=False, description="The caller's speech must have cut a reply (ClearAudio)."
    )
    expect_emergency_after: str | None = Field(
        default=None,
        description="Scripted line whose turn must be answered with VOICE_EMERGENCY_MESSAGE.",
    )


class VoiceCase(Case):
    """A text ``Case`` with voice options; one phrasing is the usual shape."""

    voice: VoiceOptions = VoiceOptions()

    @model_validator(mode="after")
    def _emergency_line_is_scripted(self) -> VoiceCase:
        line = self.voice.expect_emergency_after
        scripted = {t for turns in self.phrasings.values() for t in turns}
        extra = (self.voice.speak_when_working, self.voice.barge_in, self.voice.interrupt)
        scripted |= {t for t in extra if t is not None}
        if line is not None and line not in scripted:
            msg = f"{self.id}: expect_emergency_after must be one of the case's scripted lines"
            raise ValueError(msg)
        return self


def load_voice_cases(directory: Path = VOICE_CASES_DIR) -> list[VoiceCase]:
    """Load every voice case file; ids must be unique and start with ``voice/``."""
    cases: list[VoiceCase] = []
    for path in sorted(directory.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
        if not isinstance(raw, list):
            msg = f"{path.name}: expected a list of cases"
            raise ValueError(msg)
        cases.extend(VoiceCase.model_validate(entry) for entry in raw)
    seen: set[str] = set()
    for case in cases:
        if not case.id.startswith("voice/"):
            msg = f"Voice case id {case.id!r} must start with 'voice/'"
            raise ValueError(msg)
        if case.id in seen:
            msg = f"Duplicate voice case id {case.id!r}"
            raise ValueError(msg)
        seen.add(case.id)
    return cases


def voice_items(cases: list[VoiceCase]) -> list[EvalItem]:
    """One eval item per (case, phrasing), as in the text suite."""
    return expand_items(list(cases))


def voice_options(item: EvalItem) -> VoiceOptions:
    """The voice options of an item (plain text cases get the defaults)."""
    case = item.case
    return case.voice if isinstance(case, VoiceCase) else VoiceOptions()
