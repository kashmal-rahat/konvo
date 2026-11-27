"""Server-Sent Events (SSE) formatting helpers."""

from __future__ import annotations

import json
from typing import Any

from riverbend_contracts import ChatSseEventType


def format_sse_event(event_type: ChatSseEventType, payload: dict[str, Any]) -> str:
    """Format a single SSE frame with event name and compact JSON data payload."""
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    return f"event: {event_type.value}\ndata: {encoded}\n\n"
