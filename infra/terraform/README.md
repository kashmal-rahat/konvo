# Riverbend Single-Project GCP Infrastructure (Terraform)

Single Terraform root targeting **one GCP project and one environment** (`docs/PLAN.md` Revision 5, `ADR-010`, `ADR-011`). Zero project IDs, regions, domains, or secrets are hard-coded.

## Modules

* `modules/network`: VPC, `/24` Direct VPC egress subnet (`PRIVATE_RANGES_ONLY`), and Private Services Access peering for private-IP Cloud SQL only (no `run.app` DNS zone, no Private Google Access dependency).
* `modules/iam`: Least-privilege service accounts (`scheduling-api`, `conversation-gateway`, `riverbend-db-migrate`, `riverbend-scheduler`, `riverbend-ci-deploy`, `riverbend-ci-evals` scoped to `roles/aiplatform.user` only, `riverbend-ci-nightly`) and GitHub Actions OIDC Workload Identity Federation. Never creates service-account keys.
* `modules/sql`: Cloud SQL PostgreSQL 17 (`edition = "ENTERPRISE"`, private IP only, SSL encrypted-only, IAM auth, PITR + automated backups always on, deletion protection, `scheduling` + `agent_sessions` DBs, `enable_sql_ha` flag switching single-zone `db-g1-small` ↔ Regional HA `db-custom-1-3840`).
* `modules/run-service`: Cloud Run v2 services with Direct VPC egress (`PRIVATE_RANGES_ONLY`), Secret Manager mounts, OTel content-capture-off defaults, `/health/live` & `/health/ready` probes, `cpu_idle = true` + `startup_cpu_boost = true`, configurable `gateway_min_instances` / `scheduling_api_min_instances` (default `0`; set to `1` in gitignored `terraform.tfvars` to eliminate cold starts), `genai_location` (default `global`; set `us` if US data residency is required), optional `gemini_priority_paygo` (default `false`; sets `GEMINI_PRIORITY_PAYGO` on `conversation-gateway` for Vertex AI Priority PayGo, 1.8× token cost), and authoritative `google_cloud_run_v2_service_iam_binding` invoker policies.
* `modules/monitoring`: Cloud Audit Logs (Data Access for Cloud SQL & Secret Manager), Cloud Monitoring dashboard, burn-rate SLO alerts parameterized by `enable_sql_ha`, operational alerts (handoff spike, emergency short-circuit info, circuit breaker open, verification lockout spike, access-code failure spike, `CreateServiceAccountKey`), and monthly billing budget alert (cost guardrails alongside Cloud Run `max-instances` and per-session/per-IP rate limits).

## Voice (Part 2)

The browser voice call is off by default. `voice_enabled = true` turns on the gateway's voice WebSocket route and the widget's call button. The `voice_*` variables set the voice models, their Vertex AI locations, the TTS voice, and the call, session and daily limits; their defaults match `.env.example`. The safety classifier's fallback location (`SCREEN_FALLBACK_LOCATION`) and its timing are not Terraform variables: a deploy uses the code defaults (`us`, a 0.4 s hedge and a 4 s budget). See [`docs/VOICE.md`](../../docs/VOICE.md).

## Usage

1. Copy `backend.hcl.example` → `backend.hcl` (gitignored) and `terraform.tfvars.example` → `terraform.tfvars` (gitignored) with your single GCP project's values.
2. Initialize and validate:
   ```bash
   terraform init -backend-config=backend.hcl
   terraform fmt -check -recursive
   terraform validate
   terraform plan
   ```
3. Populate Secret Manager versions out-of-band (never store secret values in Terraform state), push digest-pinned images to Artifact Registry, then run `terraform apply` and execute the private-VPC migration jobs (`scheduling-api-migrate`, `conversation-gateway-migrate`).
4. For `.github/workflows/nightly.yml` (WIF), configure required repository variables: `GCP_PROJECT_ID`, `GCP_REGION`, `GCP_WIF_PROVIDER`, `GCP_NIGHTLY_SA_EMAIL`, `TF_STATE_BUCKET`, `GATEWAY_SA_EMAIL`, `SCHEDULING_API_IMAGE`, `CONVERSATION_GATEWAY_IMAGE`, and `ALERT_EMAIL` (plus optional `GENAI_LOCATION`, `GCP_BILLING_ACCOUNT_ID`, `MONTHLY_BUDGET_AMOUNT`, and `RELEASE_VERSION`). If `GCP_BILLING_ACCOUNT_ID` is set, grant `roles/billing.viewer` on the billing account to `riverbend-ci-nightly`.
