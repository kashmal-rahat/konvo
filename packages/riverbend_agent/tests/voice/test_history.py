"""Unit tests for riverbend_agent.voice.history (tool order repair and request classification)."""

from __future__ import annotations

from google.genai import types

from riverbend_agent.voice.history import (
    RESUME_PROMPT_TEXT,
    RequestKind,
    classify_request,
    clean_markers_for_model,
    repair_tool_order,
)

MARKER = f"{RESUME_PROMPT_TEXT} deadbeef01234567"


def _user(text: str) -> types.Content:
    return types.Content(role="user", parts=[types.Part.from_text(text=text)])


def _model(text: str) -> types.Content:
    return types.Content(role="model", parts=[types.Part.from_text(text=text)])


def _fc(
    name: str, call_id: str | None = "c1", args: dict[str, object] | None = None
) -> types.Content:
    return types.Content(
        role="model",
        parts=[
            types.Part(function_call=types.FunctionCall(id=call_id, name=name, args=args or {}))
        ],
    )


def _fr(
    name: str,
    response: dict[str, object] | None = None,
    call_id: str | None = "c1",
) -> types.Content:
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=call_id,
                    name=name,
                    response=response or {"status": "ok"},
                )
            )
        ],
    )


def _shape(contents: list[types.Content]) -> list[str]:
    out: list[str] = []
    for content in contents:
        for part in content.parts or []:
            if part.function_call is not None:
                out.append(f"fc:{part.function_call.name}")
            elif part.function_response is not None:
                out.append(f"fr:{part.function_response.name}")
            elif part.text:
                out.append(f"{content.role}:{part.text}")
    return out


def test_repair_tool_order_moves_intervening_items_after_function_response() -> None:
    """Caller text and emergency replies between a call and its response move after the response."""
    raw = [
        _user("any slots next week"),
        _fc("find_available_slots", "c1"),
        _user("I have chest pain"),
        _model("If this is an emergency, call 911 now."),
        _fr("find_available_slots", {"status": "ok"}, "c1"),
    ]
    repaired = repair_tool_order(raw)
    assert _shape(repaired) == [
        "user:any slots next week",
        "fc:find_available_slots",
        "fr:find_available_slots",
        "user:I have chest pain",
        "model:If this is an emergency, call 911 now.",
    ]
    # Original sequence is not mutated.
    assert _shape(raw) == [
        "user:any slots next week",
        "fc:find_available_slots",
        "user:I have chest pain",
        "model:If this is an emergency, call 911 now.",
        "fr:find_available_slots",
    ]


def test_repair_tool_order_leaves_unmatched_function_call_items_in_place() -> None:
    """While a tool is still running, trailing caller text stays after the function call."""
    raw = [
        _user("any slots"),
        _fc("find_available_slots", "c1"),
        _user("mornings please"),
    ]
    repaired = repair_tool_order(raw)
    assert _shape(repaired) == [
        "user:any slots",
        "fc:find_available_slots",
        "user:mornings please",
    ]


def test_repair_tool_order_handles_tool_returning_while_emergency_still_playing() -> None:
    """When fr arrives before the emergency text is recorded, order still repairs cleanly."""
    raw = [
        _user("yes"),
        _fc("commit_pending_action", "c1"),
        _user("I can't breathe"),
        _fr("commit_pending_action", {"status": "ok"}, "c1"),
        _model("If this is an emergency, call 911 now."),
    ]
    repaired = repair_tool_order(raw)
    assert _shape(repaired) == [
        "user:yes",
        "fc:commit_pending_action",
        "fr:commit_pending_action",
        "user:I can't breathe",
        "model:If this is an emergency, call 911 now.",
    ]


def test_classify_request_all_seven_kinds_and_prior_counts() -> None:
    """Every row of the V2.2 §4 classification table produces the right RequestKind and payload."""
    # 1. Function call with no response yet, then caller text -> TOOL_RUNNING
    running = classify_request(
        [_user("slots"), _fc("find_available_slots", "c1"), _user("chest pain")],
        resume_marker=MARKER,
    )
    assert running.kind is RequestKind.TOOL_RUNNING
    assert running.caller_text == "chest pain"

    # 2. Trailing caller texts joined with a space -> CALLER_TURN with prior count
    split = classify_request(
        [_user("hi"), _model("Hello."), _user("Yes."), _user("but make it three")],
        resume_marker=MARKER,
    )
    assert split.kind is RequestKind.CALLER_TURN
    assert split.caller_text == "Yes. but make it three"
    assert split.prior_caller_text_count == 1

    # 3. Function response -> TOOL_RESULT
    tool_res = classify_request(
        [_user("slots"), _fc("find_available_slots", "c1"), _fr("find_available_slots", {}, "c1")],
        resume_marker=MARKER,
    )
    assert tool_res.kind is RequestKind.TOOL_RESULT
    assert tool_res.tool_response_index == 2

    # 4. Resume marker after caller text -> same CALLER_TURN
    marker_after_caller = classify_request(
        [_user("hi"), _model("Hello."), _user("book tuesday"), _user(MARKER)],
        resume_marker=MARKER,
    )
    assert marker_after_caller.kind is RequestKind.CALLER_TURN
    assert marker_after_caller.caller_text == "book tuesday"
    assert marker_after_caller.prior_caller_text_count == 1

    # 5. Agent's own words -> NOTHING
    model_end = classify_request([_user("hi"), _model("Hello.")], resume_marker=MARKER)
    assert model_end.kind is RequestKind.NOTHING

    # 6. Resume marker after function response -> same TOOL_RESULT
    marker_after_fr = classify_request(
        [
            _user("slots"),
            _fc("find_available_slots", "c1"),
            _fr("find_available_slots", {}, "c1"),
            _user(MARKER),
        ],
        resume_marker=MARKER,
    )
    assert marker_after_fr.kind is RequestKind.TOOL_RESULT
    assert marker_after_fr.tool_response_index == 2

    # 7. Resume marker after agent's words -> RESUME
    resume = classify_request([_user("hi"), _model("Hello."), _user(MARKER)], resume_marker=MARKER)
    assert resume.kind is RequestKind.RESUME


def test_marker_edge_cases_double_marker_interleaved_and_spoofed() -> None:
    """Consecutive markers collapse, interleaved markers skip, and spoofed text counts as caller."""
    # Two markers in a row after model text -> single RESUME and single clean prompt
    double_after_model = [_user("hi"), _model("Hello."), _user(MARKER), _user(MARKER)]
    assert classify_request(double_after_model, resume_marker=MARKER).kind is RequestKind.RESUME
    cleaned_model = clean_markers_for_model(double_after_model, resume_marker=MARKER)
    assert _shape(cleaned_model) == [
        "user:hi",
        "model:Hello.",
        f"user:{RESUME_PROMPT_TEXT}",
    ]
    assert all("deadbeef01234567" not in s for s in _shape(cleaned_model))

    # Marker between caller texts: skipped when grouping/counting/joining and stripped for model.
    between_caller = [
        _user("first"),
        _model("ok"),
        _user("April 12th"),
        _user(MARKER),
        _user("1988"),
    ]
    classified = classify_request(between_caller, resume_marker=MARKER)
    assert classified.kind is RequestKind.CALLER_TURN
    assert classified.caller_text == "April 12th 1988"
    assert classified.prior_caller_text_count == 1
    cleaned_between = clean_markers_for_model(between_caller, resume_marker=MARKER)
    assert _shape(cleaned_between) == [
        "user:first",
        "model:ok",
        "user:April 12th",
        "user:1988",
    ]

    # Caller saying the marker words WITHOUT the random part -> treated as ordinary caller text
    spoofed = [_user("hi"), _model("Hello."), _user(RESUME_PROMPT_TEXT)]
    spoof_cls = classify_request(spoofed, resume_marker=MARKER)
    assert spoof_cls.kind is RequestKind.CALLER_TURN
    assert spoof_cls.caller_text == RESUME_PROMPT_TEXT
    assert spoof_cls.prior_caller_text_count == 1

    # Marker after function response is removed completely in model copy
    after_fr = [
        _user("slots"),
        _fc("find_available_slots", "c1"),
        _fr("find_available_slots", {}, "c1"),
        _user(MARKER),
    ]
    cleaned_fr = clean_markers_for_model(after_fr, resume_marker=MARKER)
    assert _shape(cleaned_fr) == [
        "user:slots",
        "fc:find_available_slots",
        "fr:find_available_slots",
    ]
