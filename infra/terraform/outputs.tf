output "scheduling_api_uri" {
  description = "Cloud Run URI of scheduling-api (IAM-only invoker: conversation-gateway SA)."
  value       = module.scheduling_api.uri
}

output "scheduling_api_deterministic_url" {
  description = "Deterministic Cloud Run URL used as ID_TOKEN_AUDIENCE and SCHEDULING_API_URL."
  value       = local.scheduling_api_deterministic_url
}

output "conversation_gateway_uri" {
  description = "Public Cloud Run URI of conversation-gateway serving the widget and chat API."
  value       = module.conversation_gateway.uri
}

output "cloud_sql_connection_name" {
  description = "Cloud SQL PostgreSQL 17 instance connection name."
  value       = module.sql.connection_name
}

output "cloud_sql_private_ip" {
  description = "Cloud SQL PostgreSQL 17 private IP address."
  value       = module.sql.private_ip_address
}

output "artifact_registry_repository_url" {
  description = "Artifact Registry Docker repository base URL."
  value       = "${google_artifact_registry_repository.riverbend.location}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.riverbend.repository_id}"
}

output "model_armor_template_id" {
  description = "Regional Model Armor template ID."
  value       = google_model_armor_template.prompt_guard.template_id
}

output "wif_provider_name" {
  description = "GitHub Actions Workload Identity Federation provider resource name."
  value       = module.iam.wif_provider_name
}

output "service_accounts" {
  description = "Least-privilege service account emails created in the single GCP project."
  value = {
    scheduling_api       = module.iam.scheduling_api_sa_email
    conversation_gateway = module.iam.conversation_gateway_sa_email
    db_migrate           = module.iam.db_migrate_sa_email
    ci_deploy            = module.iam.ci_deploy_sa_email
    ci_evals             = module.iam.ci_evals_sa_email
    ci_nightly           = module.iam.ci_nightly_sa_email
  }
}

output "secret_ids" {
  description = "Secret Manager secret IDs whose versions must be populated out-of-band."
  value       = local.secret_ids
}

