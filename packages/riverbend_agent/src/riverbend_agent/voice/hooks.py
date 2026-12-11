"""Voice turn lifecycle hook protocol shared by VoiceTurnGate, VoiceTurnSource, and pipelines."""

from __future__ import annotations

from typing import Protocol


class VoiceTurnHooks(Protocol):
    """Per-call hooks implemented by the voice pipeline; default does nothing."""

    def current_reply_id(self) -> int:
        """Return the active agent reply number (never a cached phrase number)."""
        ...

    def caller_is_speaking(self) -> bool:
        """Return True if the caller has started speaking and not yet finished."""
        ...

    def on_tool_requested(self) -> None:
        """Called just before VoiceTurnGate releases a function call."""
        ...

    def on_tool_started(self, tool_name: str) -> None:
        """Called once every tool gate has allowed the call to execute."""
        ...

    def on_reply_deferred(self) -> None:
        """Called when the gate stays silent because the caller is currently speaking."""
        ...

    def on_slow_reply(self) -> None:
        """Called once per request when no releasable output arrived by the slow threshold."""
        ...

    def on_turn_limit(self) -> None:
        """Called when the caller exceeds voice_max_turns."""
        ...


class NoopVoiceTurnHooks:
    """Default no-op VoiceTurnHooks implementation."""

    def current_reply_id(self) -> int:
        """Return 0 when no reply numbering pipeline is attached."""
        return 0

    def caller_is_speaking(self) -> bool:
        """Return False by default."""
        return False

    def on_tool_requested(self) -> None:
        """No-op."""

    def on_tool_started(self, tool_name: str) -> None:
        """No-op."""
        _ = tool_name

    def on_reply_deferred(self) -> None:
        """No-op."""

    def on_slow_reply(self) -> None:
        """No-op."""

    def on_turn_limit(self) -> None:
        """No-op."""


NOOP_VOICE_TURN_HOOKS: VoiceTurnHooks = NoopVoiceTurnHooks()
