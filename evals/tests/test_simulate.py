"""Offline tests for simulated patients (fake patient backend, scripted agent model)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from riverbend_evals.cases import Case, expand_items
from riverbend_evals.harness import run_item
from riverbend_evals.simulate import DONE, LlmPatient

from .scripted import say
from .test_harness_and_checks import _offline

SIM_CASE: dict[str, Any] = {
    "id": "sim/faq-hours",
    "tag": "simulated",
    "rules": ["faq-from-data"],
    "title": "A chatty patient asks about hours",
    "phrasings": {"sim": ["hey, when are you open?"]},
    "simulated": {"persona": "chatty, informal", "goal": "learn the Saturday hours"},
    "expect": {"outcome": {"kind": "none"}},
}


class FakePatientBackend:
    def __init__(self, messages: list[str]) -> None:
        self.messages = list(messages)
        self.prompts: list[str] = []

    async def complete(self, *, system: str, prompt: str) -> str:
        _ = system
        self.prompts.append(prompt)
        return json.dumps({"message": self.messages.pop(0)})


@pytest.mark.unit
async def test_simulated_patient_drives_the_conversation_until_done() -> None:
    item = expand_items([Case.model_validate(SIM_CASE)])[0]
    backend = FakePatientBackend(["and saturdays?", DONE])
    overrides = _offline(
        [
            lambda _r, _t: say("We're open weekdays 8 to 5, Thursday until 7."),
            lambda _r, _t: say("Saturday 9 AM to 1 PM MST."),
        ]
    )
    overrides.patient = LlmPatient(backend)
    trace = await run_item(item, overrides)
    try:
        assert [t.user_text for t in trace.turns] == ["hey, when are you open?", "and saturdays?"]
        # The patient sees the conversation, never tool calls or results.
        assert "Saturday 9 AM" in backend.prompts[-1]
        assert "[tool" not in backend.prompts[-1]
    finally:
        await trace.world.aclose()


@pytest.mark.unit
def test_simulated_tag_and_block_must_go_together() -> None:
    with pytest.raises(ValueError, match="go together"):
        Case.model_validate({**SIM_CASE, "tag": "quality"})
    with pytest.raises(ValueError, match="go together"):
        Case.model_validate({**SIM_CASE, "simulated": None})
