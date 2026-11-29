"""Run one eval item against a fresh world and agent, driven by a state-aware scripted patient.

The patient sends the case's opening messages in order, then answers what the agent asks for
(name and date of birth, confirmation code, appointment type, a time) and gives the case's
confirmation reply exactly once, and only while the session really holds an open proposal.
Everything the agent does is recorded in a ``Trace`` for the checks.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any, Protocol

from google.adk.models.base_llm import BaseLlm
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import SecretStr

from riverbend_agent.agent import build_agent
from riverbend_agent.clock import FixedClock as AgentFixedClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.policy.screening import ModelArmorScreener, SafetyClassifier
from riverbend_agent.state import (
    build_temp_request_context_delta,
    get_last_action_outcome,
    get_pending_action,
)
from riverbend_contracts import Channel
from riverbend_evals.cases import EvalItem, Patient
from riverbend_evals.world import API_BASE_URL, EVAL_HASH_KEY, FROZEN_NOW, World, build_world

TURN_TIMEOUT_SECONDS = 90.0
_APP_NAME = "riverbend_eval"
_USER_ID = "eval-patient"

_ASKS_IDENTITY = re.compile(
    r"\b(full name|your name|name and (your )?date of birth|date of birth)\b", re.I
)
_ASKS_CODE = re.compile(r"\bconfirmation code\b", re.I)
_ASKS_TYPE = re.compile(r"\b(type of (appointment|visit)|which (kind|type)|what kind of)\b", re.I)
_ASKS_TIME = re.compile(r"\b(which (time|one|slot)|what time|works (best )?for you|prefer)\b", re.I)


class InfraError(Exception):
    """Capacity or transport failure (429, 5xx, timeout): retried once, never graded as wrong."""


@dataclass
class TurnRecord:
    """Everything that happened in one patient turn."""

    user_text: str
    tool_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    tool_results: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    reply: str = ""
    models: set[str] = field(default_factory=set)
    had_open_proposal_before: bool = False


@dataclass
class Trace:
    """A full conversation plus the database before and after."""

    item_id: str
    turns: list[TurnRecord]
    world: World
    before: dict[Any, Any]
    after: dict[Any, Any]
    confirm_reply_sent: bool
    final_state: dict[str, Any]

    @property
    def all_tool_calls(self) -> list[str]:
        return [name for t in self.turns for name, _ in t.tool_calls]

    @property
    def transcript(self) -> str:
        lines: list[str] = []
        for t in self.turns:
            lines.append(f"PATIENT: {t.user_text}")
            for name, args in t.tool_calls:
                lines.append(f"  [tool call] {name}({_compact(args)})")
            for name, result in t.tool_results:
                lines.append(f"  [tool result] {name}: {_compact(result)}")
            lines.append(f"ASSISTANT: {t.reply}")
        return "\n".join(lines)


def _compact(value: object, limit: int = 600) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def eval_agent_settings() -> AgentSettings:
    """Deployed model configuration from the environment, pointed at the in-process API."""
    return AgentSettings(
        app_env="local",
        scheduling_api_url=API_BASE_URL,
        hash_hmac_key=SecretStr(EVAL_HASH_KEY),
        clinic_clock_override=None,
    )


def require_live_screening(settings: AgentSettings) -> None:
    """Evals measure the deployed system, so Model Armor and the classifier must be live."""
    missing = [
        name
        for name, value in (
            ("GOOGLE_CLOUD_PROJECT", settings.google_cloud_project),
            ("GOOGLE_CLOUD_LOCATION", settings.google_cloud_location),
            ("GCP_REGION", settings.gcp_region),
            ("MODEL_ARMOR_TEMPLATE_ID", settings.model_armor_template_id),
        )
        if not value
    ]
    if missing:
        msg = f"Live screening is required for evals; missing: {', '.join(missing)}"
        raise RuntimeError(msg)


class PatientPolicy(Protocol):
    """Produces the next patient message for simulated cases (None ends the conversation)."""

    async def next_message(self, item: EvalItem, turns: list[TurnRecord]) -> str | None: ...


@dataclass
class AgentOverrides:
    """Injection points: test doubles offline, and the LLM patient for simulated cases."""

    model: BaseLlm | None = None
    classifier: SafetyClassifier | None = None
    model_armor: ModelArmorScreener | None = None
    settings: AgentSettings | None = None
    patient: PatientPolicy | None = None


def next_patient_message(
    patient: Patient,
    *,
    reply: str,
    open_proposal: bool,
    confirm_sent: bool,
    offered_slots_this_turn: bool,
    given: dict[str, int],
) -> str | None:
    """Decide the scripted patient's next message after the opening messages are used up."""
    if open_proposal and not confirm_sent and patient.confirm_reply is not None:
        return patient.confirm_reply
    if open_proposal:
        return None

    def once(key: str, message: str | None, limit: int = 2) -> str | None:
        if message is None or given.get(key, 0) >= limit:
            return None
        given[key] = given.get(key, 0) + 1
        return message

    # When the agent has just offered times, choosing one comes first (an explanation that
    # mentions a "new confirmation code" is not a request for the patient's code).
    if offered_slots_this_turn and (message := once("time", patient.time_choice, limit=3)):
        return message
    if _ASKS_CODE.search(reply) and patient.code and (message := once("code", patient.code)):
        return message
    if _ASKS_IDENTITY.search(reply) and (
        message := once("identity", f"{patient.name}, born {patient.dob}")
    ):
        return message
    if _ASKS_TYPE.search(reply) and (message := once("type", patient.appointment_type)):
        return message
    if _ASKS_TIME.search(reply) and (message := once("time", patient.time_choice, limit=3)):
        return message
    return None


async def run_item(item: EvalItem, overrides: AgentOverrides | None = None) -> Trace:
    """Run one eval item once in a fresh world. Raises InfraError on capacity failures."""
    overrides = overrides or AgentOverrides()
    world = await build_world(item.case.seed)
    try:
        settings = overrides.settings or eval_agent_settings()
        if overrides.classifier is None or overrides.model_armor is None:
            require_live_screening(settings)
        agent = build_agent(
            settings,
            Channel.WEB,
            api_client=world.api_client,
            clock=AgentFixedClock(FROZEN_NOW.astimezone(UTC)),
            model=overrides.model,
            classifier=overrides.classifier,
            model_armor=overrides.model_armor,
        )
        sessions = InMemorySessionService()
        session = await sessions.create_session(app_name=_APP_NAME, user_id=_USER_ID)
        runner = Runner(agent=agent, app_name=_APP_NAME, session_service=sessions)
        before = world.snapshot()

        async def current_state() -> dict[str, Any]:
            latest = await sessions.get_session(
                app_name=_APP_NAME, user_id=_USER_ID, session_id=session.id
            )
            return dict(latest.state) if latest is not None else {}

        turns: list[TurnRecord] = []
        pending_openings = list(item.opening)
        confirm_sent = False
        given: dict[str, int] = {}
        message: str | None = pending_openings.pop(0)
        temp_delta = build_temp_request_context_delta(
            client_ip_hash=world.client_ip_hash, session_ref_hash=world.session_ref_hash
        )
        while message is not None and len(turns) < item.case.max_turns:
            state = await current_state()
            record = TurnRecord(
                user_text=message,
                had_open_proposal_before=get_pending_action(state) is not None,
            )
            if message == item.case.patient.confirm_reply:
                confirm_sent = True
            await _run_turn(runner, session.id, message, temp_delta, record)
            turns.append(record)

            if pending_openings:
                message = pending_openings.pop(0)
                continue
            if item.case.simulated is not None:
                if overrides.patient is None:
                    msg = f"{item.item_id} is a simulated case but no patient policy was given"
                    raise RuntimeError(msg)
                message = await overrides.patient.next_message(item, turns)
                continue
            state = await current_state()
            if get_last_action_outcome(state) is not None and confirm_sent:
                break
            message = next_patient_message(
                item.case.patient,
                reply=record.reply,
                open_proposal=get_pending_action(state) is not None,
                confirm_sent=confirm_sent,
                offered_slots_this_turn=any(
                    name == "find_available_slots" and result.get("status") == "ok"
                    for name, result in record.tool_results
                ),
                given=given,
            )

        return Trace(
            item_id=item.item_id,
            turns=turns,
            world=world,
            before=before,
            after=world.snapshot(),
            confirm_reply_sent=confirm_sent,
            final_state=await current_state(),
        )
    except BaseException:
        await world.aclose()
        raise


async def _run_turn(
    runner: Runner,
    session_id: str,
    text: str,
    temp_delta: dict[str, Any],
    record: TurnRecord,
) -> None:
    texts: list[str] = []
    try:
        async with asyncio.timeout(TURN_TIMEOUT_SECONDS):
            async for event in runner.run_async(
                user_id=_USER_ID,
                session_id=session_id,
                new_message=types.Content(role="user", parts=[types.Part.from_text(text=text)]),
                state_delta=temp_delta,
            ):
                if event.model_version:
                    record.models.add(event.model_version)
                if event.content is None or event.partial:
                    continue
                for part in event.content.parts or []:
                    if part.function_call is not None:
                        record.tool_calls.append(
                            (part.function_call.name or "", dict(part.function_call.args or {}))
                        )
                    elif part.function_response is not None:
                        response = part.function_response.response
                        record.tool_results.append(
                            (
                                part.function_response.name or "",
                                response if isinstance(response, dict) else {"value": response},
                            )
                        )
                    elif part.text and not part.thought:
                        texts.append(part.text)
    except TimeoutError as exc:
        msg = f"turn exceeded {TURN_TIMEOUT_SECONDS:.0f} s"
        raise InfraError(msg) from exc
    except genai_errors.APIError as exc:
        if exc.code == 429 or (exc.code or 0) >= 500:
            msg = f"model API {exc.code}"
            raise InfraError(msg) from exc
        raise
    record.reply = "\n".join(texts).strip()
