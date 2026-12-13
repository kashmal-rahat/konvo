"""V6 §0.1: Read-only query of Vertex AI voice-model quotas via Cloud Quotas and Service Usage.

Requires Application Default Credentials (`gcloud auth application-default login`) and
`GOOGLE_CLOUD_PROJECT` in the environment (or `--project`). Never hard-codes a project ID
or prints it in output.

Can also format previously captured JSON snapshots offline via `--cloud-quotas-json` and
`--service-usage-json` without making any network calls.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

TARGET_MODELS = (
    "gemini-3.8-flash-lite-tts",
    "gemini-3.5-transcribe-live",
    "gemini-3.5-flash-lite",
)

FALLBACK_INSPECT_METRICS = (
    "aiplatform.googleapis.com/global_generate_content_requests_per_minute_per_project_per_base_model",
    "aiplatform.googleapis.com/generate_content_audio_gen_per_project_per_base_model_global",
    "aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model_global",
    "aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model",
)


def _get_json(url: str, token: str, project: str) -> dict[str, Any]:
    resp = httpx.get(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "X-Goog-User-Project": project,
        },
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()  # type: ignore[no-any-return]


def _fetch_cloud_quotas(project: str, token: str) -> list[dict[str, Any]]:
    base = (
        f"https://cloudquotas.googleapis.com/v1/projects/{project}/locations/global"
        "/services/aiplatform.googleapis.com/quotaInfos?pageSize=1000"
    )
    infos: list[dict[str, Any]] = []
    page_token: str | None = None
    while True:
        url = base + (f"&pageToken={page_token}" if page_token else "")
        data = _get_json(url, token, project)
        infos.extend(data.get("quotaInfos", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return infos


def _fetch_service_usage(project: str, token: str) -> list[dict[str, Any]]:
    base = (
        f"https://serviceusage.googleapis.com/v1beta1/projects/{project}"
        "/services/aiplatform.googleapis.com/consumerQuotaMetrics?pageSize=200"
    )
    metrics: list[dict[str, Any]] = []
    page_token: str | None = None
    while True:
        url = base + (f"&pageToken={page_token}" if page_token else "")
        data = _get_json(url, token, project)
        metrics.extend(data.get("metrics", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return metrics


def _matches_voice_model(base_model: str) -> bool:
    lower = base_model.lower()
    if "2.5" in lower:
        return False
    return (
        any(target in base_model for target in TARGET_MODELS)
        or "tts" in lower
        or "transcribe" in lower
    )


def _render_report(
    cloud_quotas: list[dict[str, Any]],
    service_usage: list[dict[str, Any]],
) -> None:
    print("=== Cloud Quotas v1 (aiplatform.googleapis.com, non-2.5 voice/TTS/STT matches) ===")
    print(f"Total quotaInfos: {len(cloud_quotas)}")
    for qi in cloud_quotas:
        qid = qi.get("quotaId", "")
        interval = qi.get("refreshInterval", "")
        matched = [
            d
            for d in qi.get("dimensionsInfos", [])
            if _matches_voice_model(str(d.get("dimensions", {}).get("base_model", "")))
        ]
        if matched:
            print(f"- {qid} ({interval}, matched={len(matched)})")
            for d in matched:
                print(
                    f"    dims={d.get('dimensions')} details={d.get('details')} "
                    f"locations={d.get('applicableLocations')}"
                )

    print(
        "\n=== Service Usage v1beta1 (aiplatform.googleapis.com, "
        "voice models & fallback buckets) ==="
    )
    print(f"Total consumerQuotaMetrics: {len(service_usage)}")
    for m in service_usage:
        mname = str(m.get("metric", ""))
        if mname not in FALLBACK_INSPECT_METRICS:
            continue
        for lim in m.get("consumerQuotaLimits", []):
            unit = lim.get("unit")
            for bucket in lim.get("quotaBuckets", []):
                dims = bucket.get("dimensions", {})
                bm = str(dims.get("base_model", ""))
                if not dims or _matches_voice_model(bm):
                    default_lim = bucket.get("defaultLimit")
                    eff_lim = bucket.get("effectiveLimit")
                    print(
                        f"- metric={mname} unit={unit} dims={dims} "
                        f"default={default_lim} effective={eff_lim}"
                    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=os.environ.get("GOOGLE_CLOUD_PROJECT", ""))
    parser.add_argument("--cloud-quotas-json", type=Path, default=None)
    parser.add_argument("--service-usage-json", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.cloud_quotas_json is not None and args.service_usage_json is not None:
        cloud_quotas = json.loads(args.cloud_quotas_json.read_text(encoding="utf-8"))
        service_usage = json.loads(args.service_usage_json.read_text(encoding="utf-8"))
        _render_report(cloud_quotas, service_usage)
        return 0

    project = args.project.strip()
    if not project:
        print("Error: set GOOGLE_CLOUD_PROJECT or pass --project.", file=sys.stderr)
        return 2

    import google.auth
    import google.auth.transport.requests

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(google.auth.transport.requests.Request())
    token = str(creds.token)

    try:
        cloud_quotas = _fetch_cloud_quotas(project, token)
        service_usage = _fetch_service_usage(project, token)
    except httpx.HTTPStatusError as exc:
        print(f"HTTP {exc.response.status_code}: {exc.response.text[:400]}", file=sys.stderr)
        return 1

    _render_report(cloud_quotas, service_usage)
    return 0


if __name__ == "__main__":
    sys.exit(main())
