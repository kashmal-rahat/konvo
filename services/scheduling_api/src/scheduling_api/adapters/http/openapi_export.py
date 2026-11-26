"""Deterministic OpenAPI 3.1 normalization and YAML export CLI for scheduling-api."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from riverbend_contracts import PROBLEM_JSON_MEDIA_TYPE, FieldError, ProblemDetail


def build_normalized_openapi(app: FastAPI) -> dict[str, Any]:
    """Build OpenAPI 3.1 schema with RFC 9457 ProblemDetail replacing default 422 errors."""
    schema = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version="3.1.0",
        description=app.description,
        routes=app.routes,
    )
    schema = copy.deepcopy(schema)

    components = schema.setdefault("components", {})
    schemas = components.setdefault("schemas", {})

    # Ensure ProblemDetail and FieldError schemas exist in components.schemas
    problem_json = ProblemDetail.model_json_schema(ref_template="#/components/schemas/{model}")
    defs = problem_json.pop("$defs", {})
    for def_name, def_schema in defs.items():
        schemas.setdefault(def_name, def_schema)
    schemas["ProblemDetail"] = problem_json
    schemas.setdefault(
        "FieldError",
        FieldError.model_json_schema(ref_template="#/components/schemas/{model}"),
    )

    # Replace FastAPI's auto-injected application/json HTTPValidationError on 422
    # with RFC 9457 application/problem+json ProblemDetail across all operations.
    problem_ref_content = {
        PROBLEM_JSON_MEDIA_TYPE: {
            "schema": {"$ref": "#/components/schemas/ProblemDetail"},
        }
    }
    for path_item in schema.get("paths", {}).values():
        if not isinstance(path_item, dict):
            continue
        for operation in path_item.values():
            if not isinstance(operation, dict):
                continue
            responses = operation.get("responses", {})
            for status_key, resp_obj in list(responses.items()):
                if not isinstance(resp_obj, dict):
                    continue
                if str(status_key) == "422":
                    responses[status_key] = {
                        "description": resp_obj.get(
                            "description", "Validation or scheduling rule error"
                        ),
                        "content": copy.deepcopy(problem_ref_content),
                    }
                elif str(status_key).isdigit() and int(status_key) >= 400:
                    content = resp_obj.get("content", {})
                    if PROBLEM_JSON_MEDIA_TYPE in content:
                        resp_obj["content"] = copy.deepcopy(problem_ref_content)

    # Remove unused FastAPI validation error schemas
    schemas.pop("HTTPValidationError", None)
    schemas.pop("ValidationError", None)
    return schema


def export_openapi_dict(app: FastAPI) -> dict[str, Any]:
    """Return the normalized OpenAPI 3.1 dict for an app instance."""
    return build_normalized_openapi(app)


def export_openapi_yaml(app: FastAPI, output_path: Path) -> None:
    """Write the normalized OpenAPI 3.1 spec to a deterministic YAML file."""
    spec = export_openapi_dict(app)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(spec, sort_keys=False, allow_unicode=False, width=100)
    output_path.write_text(rendered, encoding="utf-8")


def _cli() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from pydantic import SecretStr

    from scheduling_api.adapters.clock import FixedClock
    from scheduling_api.adapters.http.app import create_app
    from scheduling_api.adapters.http.dependencies import build_in_memory_container
    from scheduling_api.config import SchedulingApiSettings

    repo_root = Path(__file__).resolve().parents[6]
    seed_path = repo_root / "config" / "seed" / "riverbend-seed-data.json"
    output_path = repo_root / "docs" / "openapi.yaml"

    placeholder = SecretStr("0" * 32)
    settings = SchedulingApiSettings(
        app_env="local",
        seed_data_path=seed_path,
        slot_token_hmac_key=placeholder,
        appointment_token_hmac_key=placeholder,
        hash_hmac_key=placeholder,
        otel_exporter="none",
    )
    container = build_in_memory_container(
        settings=settings,
        clock=FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=ZoneInfo("America/Denver"))),
    )
    app = create_app(settings=settings, container=container)
    export_openapi_yaml(app, output_path)


if __name__ == "__main__":
    _cli()
