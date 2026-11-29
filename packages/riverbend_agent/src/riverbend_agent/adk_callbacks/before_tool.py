"""Thin ADK before_tool_callback enforcing verification, offered-slot, and commit gates."""

from __future__ import annotations

from datetime import datetime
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
    check_identity_from_patient,
    check_slot_offered,
    check_verified,
)
from riverbend_agent.state import (
    clear_verification_token,
    get_channel,
    get_temp_user_message_text,
    resolve_slot_ref,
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
_identity_gate_counter = _meter.create_counter(
    "riverbend.agent.identity_gate_blocks",
    description="propose_booking calls blocked because the identity was not typed by the patient.",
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
        # Gates run in order; the first one that blocks returns its payload to the model.
        blocked = _verification_gate(tool_name, args, tool_context, now=now)
        if blocked is not None:
            return blocked
        blocked = _slot_gate(tool_name, args, tool_context)
        if blocked is not None:
            return blocked
        blocked = _identity_gate(tool_name, args, tool_context)
        if blocked is not None:
            return blocked
        return _commit_gate(tool_name, args, tool_context, now=now, sealer=sealer)

    return before_tool_callback


def _requires_verification(tool_name: str, args: dict[str, Any]) -> bool:
    """propose_reschedule/cancel/confirm/replace, and availability scoped to an appointment."""
    return tool_name in _VERIFICATION_REQUIRED_TOOLS or (
        tool_name == "find_available_slots"
        and "for_appointment_id" in args
        and args["for_appointment_id"] is not None
        and args["for_appointment_id"] != ""
    )


def _verification_gate(
    tool_name: str, args: dict[str, Any], tool_context: ToolContext, *, now: datetime
) -> dict[str, Any] | None:
    """1. Verification gate: the target appointment needs a valid verification token."""
    if not _requires_verification(tool_name, args):
        return None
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
    if decision.allowed:
        return None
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


def _slot_gate(
    tool_name: str, args: dict[str, Any], tool_context: ToolContext
) -> dict[str, Any] | None:
    """2. Offered-slot & scope gate (resolves short slot_ref -> signed slot_id server-side)."""
    if tool_name not in _SLOT_SCOPED_TOOLS:
        return None
    raw_slot_ref = args.get("slot_ref")
    if not isinstance(raw_slot_ref, str):
        return None
    for_appt = None
    if tool_name in {"propose_reschedule", "propose_replacement"}:
        raw_id = args.get("appointment_id")
        if isinstance(raw_id, str):
            for_appt = parse_uuid(raw_id)
    resolved = resolve_slot_ref(tool_context.state, raw_slot_ref)
    resolved_slot_id = resolved.slot_id if resolved is not None else raw_slot_ref
    slot_decision = check_slot_offered(
        tool_context.state,
        slot_id=resolved_slot_id,
        for_appointment_id=for_appt,
    )
    if slot_decision.allowed:
        return None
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


def _patient_texts(tool_context: ToolContext) -> list[str]:
    """Everything the patient typed in this conversation (user-authored session events)."""
    texts: list[str] = []
    for event in tool_context.session.events:
        if event.author != "user" or event.content is None:
            continue
        texts.extend(part.text for part in event.content.parts or [] if part.text)
    return texts


def _identity_gate(
    tool_name: str, args: dict[str, Any], tool_context: ToolContext
) -> dict[str, Any] | None:
    """3. Booking identity gate: name and date of birth must be what the patient typed."""
    if tool_name != "propose_booking":
        return None
    name = args.get("patient_name")
    dob = args.get("patient_dob")
    decision = check_identity_from_patient(
        patient_name=name if isinstance(name, str) else "",
        patient_dob=dob if isinstance(dob, str) else "",
        patient_texts=_patient_texts(tool_context),
    )
    if decision.allowed:
        return None
    _identity_gate_counter.add(1, {"tool_name": tool_name})
    logger.info("agent_identity_gate_blocked", tool_name=tool_name, error_code=decision.code)
    return {
        "status": "error",
        "code": decision.code,
        "retryable": False,
        "message": decision.message,
    }


def _commit_gate(
    tool_name: str,
    args: dict[str, Any],
    tool_context: ToolContext,
    *,
    now: datetime,
    sealer: PendingActionSealer,
) -> dict[str, Any] | None:
    """4. Two-phase commit gate (pending presence, TTL, hash, next-turn, strict affirmation)."""
    if tool_name != "commit_pending_action":
        return None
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
    if commit_decision.allowed:
        return None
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
