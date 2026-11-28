"""Thin ADK after_tool_callback and after_agent_callback for metrics, audit, and time checks."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from google.adk.agents.base_agent import AfterAgentCallback
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.llm_agent import AfterToolCallback
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from opentelemetry import metrics

from riverbend_agent.clock import Clock
from riverbend_agent.policy.guards import should_clear_stale_pending_action
from riverbend_agent.policy.time_detector import detect_unoffered_times
from riverbend_agent.state import (
    get_offered_slots,
    get_pending_action,
    get_verified_appointment_times,
    set_pending_action,
)

logger = structlog.get_logger(__name__)
_meter = metrics.get_meter("riverbend_agent.callbacks")
_tool_calls_counter = _meter.create_counter(
    "riverbend.agent.tool_calls",
    description="Completed tool calls by tool_name and status.",
)
_unoffered_time_counter = _meter.create_counter(
    "riverbend.agent.unoffered_time_mentions",
    description="Non-blocking post-turn detections of unoffered clock times.",
)


def make_after_tool_callback() -> AfterToolCallback:
    """Create PII-free tool-audit callback recording tool name, status, and error code."""

    def after_tool_callback(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
        tool_response: dict[str, Any],
    ) -> dict[str, Any] | None:
        _ = args, tool_context
        status = str(tool_response.get("status", "unknown"))
        code = str(tool_response.get("code", ""))
        _tool_calls_counter.add(
            1,
            {
                "tool_name": tool.name,
                "status": status,
                "code": code or "none",
            },
        )
        logger.info(
            "agent_tool_completed",
            tool_name=tool.name,
            status=status,
            error_code=code or None,
        )
        return None

    return after_tool_callback


def _extract_final_agent_text(callback_context: CallbackContext) -> str:
    """Collect final (non-partial) text emitted by this agent during the current invocation."""
    invocation_id = callback_context.invocation_id
    agent_name = callback_context.agent_name
    parts: list[str] = []
    for event in callback_context.session.events:
        if event.invocation_id != invocation_id:
            continue
        if event.author != agent_name:
            continue
        if event.partial:
            continue
        if event.content is None or not event.content.parts:
            continue
        for part in event.content.parts:
            if part.text:
                parts.append(part.text)
    return "\n".join(parts).strip()


def make_after_agent_callback(
    *,
    clock: Clock,
    time_zone: str = "America/Denver",
) -> AfterAgentCallback:
    """Create non-blocking after_agent_callback running post_turn_time_detector for telemetry."""
    tz = ZoneInfo(time_zone)

    def _clear_if_stale(callback_context: CallbackContext, *, now: datetime) -> None:
        if should_clear_stale_pending_action(callback_context.state, now=now):
            set_pending_action(callback_context.state, None)

    def after_agent_callback(callback_context: CallbackContext) -> None:
        now = clock.now()
        final_text = _extract_final_agent_text(callback_context)
        if not final_text:
            _clear_if_stale(callback_context, now=now)
            return None

        offered = get_offered_slots(callback_context.state)
        verified_times = get_verified_appointment_times(callback_context.state, now=now)

        extra_allowed: list[datetime] = []
        pending = get_pending_action(callback_context.state)
        if pending is not None:
            if pending.args.starts_at is not None:
                extra_allowed.append(pending.args.starts_at)
            if pending.args.ends_at is not None:
                extra_allowed.append(pending.args.ends_at)
            if pending.args.original_starts_at is not None:
                extra_allowed.append(pending.args.original_starts_at)

        detection = detect_unoffered_times(
            final_text,
            offered_slot_starts=[slot.starts_at for slot in offered],
            offered_slot_ends=[slot.ends_at for slot in offered],
            verified_appointment_times=verified_times,
            extra_allowed_times=extra_allowed,
            time_zone=tz,
        )
        if detection.has_unoffered_times:
            _unoffered_time_counter.add(len(detection.unoffered_times))
            # Never log raw response text (may contain patient info); log counts only.
            logger.warning(
                "agent_unoffered_time_detected",
                unoffered_count=len(detection.unoffered_times),
                stated_count=len(detection.stated_times),
            )

        _clear_if_stale(callback_context, now=now)
        return None

    return after_agent_callback
