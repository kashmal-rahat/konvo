"""Tests for shared lookup-argument cleaning across guards, voice gate, and verify_patient."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from riverbend_agent.adk_callbacks.turn_source import VoiceTurnSource
from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
from riverbend_agent.clock import FixedClock
from riverbend_agent.config import AgentSettings
from riverbend_agent.pending import PendingActionSealer
from riverbend_agent.policy.guards import (
    CleanedLookupArgs,
    check_lookup_allowed,
    clean_lookup_args,
)
from riverbend_agent.policy.voice_turns import ReadbackKind, VoiceTurnState, lookup_key
from riverbend_agent.tools._common import ToolDependencies
from riverbend_agent.tools.verification import build_verification_tools
from riverbend_agent.voice.hooks import NoopVoiceTurnHooks
from riverbend_agent.voice.turn_gate import _clean_lookup_args


def test_clean_lookup_args_strips_parses_and_hides_pii_in_repr() -> None:
    cleaned = clean_lookup_args(
        code="  7kq4-m2xd  ",
        name="  Jordan   Ellis  ",
        dob="  1987-03-04  ",
    )
    assert cleaned == CleanedLookupArgs(
        code="7kq4-m2xd",
        name="Jordan   Ellis",
        dob_str="1987-03-04",
        dob=date(1987, 3, 4),
    )
    rep = repr(cleaned)
    for secret in ("7kq4", "Jordan", "Ellis", "1987-03-04"):
        assert secret not in rep

    # Empty strings and non-strings map to None; whitespace-only strips to "".
    assert clean_lookup_args(code="", name="", dob="") == CleanedLookupArgs(
        code=None, name=None, dob_str=None, dob=None
    )
    assert clean_lookup_args(code="   ", name="\t ", dob="   ") == CleanedLookupArgs(
        code="", name="", dob_str="", dob=None
    )
    assert clean_lookup_args(code=12345, name=["Alex"], dob=19880412) == CleanedLookupArgs(
        code=None, name=None, dob_str=None, dob=None
    )
    assert clean_lookup_args(dob="April 12, 1988") == CleanedLookupArgs(
        code=None, name=None, dob_str="April 12, 1988", dob=None
    )


@pytest.mark.parametrize(
    "raw_args",
    [
        {"confirmation_code": "7KQ4M2XD"},
        {"confirmation_code": "  7kq4-m2xd  "},
        {"confirmation_code": "\t 7k q4 - m2 xd \n"},
        {"patient_name": "Alex Chen", "patient_dob": "1988-04-12"},
        {"patient_name": "  Jordan   Ellis  ", "patient_dob": "  1987-03-04  "},
        {"patient_name": "  Mary   Ann  O'Connor ", "patient_dob": "\t1990-11-05\n"},
    ],
)
def test_gate_and_guard_keys_match_for_valid_inputs(raw_args: dict[str, Any]) -> None:
    """The lookup key offered by VoiceTurnGate matches the key checked by check_lookup_allowed."""
    gate_code, gate_name, gate_dob = _clean_lookup_args(raw_args)
    offered_key = lookup_key(code=gate_code, name=gate_name, dob=gate_dob)

    turn = VoiceTurnState()
    source = VoiceTurnSource(turn, NoopVoiceTurnHooks())

    # Before readback confirmation, both direct guard and VoiceTurnSource block for readback.
    before = source.check_lookup(raw_args)
    assert before.allowed is False
    assert before.reason == "lookup_readback_required"

    # Offer using the gate's key, mark played, confirm with "yes".
    turn.offer_readback(ReadbackKind.LOOKUP, offered_key, "I have ...", reply_id=1)
    turn.mark_played(1)
    turn.begin_turn("yes", is_new=True)

    # Both direct check_lookup_allowed and VoiceTurnSource.check_lookup now allow.
    assert (
        check_lookup_allowed(
            turn,
            code=raw_args.get("confirmation_code"),
            name=raw_args.get("patient_name"),
            dob=raw_args.get("patient_dob"),
        ).allowed
        is True
    )
    assert source.check_lookup(raw_args).allowed is True


async def test_edge_inputs_preserve_each_callers_existing_behaviour() -> None:
    """Whitespace-only values, unparseable dates, and non-strings behave as before everywhere."""
    # 1. VoiceTurnGate._clean_lookup_args turns whitespace-only, bad dates, and non-strings to None.
    assert _clean_lookup_args(
        {"confirmation_code": "   ", "patient_name": " \t ", "patient_dob": "   "}
    ) == (None, None, None)
    assert _clean_lookup_args({"patient_name": "Alex Chen", "patient_dob": "April 12, 1988"}) == (
        None,
        "Alex Chen",
        None,
    )
    assert _clean_lookup_args(
        {"confirmation_code": 99999999, "patient_name": ["Alex"], "patient_dob": 19880412}
    ) == (None, None, None)

    # 2. check_lookup_allowed & VoiceTurnSource.check_lookup keep exact guard decisions.
    turn = VoiceTurnState()
    source = VoiceTurnSource(turn, NoopVoiceTurnHooks())

    ws_code = check_lookup_allowed(turn, code="   ", name=None, dob=None)
    assert ws_code.allowed is False
    assert ws_code.reason == "code_not_understood"

    assert check_lookup_allowed(turn, code=None, name="   ", dob="1988-04-12").allowed is True
    assert check_lookup_allowed(turn, code=None, name="Alex Chen", dob="   ").allowed is True
    assert (
        check_lookup_allowed(turn, code=None, name="Alex Chen", dob="April 12, 1988").allowed
        is True
    )
    assert (
        source.check_lookup(
            {"confirmation_code": 99999999, "patient_name": ["Alex"], "patient_dob": 19880412}
        ).allowed
        is True
    )

    # 3. verify_patient (text-chat tool) keeps exact validation and malformed-code handling.
    settings = AgentSettings(
        app_env="local",
        scheduling_api_url="http://scheduling-api.local",
        hash_hmac_key=SecretStr("test-hash-hmac-key-32-bytes-minimum!!"),
    )

    def _fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected HTTP call: {request.method} {request.url}")

    raw_http = httpx.AsyncClient(
        transport=httpx.MockTransport(_fail_if_called),
        base_url="http://scheduling-api.local",
    )
    api_client = SchedulingApiClient(
        base_url="http://scheduling-api.local",
        id_token_provider=NoopIdTokenProvider(),
        http_client=raw_http,
    )
    try:
        deps = ToolDependencies(
            client=api_client,
            clock=FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=UTC)),
            sealer=PendingActionSealer("test-hash-hmac-key-32-bytes-minimum!!"),
            settings=settings,
        )
        verify_patient = build_verification_tools(deps)[0]
        tool_ctx: Any = SimpleNamespace(state={})

        # Whitespace-only code -> treated as malformed code-only attempt (no API call).
        ws_code_res = await verify_patient(tool_context=tool_ctx, confirmation_code="   ")
        assert ws_code_res["status"] == "not_found"
        assert ws_code_res["failed_attempts"] == 1

        # Whitespace-only or unparseable DOB -> validation_error on YYYY-MM-DD.
        for bad_dob in ("   ", "April 12, 1988"):
            bad_dob_res = await verify_patient(
                tool_context=tool_ctx,
                patient_name="Alex Chen",
                patient_dob=bad_dob,
            )
            assert bad_dob_res["status"] == "error"
            assert bad_dob_res["code"] == "validation_error"
            assert "YYYY-MM-DD" in bad_dob_res["message"]

        # Whitespace-only name with valid DOB -> SearchAppointmentsRequest ValidationError.
        ws_name_res = await verify_patient(
            tool_context=tool_ctx,
            patient_name="   ",
            patient_dob="1988-04-12",
        )
        assert ws_name_res["status"] == "error"
        assert ws_name_res["code"] == "validation_error"
    finally:
        await api_client.aclose()
        await raw_http.aclose()
