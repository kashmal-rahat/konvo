"""Spike 3 (ADR-003): Empirically observe CascadeLive callback timing under run_live vs run_async.

Runs offline with zero network calls against ``google-adk==2.15.1`` across two turns (Turn 1 calls
the ``get_hours`` tool; Turn 2 answers directly) and records exact callback ordering for
``before_agent``, ``after_agent``, ``before_model``, ``after_model``, ``before_tool``,
``after_tool``, ``inner_llm_call``, ``LiveIngress``, and ``LiveEgress``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

from google.adk.agents import LlmAgent, RunConfig
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.run_config import StreamingMode  # type: ignore[attr-defined]
from google.adk.live import (
    AgentSpokenOutput,
    AudioChunk,
    CascadeLive,
    EgressEvent,
    IngressEvent,
    LiveEgress,
    LiveIngress,
    LiveRequestQueue,
    UserTurnFinished,
)
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from pydantic import ConfigDict, PrivateAttr


class _TwoTurnToolTextLlm(BaseLlm):
    """Offline fake text LLM: Turn 1 calls get_hours then answers; Turn 2 answers directly."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _log: list[str] = PrivateAttr(default_factory=list)

    def __init__(self, *, model: str, log: list[str]) -> None:
        super().__init__(model=model)
        self._log = log

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        del stream
        self._log.append("inner_llm_call")

        last_user_text = ""
        has_tool_resp = False
        for content in llm_request.contents:
            for part in content.parts or []:
                if part.function_response is not None:
                    has_tool_resp = True
                if content.role == "user" and part.text:
                    last_user_text = part.text

        if "park" in last_user_text.lower():
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="You can park free in Lot B.")],
                ),
                partial=False,
                turn_complete=True,
            )
            return

        if not has_tool_resp:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc-1",
                                name="get_hours",
                                args={},
                            )
                        )
                    ],
                ),
                partial=False,
            )
            return

        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text="Riverbend is open Mon-Fri 8 AM to 5 PM.")],
            ),
            partial=False,
            turn_complete=True,
        )


class _StubSTT(LiveIngress):
    """Offline fake STT that emits one UserTurnFinished per incoming audio segment."""

    def __init__(self, transcripts: list[str], log: list[str]) -> None:
        self._transcripts = list(transcripts)
        self._log = log

    async def __call__(self, audio: AsyncIterator[types.Blob]) -> AsyncGenerator[IngressEvent]:
        async for _chunk in audio:
            if self._transcripts:
                text = self._transcripts.pop(0)
                self._log.append(f"ingress:{text}")
                yield UserTurnFinished(text=text)


class _StubTTS(LiveEgress):
    """Offline fake TTS that synthesizes only non-empty text into minimal PCM audio."""

    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def __call__(
        self, text: AsyncIterator[str], *, cancel: asyncio.Event
    ) -> AsyncGenerator[EgressEvent]:
        chunks = [piece async for piece in text if not cancel.is_set()]
        full = "".join(chunks)
        if not full:
            return
        self._log.append(f"egress:{full}")
        yield AudioChunk(blob=types.Blob(data=b"\x00\x00" * 16, mime_type="audio/pcm;rate=24000"))
        yield AgentSpokenOutput(text=full)


async def run_mode(mode: str) -> list[str]:
    """Execute two turns (Turn 1 with get_hours tool, Turn 2 direct) and return callback order."""
    log: list[str] = []

    def get_hours() -> dict[str, str]:
        """Return clinic office hours."""
        log.append("tool_exec:get_hours")
        return {"status": "ok", "hours": "Mon-Fri 08:00-17:00"}

    async def before_agent(callback_context: CallbackContext) -> types.Content | None:
        del callback_context
        log.append("before_agent")
        return None

    async def after_agent(callback_context: CallbackContext) -> types.Content | None:
        del callback_context
        log.append("after_agent")
        return None

    async def before_model(
        callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        del callback_context, llm_request
        log.append("before_model")
        return None

    async def after_model(
        callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        del callback_context, llm_response
        log.append("after_model")
        return None

    async def before_tool(
        tool: BaseTool, args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        del args, tool_context
        log.append(f"before_tool:{tool.name}")
        return None

    async def after_tool(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
        tool_response: dict[str, Any],
    ) -> dict[str, Any] | None:
        del args, tool_context, tool_response
        log.append(f"after_tool:{tool.name}")
        return None

    prompts = ["What are your office hours?", "Where do I park?"]
    cascade = CascadeLive(
        model=_TwoTurnToolTextLlm(model="fake-text", log=log),
        stt=_StubSTT(prompts, log),
        tts=_StubTTS(log),
    )
    agent = LlmAgent(
        name="spike3_agent",
        model=cascade,
        instruction="Answer clinic questions using get_hours.",
        tools=[get_hours],
        before_agent_callback=before_agent,
        after_agent_callback=after_agent,
        before_model_callback=before_model,
        after_model_callback=after_model,
        before_tool_callback=before_tool,
        after_tool_callback=after_tool,
    )

    session_service = InMemorySessionService()
    runner = Runner(agent=agent, app_name="spike3", session_service=session_service)
    await session_service.create_session(app_name="spike3", user_id="u1", session_id=f"s-{mode}")

    if mode == "run_async":
        for prompt in prompts:
            async for _ev in runner.run_async(
                user_id="u1",
                session_id=f"s-{mode}",
                new_message=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=prompt)],
                ),
                run_config=RunConfig(streaming_mode=StreamingMode.SSE),
            ):
                pass
    else:
        queue = LiveRequestQueue()
        audio_blob = types.Blob(data=b"\x01\x02" * 16, mime_type="audio/pcm;rate=16000")
        queue.send_realtime(audio_blob)

        async def _collect() -> None:
            completed_turns = 0
            saw_spoken_output = False
            async for ev in runner.run_live(
                user_id="u1",
                session_id=f"s-{mode}",
                live_request_queue=queue,
                run_config=RunConfig(response_modalities=[types.Modality.AUDIO]),
            ):
                if (
                    ev.output_transcription
                    and ev.output_transcription.finished
                    and ev.output_transcription.text
                ):
                    saw_spoken_output = True
                if ev.turn_complete and saw_spoken_output:
                    completed_turns += 1
                    saw_spoken_output = False
                    if completed_turns == 1:
                        queue.send_realtime(audio_blob)
                    elif completed_turns >= 2:
                        queue.close()

        await asyncio.wait_for(_collect(), timeout=15.0)

    return log


async def main() -> None:
    """Print empirical callback ordering for run_async vs run_live."""
    for mode in ("run_async", "run_live"):
        print(f"{mode}: {await run_mode(mode)}")


if __name__ == "__main__":
    asyncio.run(main())
