# Least-privilege IAM service accounts and GitHub OIDC Workload Identity Federation.
# NEVER creates google_service_account_key resources (enforced by CI + audit alert, ADR-010).

variable "project_id" {
  type = string
}

variable "project_number" {
  type = string
}

variable "github_repository" {
  type = string
}

variable "artifact_registry_location" {
  type = string
}

variable "artifact_registry_repository" {
  type = string
}

locals {
  github_owner = split("/", var.github_repository)[0]
}

# --- Runtime & Operations Service Accounts ---

resource "google_service_account" "scheduling_api" {
  project      = var.project_id
  account_id   = "scheduling-api"
  display_name = "Riverbend Scheduling API Runtime"
}

resource "google_service_account" "conversation_gateway" {
  project      = var.project_id
  account_id   = "conversation-gateway"
  display_name = "Riverbend Conversation Gateway Runtime"
}

resource "google_service_account" "db_migrate" {
  project      = var.project_id
  account_id   = "riverbend-db-migrate"
  display_name = "Riverbend Cloud SQL Schema Migration Job"
}

resource "google_service_account" "scheduler_invoker" {
  project      = var.project_id
  account_id   = "riverbend-scheduler"
  display_name = "Riverbend Cloud Scheduler Purge Invoker"
}

# --- CI / WIF Service Accounts ---

resource "google_service_account" "ci_deploy" {
  project      = var.project_id
  account_id   = "riverbend-ci-deploy"
  display_name = "Riverbend GitHub Actions Deploy (WIF)"
}

resource "google_service_account" "ci_evals" {
  project      = var.project_id
  account_id   = "riverbend-ci-evals"
  display_name = "Riverbend GitHub Actions Live Evals (WIF, aiplatform.user only)"
}

resource "google_service_account" "ci_nightly" {
  project      = var.project_id
  account_id   = "riverbend-ci-nightly"
  display_name = "Riverbend GitHub Actions Nightly Drift & Policy Verification (WIF)"
}

# --- Runtime IAM Bindings (Least Privilege) ---

resource "google_project_iam_member" "scheduling_api_roles" {
  for_each = toset([
    "roles/cloudsql.client",
    "roles/cloudsql.instanceUser",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
    "roles/cloudtrace.agent",
    # Telemetry API least-privilege trace-only writer + Service Usage consumer for quota checks.
    "roles/telemetry.tracesWriter",
    "roles/serviceusage.serviceUsageConsumer",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.scheduling_api.email}"
}

resource "google_project_iam_member" "conversation_gateway_roles" {
  for_each = toset([
    "roles/cloudsql.client",
    "roles/cloudsql.instanceUser",
    "roles/aiplatform.user",
    "roles/modelarmor.user",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
    "roles/cloudtrace.agent",
    # Telemetry API trace-only writer + Service Usage consumer for quota checks.
    "roles/telemetry.tracesWriter",
    "roles/serviceusage.serviceUsageConsumer",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.conversation_gateway.email}"
}

resource "google_project_iam_member" "db_migrate_roles" {
  for_each = toset([
    "roles/cloudsql.client",
    "roles/cloudsql.instanceUser",
    "roles/logging.logWriter",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.db_migrate.email}"
}

# --- CI Eval SA: STRICTLY roles/aiplatform.user ONLY (no SQL, no Secret Manager, no Run) ---

resource "google_project_iam_member" "ci_evals_aiplatform_only" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_service_account.ci_evals.email}"
}

# --- CI Deploy SA (M11 digest deploy + Artifact Registry push, WITHOUT run.routes.invoke) ---
# ADR-010: Predefined roles/run.developer includes run.routes.invoke and run.jobs.run,
# which would allow riverbend-ci-deploy to invoke scheduling-api. Use a least-privilege custom
# role omitting run.routes.invoke and run.jobs.run instead.

resource "google_project_iam_custom_role" "ci_cloud_run_deployer" {
  project     = var.project_id
  role_id     = "riverbendCloudRunDeployer"
  title       = "Riverbend Cloud Run Deployer (No Route Invoke)"
  description = "Deploys Cloud Run services and jobs for Riverbend without run.routes.invoke or run.jobs.run (ADR-010)."

  permissions = [
    "resourcemanager.projects.get",
    "run.configurations.get",
    "run.configurations.list",
    "run.executions.get",
    "run.executions.list",
    "run.jobs.create",
    "run.jobs.get",
    "run.jobs.list",
    "run.jobs.update",
    "run.operations.get",
    "run.operations.list",
    "run.revisions.delete",
    "run.revisions.get",
    "run.revisions.list",
    "run.routes.get",
    "run.routes.list",
    "run.services.create",
    "run.services.get",
    "run.services.list",
    "run.services.update",
  ]
}

resource "google_project_iam_member" "ci_deploy_roles" {
  for_each = {
    cloud_run_deployer = google_project_iam_custom_role.ci_cloud_run_deployer.name
    monitoring_viewer  = "roles/monitoring.viewer"
  }

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.ci_deploy.email}"
}

resource "google_artifact_registry_repository_iam_member" "ci_deploy_ar_writer" {
  project    = var.project_id
  location   = var.artifact_registry_location
  repository = var.artifact_registry_repository
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.ci_deploy.email}"
}

resource "google_service_account_iam_member" "ci_deploy_act_as_runtime" {
  for_each = {
    scheduling_api       = google_service_account.scheduling_api.name
    conversation_gateway = google_service_account.conversation_gateway.name
    db_migrate           = google_service_account.db_migrate.name
  }

  service_account_id = each.value
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.ci_deploy.email}"
}

# --- CI Nightly SA (least-privilege read-only: Terraform plan, invoker policy, cacheConfig) ---
# Zero primitive roles (no roles/viewer) and zero secretAccessor access.

resource "google_project_iam_member" "ci_nightly_roles" {
  for_each = toset([
    "roles/run.viewer",
    "roles/cloudsql.viewer",
    "roles/compute.networkViewer",
    "roles/iam.securityReviewer",
    "roles/iam.workloadIdentityPoolViewer",
    "roles/secretmanager.viewer",
    "roles/artifactregistry.reader",
    "roles/monitoring.viewer",
    "roles/logging.viewer",
    "roles/cloudscheduler.viewer",
    "roles/serviceusage.serviceUsageViewer",
    "roles/aiplatform.viewer",
    "roles/modelarmor.viewer",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.ci_nightly.email}"
}

# --- GitHub Actions OIDC Workload Identity Federation ---

resource "google_iam_workload_identity_pool" "github" {
  project                   = var.project_id
  workload_identity_pool_id = "github-actions-pool"
  display_name              = "GitHub Actions WIF Pool"
  description               = "OIDC Workload Identity Pool for keyless GitHub Actions authentication."
}

resource "google_iam_workload_identity_pool_provider" "github" {
  project                            = var.project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-oidc"
  display_name                       = "GitHub OIDC Provider"

  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.actor"      = "assertion.actor"
    "attribute.repository" = "assertion.repository"
    "attribute.ref"        = "assertion.ref"
  }

  # Restrict federation strictly to the configured repository owner and repository.
  attribute_condition = "assertion.repository_owner == '${local.github_owner}' && assertion.repository == '${var.github_repository}'"

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

# Restrict ci-deploy strictly to refs/heads/main (provider attribute_condition already
# restricts the pool to var.github_repository); keep ci-evals and ci-nightly repo-scoped.
resource "google_service_account_iam_member" "wif_ci_deploy_main_only" {
  service_account_id = google_service_account.ci_deploy.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/projects/${var.project_number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.github.workload_identity_pool_id}/attribute.ref/refs/heads/main"
}

resource "google_service_account_iam_member" "wif_bindings" {
  for_each = {
    ci_evals   = google_service_account.ci_evals.name
    ci_nightly = google_service_account.ci_nightly.name
  }

  service_account_id = each.value
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/projects/${var.project_number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.github.workload_identity_pool_id}/attribute.repository/${var.github_repository}"
}

output "scheduling_api_sa_email" {
  value = google_service_account.scheduling_api.email
}

output "conversation_gateway_sa_email" {
  value = google_service_account.conversation_gateway.email
}

output "db_migrate_sa_email" {
  value = google_service_account.db_migrate.email
}

output "scheduler_invoker_sa_email" {
  value = google_service_account.scheduler_invoker.email
}

output "ci_deploy_sa_email" {
  value = google_service_account.ci_deploy.email
}

output "ci_evals_sa_email" {
  value = google_service_account.ci_evals.email
}

output "ci_nightly_sa_email" {
  value = google_service_account.ci_nightly.email
}

output "wif_provider_name" {
  value = google_iam_workload_identity_pool_provider.github.name
}
