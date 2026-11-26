"""Layer 4 contract tests: OpenAPI 3.1 drift check, zero-PII URL audit, and Schemathesis fuzzing."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import schemathesis
import yaml
from fastapi import FastAPI
from hypothesis import HealthCheck
from hypothesis import settings as hypothesis_settings
from pydantic import SecretStr
from schemathesis.checks import (
    CheckFunction,
    allow_header_conformance,
    content_type_conformance,
    not_a_server_error,
    response_headers_conformance,
    response_schema_conformance,
    status_code_conformance,
    unsupported_method,
)

from scheduling_api.adapters.clock import FixedClock
from scheduling_api.adapters.http.app import create_app
from scheduling_api.adapters.http.dependencies import build_in_memory_container
from scheduling_api.adapters.http.openapi_export import export_openapi_dict
from scheduling_api.config import SchedulingApiSettings

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_PATH = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
OPENAPI_YAML_PATH = REPO_ROOT / "docs" / "openapi.yaml"
DENVER = ZoneInfo("America/Denver")

_FORBIDDEN_URL_PII_PARAMS = frozenset(
    {"name", "patient_name", "dob", "date_of_birth", "patient_dob", "code", "confirmation_code"}
)


def _build_contract_app() -> FastAPI:
    settings = SchedulingApiSettings(
        app_env="local",
        seed_data_path=SEED_PATH,
        slot_token_hmac_key=SecretStr("contract-test-slot-hmac-key-32bytes!"),
        appointment_token_hmac_key=SecretStr("contract-test-appt-hmac-key-32bytes!"),
        hash_hmac_key=SecretStr("contract-test-hash-hmac-key-32bytes!"),
        trust_local_gateway_headers=False,
        otel_exporter="none",
    )
    clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=DENVER))
    container = build_in_memory_container(settings=settings, clock=clock)
    return create_app(settings=settings, container=container)


_CONTRACT_APP = _build_contract_app()
_SCHEMA = schemathesis.openapi.from_asgi("/openapi.json", _CONTRACT_APP)


@pytest.mark.contract
def test_openapi_spec_is_3_1_zero_pii_urls_and_matches_committed_yaml() -> None:
    """Generated FastAPI OpenAPI 3.1 spec has zero PII in URLs/queries and zero drift vs YAML."""
    generated = export_openapi_dict(_CONTRACT_APP)
    assert generated["openapi"].startswith("3.1.")

    # Verify zero PII parameter names in any path or query parameter
    for path_key, path_item in generated["paths"].items():
        for method_data in path_item.values():
            if not isinstance(method_data, dict):
                continue
            for param in method_data.get("parameters", []):
                if param.get("in") in ("path", "query"):
                    param_name = str(param.get("name", "")).lower()
                    assert param_name not in _FORBIDDEN_URL_PII_PARAMS, (
                        f"PII parameter {param_name!r} found in {param.get('in')} of {path_key}"
                    )

    assert OPENAPI_YAML_PATH.exists(), f"Missing committed OpenAPI spec at {OPENAPI_YAML_PATH}"
    committed = yaml.safe_load(OPENAPI_YAML_PATH.read_text(encoding="utf-8"))
    assert generated == committed, (
        "OpenAPI spec drift detected! Run "
        "`uv run python -m scheduling_api.adapters.http.openapi_export` "
        "to regenerate docs/openapi.yaml."
    )


# Enforce all structural OpenAPI 3.1 contract checks; omit positive_data_acceptance
# because random fuzzed strings cannot forge HMAC-signed slot_id/cursor/token values
# or cross-field invariants (code XOR name+dob), and omit default negative_data_rejection
# because RFC 9110 If-Match preconditions intentionally return 412 precondition_failed.
_CONTRACT_CHECKS: list[CheckFunction] = [
    not_a_server_error,
    status_code_conformance,
    content_type_conformance,
    response_headers_conformance,
    response_schema_conformance,
    unsupported_method,
    allow_header_conformance,
]


@pytest.mark.contract
@_SCHEMA.parametrize()
@hypothesis_settings(
    max_examples=20,
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)
def test_schemathesis_contract_conformance(case: schemathesis.Case[Any]) -> None:
    """Every operation conforms to docs/openapi.yaml under property-based fuzzing (zero 5xx)."""
    response = case.call()
    case.validate_response(response, checks=_CONTRACT_CHECKS)
