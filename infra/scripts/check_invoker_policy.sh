#!/usr/bin/env bash
# Verify scheduling-api's Cloud Run IAM invoker policy, project-level IAM bindings,
# and ancestor (folder/organization) IAM bindings (ADR-010):
#   1. scheduling-api has run.googleapis.com/invoker-iam-disabled != true.
#   2. scheduling-api's roles/run.invoker binding contains ONLY the conversation-gateway SA
#      (never allUsers, allAuthenticatedUsers, or any additional principal).
#   3. No project-level or ancestor (folder/organization) IAM binding grants run.routes.invoke
#      to any principal other than the conversation-gateway SA (and roles/owner or this
#      project's Google-managed Cloud Run service agent).
#
# Usage:
#   PROJECT_ID=... GCP_REGION=... GATEWAY_SA_EMAIL=... ./infra/scripts/check_invoker_policy.sh
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-${GOOGLE_CLOUD_PROJECT:-}}"
GCP_REGION="${GCP_REGION:-}"
SERVICE_NAME="${SCHEDULING_API_SERVICE_NAME:-scheduling-api}"
GATEWAY_SA_EMAIL="${GATEWAY_SA_EMAIL:-}"

if [[ -z "${PROJECT_ID}" || -z "${GCP_REGION}" || -z "${GATEWAY_SA_EMAIL}" ]]; then
  echo "ERROR: PROJECT_ID, GCP_REGION, and GATEWAY_SA_EMAIL must be set." >&2
  exit 1
fi

POLICY_JSON="$(gcloud run services get-iam-policy "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" \
  --region="${GCP_REGION}" \
  --format=json)"

SERVICE_JSON="$(gcloud run services describe "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" \
  --region="${GCP_REGION}" \
  --format=json)"

PROJECT_POLICY_JSON="$(gcloud projects get-iam-policy "${PROJECT_ID}" --format=json)"
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"

# Fetch ancestor (folder/organization) IAM policies. Callers with project-only permissions
# (for example riverbend-ci-nightly without folder/org IAM read) will get PERMISSION_DENIED;
# never fail silently — emit an explicit WARNING naming the missing permission.
ANCESTOR_ERR_FILE="$(mktemp)"
trap 'rm -f "${ANCESTOR_ERR_FILE}"' EXIT
ANCESTORS_POLICY_JSON=""
ANCESTORS_STATUS="ok"
if ! ANCESTORS_POLICY_JSON="$(gcloud projects get-ancestors-iam-policy "${PROJECT_ID}" --format=json 2>"${ANCESTOR_ERR_FILE}")"; then
  ANCESTORS_STATUS="unavailable"
  ANCESTORS_POLICY_JSON="[]"
fi
ANCESTOR_ERR_MSG="$(cat "${ANCESTOR_ERR_FILE}")"

python3 - \
  "${POLICY_JSON}" \
  "${SERVICE_JSON}" \
  "${PROJECT_POLICY_JSON}" \
  "${ANCESTORS_POLICY_JSON}" \
  "${ANCESTORS_STATUS}" \
  "${ANCESTOR_ERR_MSG}" \
  "${PROJECT_ID}" \
  "${PROJECT_NUMBER}" \
  "${GATEWAY_SA_EMAIL}" <<'PY'
import json
import subprocess
import sys

policy = json.loads(sys.argv[1])
service = json.loads(sys.argv[2])
project_policy = json.loads(sys.argv[3])
ancestors_policies = json.loads(sys.argv[4])
ancestors_status = sys.argv[5]
ancestors_err_msg = sys.argv[6].strip()
project_id = sys.argv[7]
project_number = sys.argv[8].strip()
expected_member = f"serviceAccount:{sys.argv[9]}"
cloud_run_service_agent = (
    f"serviceAccount:service-{project_number}@serverless-robot-prod.iam.gserviceaccount.com"
)

forbidden = {"allUsers", "allAuthenticatedUsers"}
invoker_members: set[str] = set()
errors: list[str] = []
warnings: list[str] = []

# 1. Service-level invoker_iam_disabled check
annotations = (service.get("metadata") or {}).get("annotations") or {}
invoker_disabled_anno = str(annotations.get("run.googleapis.com/invoker-iam-disabled", "")).lower()
if invoker_disabled_anno == "true" or service.get("invokerIamDisabled") is True:
    errors.append("scheduling-api has run.googleapis.com/invoker-iam-disabled=true (must be false)")

# 2. Service-level roles/run.invoker binding check
for binding in policy.get("bindings") or []:
    role = binding.get("role", "")
    members = set(binding.get("members") or [])
    if members & forbidden:
        errors.append(
            f"Forbidden public principal(s) {sorted(members & forbidden)} found on role {role}"
        )
    if role == "roles/run.invoker":
        invoker_members.update(members)

if invoker_members != {expected_member}:
    errors.append(
        f"roles/run.invoker members mismatch: expected [{expected_member}], got {sorted(invoker_members)}"
    )

# 3. Project-level and ancestor (folder/org) IAM check: expand every role and ensure no
#    unauthorized principal holds run.routes.invoke.
role_cache: dict[str, set[str]] = {}


def _describe_role_permissions(role_name: str) -> set[str]:
    if role_name in role_cache:
        return role_cache[role_name]
    cmd = ["gcloud", "iam", "roles", "describe", role_name, "--format=json"]
    if role_name.startswith("projects/") and "/roles/" in role_name:
        prefix, role_id = role_name.split("/roles/", 1)
        role_project = prefix.split("/", 1)[1]
        cmd = [
            "gcloud",
            "iam",
            "roles",
            "describe",
            role_id,
            f"--project={role_project}",
            "--format=json",
        ]
    elif role_name.startswith("organizations/") and "/roles/" in role_name:
        prefix, role_id = role_name.split("/roles/", 1)
        org_id = prefix.split("/", 1)[1]
        cmd = [
            "gcloud",
            "iam",
            "roles",
            "describe",
            role_id,
            f"--organization={org_id}",
            "--format=json",
        ]
    raw = subprocess.check_output(cmd, text=True)
    perms = set(json.loads(raw).get("includedPermissions") or [])
    role_cache[role_name] = perms
    return perms


def _check_policy_bindings(scope_label: str, iam_policy: dict) -> None:
    for binding in iam_policy.get("bindings") or []:
        role = binding.get("role", "")
        members = set(binding.get("members") or [])
        if not role or not members:
            continue
        if role == "roles/owner":
            # Project/ancestor Owner is explicitly allowed by policy (ADR-010).
            continue
        perms = _describe_role_permissions(role)
        if "run.routes.invoke" in perms:
            allowed_for_role = {expected_member}
            if role == "roles/run.serviceAgent":
                # Google-managed Cloud Run control-plane service agent for this project only.
                allowed_for_role.add(cloud_run_service_agent)
            unauthorized = sorted(m for m in members if m not in allowed_for_role)
            if unauthorized:
                errors.append(
                    f"{scope_label} role {role} grants run.routes.invoke to unauthorized principal(s): {unauthorized}"
                )


_check_policy_bindings(f"Project ({project_id})", project_policy)

ancestor_scopes_checked: list[str] = []
if ancestors_status != "ok":
    detail = f" ({ancestors_err_msg.splitlines()[0]})" if ancestors_err_msg else ""
    warnings.append(
        "WARNING: Could not read ancestor (folder/organization) IAM policies via "
        "`gcloud projects get-ancestors-iam-policy`; caller likely lacks "
        "resourcemanager.folders.getIamPolicy and/or resourcemanager.organizations.getIamPolicy"
        f"{detail}. Project-level and service-level checks still ran."
    )
else:
    for entry in ancestors_policies:
        entry_type = entry.get("type", "")
        entry_id = str(entry.get("id", ""))
        if entry_type == "project":
            continue
        scope_label = f"Ancestor {entry_type} ({entry_id})"
        ancestor_scopes_checked.append(scope_label)
        _check_policy_bindings(scope_label, entry.get("policy") or {})

for warn in warnings:
    print(warn, file=sys.stderr)

if errors:
    for err in errors:
        print(f"ERROR: {err}", file=sys.stderr)
    sys.exit(1)

ancestor_summary = (
    f"checked {len(ancestor_scopes_checked)} ancestor policy(ies): {', '.join(ancestor_scopes_checked)}"
    if ancestor_scopes_checked
    else (
        "ancestor policies unavailable (see WARNING on stderr)"
        if ancestors_status != "ok"
        else "no folder/organization ancestors present"
    )
)
print(
    f"OK: scheduling-api has invoker-iam-disabled=false, roles/run.invoker strictly contains [{expected_member}], "
    f"and no unauthorized project-level or ancestor role grants run.routes.invoke ({ancestor_summary})."
)
PY
