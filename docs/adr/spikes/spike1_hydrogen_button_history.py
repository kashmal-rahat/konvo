"""Spike 1 (ADR-001): Verify gemini-4-hydrogen accepts gateway-written text-only events.

Confirms that after a direct zero-LLM button commit (appending text-only ``user`` and ``model``
events with zero synthetic ``functionCall`` parts), ``gemini-4-hydrogen`` returns HTTP 200 with
zero ``thought_signature`` errors and recalls the booking coherently on the next typed turn.

Requires live GCP ADC credentials and ``GOOGLE_CLOUD_PROJECT`` in the environment.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

from google.adk.agents import LlmAgent
from google.adk.events import Event, EventActions
from google.adk.planners import BuiltInPlanner
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types


def fake_propose_booking(slot_label: str, patient_name: str) -> dict[str, str]:
    """Propose booking an appointment slot for a patient."""
    return {
        "status": "proposed",
        "pending_action_id": "pa-spike-1",
        "readback": f"Book Follow-up Visit on {slot_label} for {patient_name}.",
    }


async def main() -> None:
    """Run the live two-turn Hydrogen text-only button-commit history spike."""
    project = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if not project:
        print("ERROR: Set GOOGLE_CLOUD_PROJECT in the environment before running.", file=sys.stderr)
        raise SystemExit(1)

    os.environ["GOOGLE_CLOUD_LOCATION"] = os.environ.get("GOOGLE_CLOUD_LOCATION", "us")
    os.environ["GOOGLE_GENAI_USE_ENTERPRISE"] = "TRUE"

    model_name = os.environ.get("AGENT_MODEL", "gemini-4-hydrogen")
    agent = LlmAgent(
        name="spike1_agent",
        model=model_name,
        instruction=(
            "You are Riverbend General Hospital's scheduling assistant. "
            "When asked to book a Follow-up Visit on Tue Dec 1 10:30 AM MST for Jane Doe, "
            "call fake_propose_booking and then read back the proposal and ask the user to "
            "confirm. Keep replies concise."
        ),
        tools=[fake_propose_booking],
        planner=BuiltInPlanner(
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.LOW,
                include_thoughts=False,
            )
        ),
    )

    session_service = InMemorySessionService()
    runner = Runner(agent=agent, app_name="spike1", session_service=session_service)
    await session_service.create_session(app_name="spike1", user_id="u1", session_id="s1")

    t0 = time.perf_counter()
    turn1_text: list[str] = []
    async for ev in runner.run_async(
        user_id="u1",
        session_id="s1",
        new_message=types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text=(
                        "Please book a Follow-up Visit for Jane Doe on Tue Dec 1 at 10:30 AM MST."
                    )
                )
            ],
        ),
    ):
        if ev.content and ev.content.parts:
            for part in ev.content.parts:
                if part.text:
                    turn1_text.append(part.text)
    print(f"Turn 1 ({time.perf_counter() - t0:.2f}s): {''.join(turn1_text).strip()}")

    session = await session_service.get_session(app_name="spike1", user_id="u1", session_id="s1")
    if session is None:
        raise RuntimeError("Session disappeared unexpectedly.")
    await session_service.append_event(
        session,
        Event(
            invocation_id="btn-confirm-1",
            author="user",
            content=types.Content(
                role="user",
                parts=[types.Part.from_text(text="[pressed Confirm]")],
            ),
        ),
    )
    await session_service.append_event(
        session,
        Event(
            invocation_id="btn-confirm-1",
            author="spike1_agent",
            content=types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=(
                            "Booked: Follow-up Visit, Tue Dec 1, 2026 at 10:30 AM MST. "
                            "Confirmation code 7KQ4-M2XD."
                        )
                    )
                ],
            ),
            actions=EventActions(
                state_delta={
                    "pending_action": None,
                    "last_action_outcome": {
                        "action_type": "book",
                        "status": "succeeded",
                        "summary": "Booked Follow-up Visit on Tue Dec 1, 2026 at 10:30 AM MST",
                        "code_last4": "M2XD",
                    },
                }
            ),
        ),
    )

    t0 = time.perf_counter()
    turn2_text: list[str] = []
    async for ev in runner.run_async(
        user_id="u1",
        session_id="s1",
        new_message=types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text="Great! Can you repeat my confirmation code and appointment time?"
                )
            ],
        ),
    ):
        if ev.content and ev.content.parts:
            for part in ev.content.parts:
                if part.text:
                    turn2_text.append(part.text)
    final_turn2 = "".join(turn2_text).strip()
    print(f"Turn 2 ({time.perf_counter() - t0:.2f}s): {final_turn2}")
    if "7KQ4-M2XD" not in final_turn2 and "7KQ4M2XD" not in final_turn2:
        raise RuntimeError("Model did not recall the button-committed confirmation code.")
    print("SPIKE 1 PASSED")


if __name__ == "__main__":
    asyncio.run(main())
