"""Shared conversation-gateway web chat request and response DTOs."""

from __future__ import annotations

from typing import Annotated, Any, Literal, TypeAlias

from pydantic import AwareDatetime, BaseModel, ConfigDict, Discriminator, Field, Tag

from riverbend_contracts.enums import ChatActionEventType, PendingActionType


class ChatMessageTextInput(BaseModel):
    """Free-text patient message sent to conversation-gateway."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=2000)


class ChatActionEventInput(BaseModel):
    """Structured Confirm/Decline button event executed directly by the gateway."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event: ChatActionEventType
    pending_action_id: str = Field(min_length=1, max_length=128)


def _discriminate_chat_message(value: object) -> str | None:
    """Structurally discriminate {text} vs {event, pending_action_id} per PLAN §6."""
    if isinstance(value, ChatMessageTextInput):
        return "text"
    if isinstance(value, ChatActionEventInput):
        return "action"
    if isinstance(value, dict):
        has_text = "text" in value
        has_event = "event" in value
        if has_text and not has_event:
            return "text"
        if has_event and not has_text:
            return "action"
    return None


ChatMessageRequest: TypeAlias = Annotated[  # noqa: UP040 — TypeAdapter requires non-TypeAliasType
    Annotated[ChatMessageTextInput, Tag("text")] | Annotated[ChatActionEventInput, Tag("action")],
    Discriminator(_discriminate_chat_message),
]


class PendingActionSummary(BaseModel):
    """Readback card payload sent to the chat widget for explicit confirmation."""

    model_config = ConfigDict(extra="forbid")

    pending_action_id: str = Field(min_length=1)
    action_type: PendingActionType
    readback: str = Field(min_length=1)
    expires_at: AwareDatetime
    advisory_note: str | None = None


class ChatSessionCreateRequest(BaseModel):
    """Optional request payload for POST /v1/chat/sessions carrying the shared access code."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        hide_input_in_errors=True,
    )

    access_code: str = Field(min_length=1, max_length=64, repr=False)


class ChatSessionResponse(BaseModel):
    """Response payload for POST /v1/chat/sessions."""

    model_config = ConfigDict(extra="forbid")

    session_active: bool
    idle_timeout_seconds: int = Field(gt=0)


class ChatHistoryItem(BaseModel):
    """Single masked chat history item returned while a session is active."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    text: str
    timestamp: AwareDatetime


class ChatHistoryResponse(BaseModel):
    """Response payload for GET /v1/chat/sessions/current/history."""

    model_config = ConfigDict(extra="forbid")

    messages: list[ChatHistoryItem]
    pending_action: PendingActionSummary | None = None


class ChatDoneSsePayload(BaseModel):
    """Payload for the terminal `done` SSE event on POST /v1/chat/sessions/current/messages."""

    model_config = ConfigDict(extra="forbid")

    degraded: bool = False
    pending_active: bool = False
    banner: str | None = None
    outcome: dict[str, Any] | None = None
