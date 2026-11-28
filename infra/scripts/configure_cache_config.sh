#!/usr/bin/env bash
# Manage and drift-check project-level Vertex AI cacheConfig (ZDR: EPHEMERAL).
#
# Usage:
#   PROJECT_ID=... ./infra/scripts/configure_cache_config.sh           # enforce EPHEMERAL
#   PROJECT_ID=... ./infra/scripts/configure_cache_config.sh --check   # drift check only
#
# Requires: gcloud (or ACCESS_TOKEN env var), curl, python3.
set -euo pipefail

MODE="apply"
if [[ "${1:-}" == "--check" ]]; then
  MODE="check"
fi

PROJECT_ID="${PROJECT_ID:-${GOOGLE_CLOUD_PROJECT:-}}"
GCP_REGION="${GCP_REGION:-}"

if [[ -z "${PROJECT_ID}" || -z "${GCP_REGION}" ]]; then
  echo "ERROR: PROJECT_ID (or GOOGLE_CLOUD_PROJECT) and GCP_REGION must be set." >&2
  exit 1
fi

if [[ -n "${ACCESS_TOKEN:-}" ]]; then
  TOKEN="${ACCESS_TOKEN}"
else
  TOKEN="$(gcloud auth print-access-token)"
fi

ENDPOINT="https://${GCP_REGION}-aiplatform.googleapis.com/v1/projects/${PROJECT_ID}/cacheConfig"

if [[ "${MODE}" == "apply" ]]; then
  echo "Enforcing Vertex AI project cacheConfig retentionType=EPHEMERAL..."
  curl -sfS -X PATCH \
    -H "Authorization: Bearer ${TOKEN}" \
    -H "Content-Type: application/json" \
    "${ENDPOINT}" \
    -d "{\"name\":\"projects/${PROJECT_ID}/cacheConfig\",\"retentionConfig\":{\"retentionType\":\"EPHEMERAL\"}}" >/dev/null
fi

RESPONSE="$(curl -sfS -X GET \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  "${ENDPOINT}")"

python3 - "${RESPONSE}" <<'PY'
import json
import sys

data = json.loads(sys.argv[1])
retention = (data.get("retentionConfig") or {}).get("retentionType")
disable_cache = bool(data.get("disableCache", False))

if retention == "EPHEMERAL" or disable_cache:
    print(f"OK: Vertex AI cacheConfig verified (retentionType={retention!r}, disableCache={disable_cache}).")
    sys.exit(0)

print(
    f"ERROR: Vertex AI cacheConfig drift detected (expected retentionType='EPHEMERAL' or disableCache=True, got retentionType={retention!r}, disableCache={disable_cache}).",
    file=sys.stderr,
)
sys.exit(1)
PY

