"""Pure request-history repair, marker normalization, and turn classification for VoiceTurnGate."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from google.genai import types

RESUME_PROMPT_TEXT = "[No words were heard. Finish or repeat your last reply.]"


class RequestKind(StrEnum):
    """Kind of cascade model request derived from the end of repaired history."""

    TOOL_RUNNING = "tool_running"
    CALLER_TURN = "caller_turn"
    TOOL_RESULT = "tool_result"
    RESUME = "resume"
    NOTHING = "nothing"


@dataclass(frozen=True, slots=True)
class ClassifiedRequest:
    """Result of classifying the end of repaired conversation contents."""

    kind: RequestKind
    caller_text: str = ""
    prior_caller_text_count: int = 0
    tool_response_index: int | None = None


@dataclass(frozen=True, slots=True)
class IndexedFunctionResponse:
    """A single function response in repaired history with a stable per-call key."""

    key: str
    content_index: int
    call_id: str | None
    name: str
    response: Mapping[str, Any]


def _call_keys(content: types.Content) -> list[tuple[str | None, str]]:
    keys: list[tuple[str | None, str]] = []
    for part in content.parts or []:
        if part.function_call is not None:
            keys.append((part.function_call.id or None, part.function_call.name or ""))
    return keys


def _response_keys(content: types.Content) -> list[tuple[str | None, str]]:
    keys: list[tuple[str | None, str]] = []
    for part in content.parts or []:
        if part.function_response is not None:
            keys.append((part.function_response.id or None, part.function_response.name or ""))
    return keys


def _key_matches(
    call_key: tuple[str | None, str],
    resp_key: tuple[str | None, str],
) -> bool:
    if call_key[0] is not None and resp_key[0] is not None:
        return call_key[0] == resp_key[0]
    return bool(call_key[1]) and call_key[1] == resp_key[1]


def _consume_matching_keys(
    remaining: list[tuple[str | None, str]],
    resp_keys: list[tuple[str | None, str]],
) -> bool:
    matched = False
    for rkey in resp_keys:
        for idx, ckey in enumerate(remaining):
            if _key_matches(ckey, rkey):
                remaining.pop(idx)
                matched = True
                break
    return matched


def repair_tool_order(contents: Sequence[types.Content]) -> list[types.Content]:
    """Move anything found between a function call and its response to after the response.

    If a function call has no matching response yet (tool still running), items after it
    stay in place. Never mutates the caller's list or Content objects.
    """
    items = list(contents)
    idx = 0
    while idx < len(items):
        remaining = _call_keys(items[idx])
        if not remaining:
            idx += 1
            continue
        matched_indices: list[int] = []
        for probe in range(idx + 1, len(items)):
            rkeys = _response_keys(items[probe])
            if rkeys and _consume_matching_keys(remaining, rkeys):
                matched_indices.append(probe)
                if not remaining:
                    break
        if not matched_indices:
            idx += 1
            continue
        last_resp = matched_indices[-1]
        matched_set = set(matched_indices)
        responses = [items[pos] for pos in matched_indices]
        intervening = [items[pos] for pos in range(idx + 1, last_resp) if pos not in matched_set]
        if intervening:
            items[idx + 1 : last_resp + 1] = responses + intervening
        idx += 1 + len(responses)
    return items


def _has_function_call(content: types.Content) -> bool:
    return any(part.function_call is not None for part in (content.parts or []))


def _has_function_response(content: types.Content) -> bool:
    return any(part.function_response is not None for part in (content.parts or []))


def _plain_text(content: types.Content) -> str:
    return "".join(part.text for part in (content.parts or []) if part.text and not part.thought)


def is_resume_marker(content: types.Content, resume_marker: str) -> bool:
    """Return True only for exact equality between a user text item and ``resume_marker``."""
    return (
        content.role == "user"
        and not _has_function_response(content)
        and not _has_function_call(content)
        and _plain_text(content) == resume_marker
    )


def is_caller_text(content: types.Content, resume_marker: str) -> bool:
    """Return True for a caller-spoken user text item (never a function response or marker)."""
    return (
        content.role == "user"
        and not _has_function_response(content)
        and not _has_function_call(content)
        and not is_resume_marker(content, resume_marker)
        and bool(_plain_text(content))
    )


def is_model_text(content: types.Content) -> bool:
    """Return True for agent spoken text (role='model', no function call)."""
    return (
        content.role == "model" and not _has_function_call(content) and bool(_plain_text(content))
    )


def _has_unmatched_function_call(repaired: Sequence[types.Content]) -> bool:
    open_calls: list[tuple[str | None, str]] = []
    for item in repaired:
        ckeys = _call_keys(item)
        if ckeys:
            open_calls.extend(ckeys)
            continue
        rkeys = _response_keys(item)
        if rkeys:
            _consume_matching_keys(open_calls, rkeys)
    return bool(open_calls)


def clean_markers_for_model(
    repaired: Sequence[types.Content],
    *,
    resume_marker: str,
) -> list[types.Content]:
    """Strip random resume markers for the model: replace after agent words, remove all others.

    Several consecutive markers count as one, so no request sent to the model ever contains
    the random suffix of ``resume_marker``.
    """
    cleaned: list[types.Content] = []
    for item in repaired:
        if is_resume_marker(item, resume_marker):
            if cleaned and is_model_text(cleaned[-1]):
                cleaned.append(
                    types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=RESUME_PROMPT_TEXT)],
                    )
                )
            continue
        cleaned.append(item)
    return cleaned


def classify_request(
    repaired: Sequence[types.Content],
    *,
    resume_marker: str,
) -> ClassifiedRequest:
    """Classify the repaired request contents according to V2.2 §4."""
    end = len(repaired)
    had_trailing_marker = False
    while end > 0 and is_resume_marker(repaired[end - 1], resume_marker):
        end -= 1
        had_trailing_marker = True

    if end == 0:
        return ClassifiedRequest(kind=RequestKind.NOTHING)

    last = repaired[end - 1]
    if is_model_text(last):
        return ClassifiedRequest(
            kind=RequestKind.RESUME if had_trailing_marker else RequestKind.NOTHING
        )
    if _has_function_response(last):
        return ClassifiedRequest(kind=RequestKind.TOOL_RESULT, tool_response_index=end - 1)
    if not is_caller_text(last, resume_marker):
        return ClassifiedRequest(kind=RequestKind.NOTHING)

    # Collect trailing caller texts, skipping any markers interleaved between them.
    group_start = end
    trailing_texts: list[str] = []
    while group_start > 0:
        item = repaired[group_start - 1]
        if is_resume_marker(item, resume_marker):
            group_start -= 1
            continue
        if is_caller_text(item, resume_marker):
            trailing_texts.append(_plain_text(item))
            group_start -= 1
            continue
        break
    trailing_texts.reverse()
    joined = " ".join(trailing_texts)

    if _has_unmatched_function_call(repaired[:end]):
        return ClassifiedRequest(kind=RequestKind.TOOL_RUNNING, caller_text=joined)

    prior_count = sum(1 for item in repaired[:group_start] if is_caller_text(item, resume_marker))
    return ClassifiedRequest(
        kind=RequestKind.CALLER_TURN,
        caller_text=joined,
        prior_caller_text_count=prior_count,
    )


def iter_function_responses(
    repaired: Sequence[types.Content],
) -> list[IndexedFunctionResponse]:
    """Return every function response in repaired history with a stable per-call key."""
    results: list[IndexedFunctionResponse] = []
    ordinal = 0
    for content_idx, item in enumerate(repaired):
        for part in item.parts or []:
            fr = part.function_response
            if fr is None or not isinstance(fr.response, Mapping):
                continue
            call_id = fr.id or None
            name = fr.name or ""
            key = f"id:{call_id}" if call_id is not None else f"ord:{ordinal}:{name}"
            results.append(
                IndexedFunctionResponse(
                    key=key,
                    content_index=content_idx,
                    call_id=call_id,
                    name=name,
                    response=fr.response,
                )
            )
            ordinal += 1
    return results


def find_matching_function_call_args(
    repaired: Sequence[types.Content],
    *,
    response_index: int,
    call_id: str | None,
    name: str,
) -> dict[str, Any]:
    """Return the args dict of the function call matching ``repaired[response_index]``."""
    for idx in range(response_index - 1, -1, -1):
        for part in repaired[idx].parts or []:
            fc = part.function_call
            if fc is None:
                continue
            if call_id is not None and fc.id:
                if fc.id == call_id:
                    return dict(fc.args or {})
            elif fc.name == name:
                return dict(fc.args or {})
    return {}
