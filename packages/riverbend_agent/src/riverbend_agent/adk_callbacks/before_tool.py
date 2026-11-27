"""Thin ADK before_tool_callback enforcing verification, offered-slot, and commit gates."""

from __future__ import annotations

from typing import Any

import structlog
from google.adk.agents.llm_agent import BeforeToolCallback
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from opentelemetry import metrics

from riverbend_agent.clock import Clock
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.policy.guards import (
    ConfirmationSignal,
    check_commit_allowed,
    check_slot_offered,
    check_verified,
)
from riverbend_agent.state import (
    clear_verification_token,
    get_channel,
    get_temp_user_message_text,
    set_pending_action,
)
from riverbend_agent.tools._common import parse_uuid
from riverbend_contracts import ErrorCode

logger = structlog.get_logger(__name__)
_meter = metrics.get_meter("riverbend_agent.callbacks")
_verification_gate_counter = _meter.create_counter(
    "riverbend.agent.verification_gate_blocks",
    description="Tool calls blocked by the deterministic verification gate.",
)
_slot_gate_counter = _meter.create_counter(
    "riverbend.agent.slot_gate_blocks",
    description="Tool calls blocked by the deterministic offered/scoped slot gate.",
)
_commit_gate_counter = _meter.create_counter(
    "riverbend.agent.commit_gate_blocks",
    description="commit_pending_action calls blocked by the deterministic commit gate.",
)

_VERIFICATION_REQUIRED_TOOLS: frozenset[str] = frozenset(
    {
        "propose_reschedule",
        "propose_cancellation",
        "propose_confirmation",
        "propose_replacement",
    }
)
_SLOT_SCOPED_TOOLS: frozenset[str] = frozenset(
    {
        "propose_booking",
        "propose_reschedule",
        "propose_replacement",
    }
)


def make_before_tool_callback(
    *,
    clock: Clock,
    sealer: PendingActionSealer,
) -> BeforeToolCallback:
    """Create the deterministic ADK before_tool_callback delegating to riverbend_agent.policy."""

    def before_tool_callback(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        now = clock.now()
        tool_name = tool.name

        # 1. Verification gate (propose_reschedule/cancel/confirm/replace & scoped availability)
        requires_verification_check = tool_name in _VERIFICATION_REQUIRED_TOOLS or (
            tool_name == "find_available_slots"
            and "for_appointment_id" in args
            and args["for_appointment_id"] is not None
            and args["for_appointment_id"] != ""
        )
        if requires_verification_check:
            raw_appt_id = (
                args.get("for_appointment_id")
                if tool_name == "find_available_slots"
                else args.get("appointment_id")
            )
            appt_uuid = parse_uuid(raw_appt_id) if isinstance(raw_appt_id, str) else None
            if appt_uuid is None:
                _verification_gate_counter.add(
                    1,
                    {"tool_name": tool_name, "code": "invalid_argument"},
                )
                logger.info(
                    "agent_verification_gate_invalid_id",
                    tool_name=tool_name,
                    error_code="invalid_argument",
                )
                return {
                    "status": "error",
                    "code": "invalid_argument",
                    "retryable": False,
                    "message": "A valid appointment UUID is required before verification.",
                }
            decision = check_verified(tool_context.state, appt_uuid, now=now)
            if not decision.allowed:
                if decision.clear_expired_token:
                    clear_verification_token(tool_context.state, appt_uuid)
                _verification_gate_counter.add(
                    1,
                    {"tool_name": tool_name, "code": decision.code or "unknown"},
                )
                logger.info(
                    "agent_verification_gate_blocked",
                    tool_name=tool_name,
                    error_code=decision.code,
                )
                payload: dict[str, Any] = {
                    "status": "error",
                    "code": decision.code,
                    "retryable": False,
                    "message": decision.message,
                }
                if decision.code == ErrorCode.VERIFICATION_EXPIRED.value:
                    payload["requires_reverification"] = True
                else:
                    payload["requires_verification"] = True
                return payload

        # 2. Offered-slot & scope gate (defense in depth alongside tools + API)
        if tool_name in _SLOT_SCOPED_TOOLS:
            raw_slot_id = args.get("slot_id")
            if isinstance(raw_slot_id, str):
                for_appt = None
                if tool_name in {"propose_reschedule", "propose_replacement"}:
                    raw_id = args.get("appointment_id")
                    if isinstance(raw_id, str):
                        for_appt = parse_uuid(raw_id)
                slot_decision = check_slot_offered(
                    tool_context.state,
                    slot_id=raw_slot_id,
                    for_appointment_id=for_appt,
                )
                if not slot_decision.allowed:
                    _slot_gate_counter.add(
                        1,
                        {"tool_name": tool_name, "code": slot_decision.code or "unknown"},
                    )
                    logger.info(
                        "agent_slot_gate_blocked",
                        tool_name=tool_name,
                        error_code=slot_decision.code,
                    )
                    return {
                        "status": "error",
                        "code": slot_decision.code,
                        "retryable": False,
                        "message": slot_decision.message,
                    }

        # 3. Two-phase commit gate (pending presence, TTL, hash, next-turn, strict affirmation)
        if tool_name == "commit_pending_action":
            raw_pending_id = args.get("pending_action_id")
            pending_action_id = raw_pending_id if isinstance(raw_pending_id, str) else ""
            signal = ConfirmationSignal.from_text(
                get_temp_user_message_text(tool_context.state),
                channel=get_channel(tool_context.state),
            )
            commit_decision = check_commit_allowed(
                tool_context.state,
                pending_action_id=pending_action_id,
                confirmation=signal,
                now=now,
                sealer=sealer,
            )
            if not commit_decision.allowed:
                if commit_decision.clear_pending:
                    set_pending_action(tool_context.state, None)
                _commit_gate_counter.add(1, {"reason": commit_decision.reason or "unknown"})
                logger.info(
                    "agent_commit_gate_blocked",
                    reason=commit_decision.reason,
                    error_code=commit_decision.code,
                )
                if commit_decision.reason == "awaiting_explicit_confirmation":
                    return {
                        "status": "blocked",
                        "reason": "awaiting_explicit_confirmation",
                        "message": commit_decision.message,
                    }
                return {
                    "status": "error",
                    "code": commit_decision.code,
                    "retryable": False,
                    "message": commit_decision.message,
                }

        return None

    return before_tool_callback
