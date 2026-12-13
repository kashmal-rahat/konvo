# Riverbend Scheduling Assistant — Single-Project GCP Infrastructure Root (Revision 5)
# Single environment, single GCP project; zero hard-coded project IDs, regions, or domains.

data "google_project" "current" {
  project_id = var.project_id
}

locals {
  required_apis = toset([
    "aiplatform.googleapis.com",
    "artifactregistry.googleapis.com",
    "billingbudgets.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "cloudscheduler.googleapis.com",
    "cloudtrace.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "logging.googleapis.com",
    "modelarmor.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com",
    "serviceusage.googleapis.com",
    "sqladmin.googleapis.com",
    "telemetry.googleapis.com",
  ])

  # Deterministic Cloud Run v2 URLs eliminate circular dependencies between services
  # while keeping OIDC ID-token audience validation exact (no trailing slash).
  scheduling_api_deterministic_url       = "https://scheduling-api-${data.google_project.current.number}.${var.gcp_region}.run.app"
  conversation_gateway_deterministic_url = "https://conversation-gateway-${data.google_project.current.number}.${var.gcp_region}.run.app"

  gateway_cors_origins = join(
    ",",
    distinct(concat([local.conversation_gateway_deterministic_url], var.cors_allowed_origins))
  )

  # Secret definitions: values are populated out-of-band via `gcloud secrets versions add`
  # so raw secrets NEVER enter Terraform state.
  secret_ids = {
    slot_token_hmac_key        = "riverbend-slot-token-hmac-key"
    appointment_token_hmac_key = "riverbend-appointment-token-hmac-key"
    hash_hmac_key              = "riverbend-hash-hmac-key"
    session_cookie_key         = "riverbend-session-cookie-key"
    chat_access_code           = "riverbend-chat-access-code"
  }
}

resource "google_project_service" "apis" {
  for_each = local.required_apis

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# --- Artifact Registry (Digest-Pinned Distroless Images) ---

resource "google_artifact_registry_repository" "riverbend" {
  project       = var.project_id
  location      = var.gcp_region
  repository_id = "riverbend"
  format        = "DOCKER"
  description   = "Distroless non-root container images for Riverbend Scheduling Assistant."

  cleanup_policies {
    id     = "keep-recent-versions"
    action = "KEEP"
    most_recent_versions {
      keep_count = 10
    }
  }

  depends_on = [google_project_service.apis]
}

# --- Secret Manager (US Regional Replication; Least-Privilege Per-Secret Access) ---

resource "google_secret_manager_secret" "secrets" {
  for_each = local.secret_ids

  project   = var.project_id
  secret_id = each.value

  replication {
    user_managed {
      replicas {
        location = var.gcp_region
      }
    }
  }

  depends_on = [google_project_service.apis]
}

# --- Model Armor Prompt Screening Template (Regional Endpoint) ---

resource "google_model_armor_template" "prompt_guard" {
  project     = var.project_id
  location    = var.gcp_region
  template_id = "riverbend-prompt-guard"

  filter_config {
    pi_and_jailbreak_filter_settings {
      filter_enforcement = "ENABLED"
      confidence_level   = "MEDIUM_AND_ABOVE"
    }

    malicious_uri_filter_settings {
      filter_enforcement = "ENABLED"
    }

    sdp_settings {
      basic_config {
        filter_enforcement = "ENABLED"
      }
    }

    rai_settings {
      rai_filters {
        filter_type      = "DANGEROUS"
        confidence_level = "HIGH"
      }
      rai_filters {
        filter_type      = "HATE_SPEECH"
        confidence_level = "HIGH"
      }
    }
  }

  template_metadata {
    enforcement_type = "INSPECT_ONLY"
    # Verified live that log_sanitize_operations=true logs raw patient prompts in
    # sanitizationInput.text; keep disabled for HIPAA zero-PII logging while retaining
    # template-change audit logs.
    log_sanitize_operations = false
    log_template_operations = true
  }

  depends_on = [google_project_service.apis]
}

# --- Networking (VPC + Direct VPC Egress Subnet + PSA for Cloud SQL Private IP Only) ---

module "network" {
  source = "./modules/network"

  project_id = var.project_id
  gcp_region = var.gcp_region

  depends_on = [google_project_service.apis]
}

# --- Least-Privilege IAM & GitHub OIDC Workload Identity Federation ---

module "iam" {
  source = "./modules/iam"

  project_id                   = var.project_id
  project_number               = data.google_project.current.number
  github_repository            = var.github_repository
  artifact_registry_location   = google_artifact_registry_repository.riverbend.location
  artifact_registry_repository = google_artifact_registry_repository.riverbend.repository_id

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "ci_nightly_state_reader" {
  count  = var.tf_state_bucket != "" ? 1 : 0
  bucket = var.tf_state_bucket
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${module.iam.ci_nightly_sa_email}"
}

# Per-secret IAM bindings: scheduling-api gets slot/appointment/hash keys;
# conversation-gateway gets hash/session_cookie/chat_access_code; ci-evals gets NONE.
resource "google_secret_manager_secret_iam_member" "scheduling_api_secrets" {
  for_each = toset([
    "slot_token_hmac_key",
    "appointment_token_hmac_key",
    "hash_hmac_key",
  ])

  project   = var.project_id
  secret_id = google_secret_manager_secret.secrets[each.value].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${module.iam.scheduling_api_sa_email}"
}

resource "google_secret_manager_secret_iam_member" "conversation_gateway_secrets" {
  for_each = toset([
    "hash_hmac_key",
    "session_cookie_key",
    "chat_access_code",
  ])

  project   = var.project_id
  secret_id = google_secret_manager_secret.secrets[each.value].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${module.iam.conversation_gateway_sa_email}"
}

# --- Cloud SQL PostgreSQL 17 (edition=ENTERPRISE, Private IP, IAM Auth, enable_sql_ha Flag) ---

module "sql" {
  source = "./modules/sql"

  project_id                    = var.project_id
  gcp_region                    = var.gcp_region
  network_self_link             = module.network.network_self_link
  private_vpc_connection_id     = module.network.private_vpc_connection_id
  enable_sql_ha                 = var.enable_sql_ha
  deletion_protection           = var.sql_deletion_protection
  scheduling_api_sa_email       = module.iam.scheduling_api_sa_email
  conversation_gateway_sa_email = module.iam.conversation_gateway_sa_email
  db_migrate_sa_email           = module.iam.db_migrate_sa_email

  depends_on = [google_project_service.apis]
}

# --- Cloud Run v2 Services ---

module "scheduling_api" {
  source = "./modules/run-service"

  project_id            = var.project_id
  gcp_region            = var.gcp_region
  service_name          = "scheduling-api"
  image                 = var.scheduling_api_image
  service_account_email = module.iam.scheduling_api_sa_email
  network_name          = module.network.network_name
  subnetwork_name       = module.network.egress_subnet_name
  min_instance_count    = var.scheduling_api_min_instances
  max_instance_count    = var.scheduling_api_max_instances
  cpu                   = "1"
  memory                = "512Mi"
  timeout_seconds       = 30

  # ADR-010: Authoritative invoker binding strictly for conversation-gateway SA ONLY.
  invoker_iam_disabled = false
  invoker_members      = ["serviceAccount:${module.iam.conversation_gateway_sa_email}"]

  plain_env_vars = {
    APP_ENV                   = "production"
    GOOGLE_CLOUD_PROJECT      = var.project_id
    CLOUD_SQL_INSTANCE        = module.sql.connection_name
    DB_IAM_USER               = module.sql.scheduling_api_db_user
    SCHEDULING_DB_NAME        = module.sql.scheduling_db_name
    TRUSTED_GATEWAY_SA_EMAIL  = module.iam.conversation_gateway_sa_email
    ID_TOKEN_AUDIENCE         = local.scheduling_api_deterministic_url
    LOG_LEVEL                 = "INFO"
    OTEL_EXPORTER             = "otlp"
    OTEL_OTLP_TRACES_ENDPOINT = "https://telemetry.googleapis.com/v1/traces"
    RELEASE                   = var.release_version
  }

  secret_env_vars = {
    SLOT_TOKEN_HMAC_KEY        = google_secret_manager_secret.secrets["slot_token_hmac_key"].secret_id
    APPOINTMENT_TOKEN_HMAC_KEY = google_secret_manager_secret.secrets["appointment_token_hmac_key"].secret_id
    HASH_HMAC_KEY              = google_secret_manager_secret.secrets["hash_hmac_key"].secret_id
  }

  depends_on = [
    google_secret_manager_secret_iam_member.scheduling_api_secrets,
    module.sql,
  ]
}

module "conversation_gateway" {
  source = "./modules/run-service"

  project_id            = var.project_id
  gcp_region            = var.gcp_region
  service_name          = "conversation-gateway"
  image                 = var.conversation_gateway_image
  service_account_email = module.iam.conversation_gateway_sa_email
  network_name          = module.network.network_name
  subnetwork_name       = module.network.egress_subnet_name
  min_instance_count    = var.gateway_min_instances
  max_instance_count    = var.gateway_max_instances
  cpu                   = "1"
  memory                = "1Gi"
  timeout_seconds       = 900 # Covers 600s max voice call + 30s finish + 15s close (F23); text turns keep 30s limit in code

  # Public browser entrypoint protected by shared CHAT_ACCESS_CODE (ADR-011) + Origin CSRF + rate limits.
  # Uses Cloud Run v2 invoker_iam_disabled=true so public browser access works under Domain Restricted Sharing.
  invoker_iam_disabled = true
  invoker_members      = []

  plain_env_vars = {
    APP_ENV                                = "production"
    LLM_MODE                               = "live"
    GOOGLE_CLOUD_PROJECT                   = var.project_id
    GOOGLE_CLOUD_LOCATION                  = var.genai_location
    GCP_REGION                             = var.gcp_region
    GOOGLE_GENAI_USE_ENTERPRISE            = "TRUE"
    AGENT_MODEL                            = var.agent_model
    AGENT_FALLBACK_MODEL                   = var.agent_fallback_model
    SCREEN_MODEL                           = var.screen_model
    GEMINI_PRIORITY_PAYGO                  = var.gemini_priority_paygo ? "true" : "false"
    MODEL_ARMOR_TEMPLATE_ID                = google_model_armor_template.prompt_guard.template_id
    CLOUD_SQL_INSTANCE                     = module.sql.connection_name
    DB_IAM_USER                            = module.sql.conversation_gateway_db_user
    SESSION_DB_NAME                        = module.sql.session_db_name
    SCHEDULING_API_URL                     = local.scheduling_api_deterministic_url
    ID_TOKEN_AUDIENCE                      = local.scheduling_api_deterministic_url
    CLIENT_IP_MODE                         = "direct_cloud_run"
    CHAT_ACCESS_MODE                       = "required"
    WIDGET_DIST_DIR                        = "/app/widget-dist"
    CORS_ALLOWED_ORIGINS                   = local.gateway_cors_origins
    VOICE_ENABLED                          = var.voice_enabled ? "true" : "false"
    VOICE_TEXT_MODEL                       = var.voice_text_model
    VOICE_FALLBACK_MODEL                   = var.voice_fallback_model
    VOICE_STT_MODEL                        = var.voice_stt_model
    VOICE_TTS_MODEL                        = var.voice_tts_model
    VOICE_TEXT_LOCATION                    = var.voice_text_location
    VOICE_STT_LOCATION                     = var.voice_stt_location
    VOICE_TTS_LOCATION                     = var.voice_tts_location
    VOICE_TTS_VOICE                        = var.voice_tts_voice
    VOICE_MAX_CALL_SECONDS                 = tostring(var.voice_max_call_seconds)
    VOICE_MAX_CALLS_PER_INSTANCE           = tostring(var.voice_max_calls_per_instance)
    VOICE_MAX_CALLS_PER_SESSION_PER_DAY    = tostring(var.voice_max_calls_per_session_per_day)
    VOICE_MAX_MINUTES_PER_SESSION_PER_DAY  = tostring(var.voice_max_minutes_per_session_per_day)
    VOICE_MAX_MINUTES_PER_DAY              = tostring(var.voice_max_minutes_per_day)
    VOICE_PHRASE_BANK_MIN_INTERVAL_SECONDS = tostring(var.voice_phrase_bank_min_interval_seconds)
    LOG_LEVEL                              = "INFO"
    OTEL_EXPORTER                          = "otlp"
    OTEL_OTLP_TRACES_ENDPOINT              = "https://telemetry.googleapis.com/v1/traces"
    RELEASE                                = var.release_version
  }

  secret_env_vars = {
    HASH_HMAC_KEY      = google_secret_manager_secret.secrets["hash_hmac_key"].secret_id
    SESSION_COOKIE_KEY = google_secret_manager_secret.secrets["session_cookie_key"].secret_id
    CHAT_ACCESS_CODE   = google_secret_manager_secret.secrets["chat_access_code"].secret_id
  }

  depends_on = [
    google_secret_manager_secret_iam_member.conversation_gateway_secrets,
    module.scheduling_api,
    module.sql,
  ]
}

# --- Cloud Run Jobs: Private-VPC Schema Migrations & 30-Day Session Retention Purge ---

resource "google_cloud_run_v2_job" "scheduling_api_migrate" {
  project             = var.project_id
  name                = "scheduling-api-migrate"
  location            = var.gcp_region
  deletion_protection = false

  template {
    template {
      service_account = module.iam.db_migrate_sa_email
      timeout         = "300s"
      max_retries     = 1

      vpc_access {
        network_interfaces {
          network    = module.network.network_name
          subnetwork = module.network.egress_subnet_name
        }
        egress = "PRIVATE_RANGES_ONLY"
      }

      containers {
        image   = var.scheduling_api_image
        command = ["/app/.venv/bin/python", "-m", "scheduling_api.adapters.persistence.bootstrap_grants"]

        env {
          name  = "APP_ENV"
          value = "production"
        }
        env {
          name  = "CLOUD_SQL_INSTANCE"
          value = module.sql.connection_name
        }
        env {
          name  = "DB_IAM_USER"
          value = module.sql.db_migrate_db_user
        }
        env {
          name  = "SCHEDULING_DB_NAME"
          value = module.sql.scheduling_db_name
        }
        env {
          name  = "APP_DB_IAM_USER"
          value = module.sql.scheduling_api_db_user
        }
      }
    }
  }

  depends_on = [module.sql]
}

resource "google_cloud_run_v2_job" "conversation_gateway_migrate" {
  project             = var.project_id
  name                = "conversation-gateway-migrate"
  location            = var.gcp_region
  deletion_protection = false

  template {
    template {
      service_account = module.iam.db_migrate_sa_email
      timeout         = "300s"
      max_retries     = 1

      vpc_access {
        network_interfaces {
          network    = module.network.network_name
          subnetwork = module.network.egress_subnet_name
        }
        egress = "PRIVATE_RANGES_ONLY"
      }

      containers {
        image   = var.conversation_gateway_image
        command = ["/app/.venv/bin/python", "-m", "conversation_gateway.persistence.bootstrap_grants"]

        env {
          name  = "APP_ENV"
          value = "production"
        }
        env {
          name  = "CLOUD_SQL_INSTANCE"
          value = module.sql.connection_name
        }
        env {
          name  = "DB_IAM_USER"
          value = module.sql.db_migrate_db_user
        }
        env {
          name  = "SESSION_DB_NAME"
          value = module.sql.session_db_name
        }
        env {
          name  = "APP_DB_IAM_USER"
          value = module.sql.conversation_gateway_db_user
        }
      }
    }
  }

  depends_on = [module.sql]
}

resource "google_cloud_run_v2_job" "session_purge" {
  project             = var.project_id
  name                = "riverbend-session-purge"
  location            = var.gcp_region
  deletion_protection = false

  template {
    template {
      service_account = module.iam.conversation_gateway_sa_email
      timeout         = "600s"
      max_retries     = 1

      vpc_access {
        network_interfaces {
          network    = module.network.network_name
          subnetwork = module.network.egress_subnet_name
        }
        egress = "PRIVATE_RANGES_ONLY"
      }

      containers {
        image   = var.conversation_gateway_image
        command = ["/app/.venv/bin/python", "-m", "conversation_gateway.purge"]

        env {
          name  = "APP_ENV"
          value = "production"
        }
        env {
          name  = "LLM_MODE"
          value = "live"
        }
        env {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = var.project_id
        }
        env {
          name  = "GOOGLE_CLOUD_LOCATION"
          value = var.genai_location
        }
        env {
          name  = "GCP_REGION"
          value = var.gcp_region
        }
        env {
          name  = "GOOGLE_GENAI_USE_ENTERPRISE"
          value = "TRUE"
        }
        env {
          name  = "MODEL_ARMOR_TEMPLATE_ID"
          value = google_model_armor_template.prompt_guard.template_id
        }
        env {
          name  = "CLOUD_SQL_INSTANCE"
          value = module.sql.connection_name
        }
        env {
          name  = "DB_IAM_USER"
          value = module.sql.conversation_gateway_db_user
        }
        env {
          name  = "SESSION_DB_NAME"
          value = module.sql.session_db_name
        }
        env {
          name  = "SCHEDULING_API_URL"
          value = local.scheduling_api_deterministic_url
        }
        env {
          name  = "ID_TOKEN_AUDIENCE"
          value = local.scheduling_api_deterministic_url
        }
        env {
          name  = "CLIENT_IP_MODE"
          value = "direct_cloud_run"
        }
        env {
          name  = "CHAT_ACCESS_MODE"
          value = "required"
        }
        env {
          name = "HASH_HMAC_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.secrets["hash_hmac_key"].secret_id
              version = "latest"
            }
          }
        }
        env {
          name = "SESSION_COOKIE_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.secrets["session_cookie_key"].secret_id
              version = "latest"
            }
          }
        }
        env {
          name = "CHAT_ACCESS_CODE"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.secrets["chat_access_code"].secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }

  depends_on = [
    google_secret_manager_secret_iam_member.conversation_gateway_secrets,
    module.sql,
  ]
}

resource "google_cloud_run_v2_job_iam_member" "scheduler_purge_invoker" {
  project  = var.project_id
  location = var.gcp_region
  name     = google_cloud_run_v2_job.session_purge.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${module.iam.scheduler_invoker_sa_email}"
}

resource "google_cloud_scheduler_job" "session_purge_daily" {
  project     = var.project_id
  region      = var.gcp_region
  name        = "riverbend-session-purge-daily"
  description = "Triggers the 30-day HIPAA session retention purge job daily."
  schedule    = var.session_purge_schedule
  time_zone   = "America/Denver"

  http_target {
    http_method = "POST"
    uri         = "https://${var.gcp_region}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${data.google_project.current.number}/jobs/${google_cloud_run_v2_job.session_purge.name}:run"

    oauth_token {
      service_account_email = module.iam.scheduler_invoker_sa_email
    }
  }

  depends_on = [
    google_cloud_run_v2_job_iam_member.scheduler_purge_invoker,
    google_project_service.apis,
  ]
}

# --- Observability, Audit Logging, SLOs, Alerts & Cost Guardrails ---

module "monitoring" {
  source = "./modules/monitoring"

  project_id                        = var.project_id
  project_number                    = data.google_project.current.number
  gcp_region                        = var.gcp_region
  enable_sql_ha                     = var.enable_sql_ha
  scheduling_api_service_name       = module.scheduling_api.name
  conversation_gateway_service_name = module.conversation_gateway.name
  sql_instance_name                 = module.sql.instance_name
  billing_account_id                = var.billing_account_id
  monthly_budget_amount             = var.monthly_budget_amount
  alert_email                       = var.alert_email

  depends_on = [google_project_service.apis]
}

# --- Vertex AI Project-Level ZDR cacheConfig (EPHEMERAL) ---

resource "terraform_data" "vertex_cache_config" {
  count = var.manage_vertex_cache_config ? 1 : 0

  triggers_replace = {
    project_id = var.project_id
    gcp_region = var.gcp_region
    mode       = "EPHEMERAL"
  }

  provisioner "local-exec" {
    command = "PROJECT_ID='${var.project_id}' GCP_REGION='${var.gcp_region}' bash '${path.module}/../scripts/configure_cache_config.sh'"
  }

  depends_on = [google_project_service.apis]
}
