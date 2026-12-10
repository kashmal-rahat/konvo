"""TurnSource protocol and channel adapters supplying caller words and signals to tool gates."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from google.adk.tools.tool_context import ToolContext

from riverbend_agent.policy.guards import (
    ConfirmationSignal,
    GuardDecision,
    check_lookup_allowed,
)
from riverbend_agent.policy.spoken import identity_texts
from riverbend_agent.policy.voice_turns import ReadbackKind, VoiceTurnState
from riverbend_agent.state import (
    ReadableState,
    WritableState,
    get_channel,
    get_temp_user_message_text,
    set_turn_count,
)

if TYPE_CHECKING:
    from riverbend_agent.voice.hooks import VoiceTurnHooks


class TurnSource(Protocol):
    """Abstraction telling shared tool gates how to read the current turn's caller inputs."""

    def prepare(self, state: WritableState) -> None:
        """Synchronize turn metadata into ADK session state before gates or tools run."""
        ...

    def patient_texts(self, tool_context: ToolContext) -> list[str]:
        """Return patient utterances for booking identity provenance verification."""
        ...

    def confirmation(self, state: ReadableState, pending_action_id: str) -> ConfirmationSignal:
        """Build the channel-appropriate ConfirmationSignal for commit_pending_action."""
        ...

    def check_lookup(self, args: dict[str, Any]) -> GuardDecision:
        """Check whether verify_patient may run (web allows; voice requires readback)."""
        ...

    def check_still_speaking(self) -> GuardDecision:
        """Check whether the caller is currently speaking at commit time."""
        ...

    def on_commit_allowed(self) -> None:
        """Run channel-specific cleanup once the commit gate allows execution."""
        ...


class WebTurnSource:
    """Default TurnSource reading Part 1 web-chat session events and temp state unchanged."""

    def prepare(self, state: WritableState) -> None:
        """No-op: before_agent_callback already maintains turn_count for web chat."""
        _ = state

    def patient_texts(self, tool_context: ToolContext) -> list[str]:
        """Everything the patient typed in this conversation (user-authored session events)."""
        texts: list[str] = []
        for event in tool_context.session.events:
            if event.author != "user" or event.content is None:
                continue
            texts.extend(part.text for part in event.content.parts or [] if part.text)
        return texts

    def confirmation(self, state: ReadableState, pending_action_id: str) -> ConfirmationSignal:
        """Build typed-text ConfirmationSignal from temp:user_message_text."""
        _ = pending_action_id
        return ConfirmationSignal.from_text(
            get_temp_user_message_text(state),
            channel=get_channel(state),
        )

    def check_lookup(self, args: dict[str, Any]) -> GuardDecision:
        """Web chat does not require a pre-lookup spoken readback."""
        _ = args
        return GuardDecision(allowed=True)

    def check_still_speaking(self) -> GuardDecision:
        """Web chat has no live speech onset."""
        return GuardDecision(allowed=True)

    def on_commit_allowed(self) -> None:
        """No-op for web chat."""


class VoiceTurnSource:
    """Voice TurnSource reading per-call VoiceTurnState and VoiceTurnHooks."""

    def __init__(self, turn: VoiceTurnState, hooks: VoiceTurnHooks) -> None:
        self._turn = turn
        self._hooks = hooks

    def prepare(self, state: WritableState) -> None:
        """Sync the voice turn counter into session state so proposals record proposed_at_turn."""
        set_turn_count(state, self._turn.turn)

    def patient_texts(self, tool_context: ToolContext) -> list[str]:
        """Return spoken caller texts prepared for check_identity_from_patient."""
        _ = tool_context
        return identity_texts(self._turn.caller_texts)

    def confirmation(self, state: ReadableState, pending_action_id: str) -> ConfirmationSignal:
        """Build spoken ConfirmationSignal from the current action readback status."""
        _ = state
        status = self._turn.readback_status(ReadbackKind.ACTION, pending_action_id.strip())
        return ConfirmationSignal.from_spoken(status, self._turn.caller_text)

    def check_lookup(self, args: dict[str, Any]) -> GuardDecision:
        """Require a confirmed spoken readback before verify_patient runs (owner decision D4)."""
        raw_code = args.get("confirmation_code")
        raw_name = args.get("patient_name")
        raw_dob = args.get("patient_dob")
        return check_lookup_allowed(
            self._turn,
            code=raw_code if isinstance(raw_code, str) else None,
            name=raw_name if isinstance(raw_name, str) else None,
            dob=raw_dob if isinstance(raw_dob, str) else None,
        )

    def check_still_speaking(self) -> GuardDecision:
        """Block commit without clearing proposal/readback if the caller is still speaking."""
        if self._hooks.caller_is_speaking():
            return GuardDecision(
                allowed=False,
                code="caller_still_speaking",
                reason="caller_still_speaking",
                message=(
                    "The caller is still speaking, so the pending action was not committed yet. "
                    "Call commit_pending_action again only if the caller adds nothing new."
                ),
                clear_pending=False,
            )
        return GuardDecision(allowed=True)

    def on_commit_allowed(self) -> None:
        """Consume the confirmed action readback once the commit gate allows execution."""
        self._turn.consume_readback()


DEFAULT_WEB_TURN_SOURCE: TurnSource = WebTurnSource()
