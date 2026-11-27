"""Thin ADK on_tool_error_callback ensuring structured PII-free error responses."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from opentelemetry import metrics

from riverbend_agent.tools._common import AgentToolCode, map_api_error

logger = structlog.get_logger(__name__)
_meter = metrics.get_meter("riverbend_agent.callbacks")
_tool_error_counter = _meter.create_counter(
    "riverbend.agent.tool_uncaught_errors",
    description="Uncaught exceptions intercepted by on_tool_error_callback.",
)


def make_on_tool_error_callback() -> Callable[
    [BaseTool, dict[str, Any], ToolContext, Exception], dict[str, Any]
]:
    """Create an on_tool_error_callback that never leaks stack traces or raw PII."""

    def on_tool_error_callback(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any]:
        _ = args, tool_context
        error_type = type(error).__name__
        _tool_error_counter.add(1, {"tool_name": tool.name, "error_type": error_type})
        # Log ONLY tool_name and error_type (never raw args, exception text, or traceback).
        logger.error(
            "agent_tool_uncaught_exception",
            tool_name=tool.name,
            error_type=error_type,
        )
        # Never claim a commit write failed after an unexpected exception.
        if tool.name == "commit_pending_action":
            return {
                "status": "unknown",
                "code": AgentToolCode.OUTCOME_UNKNOWN.value,
                "retryable": True,
                "message": (
                    "The scheduling request may have been sent, and its outcome could not be "
                    "confirmed yet. Do not tell the patient it failed; retry or re-check."
                ),
            }
        return map_api_error(error)

    return on_tool_error_callback
