"""A deterministic scripted model for offline eval harness tests (no network)."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import ConfigDict, PrivateAttr

Step = Callable[[LlmRequest, list[dict[str, Any]]], LlmResponse]


def last_tool_results(request: LlmRequest) -> list[dict[str, Any]]:
    """Function responses from the most recent content, as dicts."""
    for content in reversed(request.contents):
        results = [
            part.function_response.response
            for part in content.parts or []
            if part.function_response is not None
            and isinstance(part.function_response.response, dict)
        ]
        if results:
            return results
    return []


def call(name: str, args: dict[str, Any], call_id: str) -> LlmResponse:
    """A model response that calls one tool."""
    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(id=call_id, name=name, args=args))],
        )
    )


def say(text: str) -> LlmResponse:
    """A model response with final text."""
    return LlmResponse(content=types.Content(role="model", parts=[types.Part.from_text(text=text)]))


class ScriptedModel(BaseLlm):
    """Replays a fixed list of steps, one per model call."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    steps: list[Step]
    _index: int = PrivateAttr(default=0)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        _ = stream
        if self._index >= len(self.steps):
            msg = "ScriptedModel ran out of steps"
            raise AssertionError(msg)
        step = self.steps[self._index]
        self._index += 1
        yield step(llm_request, last_tool_results(llm_request))
