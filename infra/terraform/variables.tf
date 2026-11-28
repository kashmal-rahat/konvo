variable "project_id" {
  description = "Single GCP project ID hosting all Riverbend resources, evals, and deployments."
  type        = string

  validation {
    condition     = length(trimspace(var.project_id)) > 0
    error_message = "project_id must be a non-empty GCP project ID."
  }
}

variable "gcp_region" {
  description = "Primary US GCP region for Cloud Run, Cloud SQL, Model Armor, Artifact Registry, and Secret Manager (must be set explicitly; no hard-coded default)."
  type        = string

  validation {
    condition     = length(trimspace(var.gcp_region)) > 0
    error_message = "gcp_region must be a non-empty GCP region."
  }
}

variable "genai_location" {
  description = "Vertex AI / Agent Platform location for Gemini models (`global` by default; set `us` if US data residency is required, after confirming the chosen model has `us` capacity)."
  type        = string
  default     = "global"
}

variable "github_repository" {
  description = "GitHub repository in 'owner/repo' format authorized via Workload Identity Federation."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "github_repository must be in 'owner/repo' format."
  }
}

variable "scheduling_api_image" {
  description = "Digest-pinned Artifact Registry container image URI for scheduling-api."
  type        = string

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.scheduling_api_image))
    error_message = "scheduling_api_image must be pinned by @sha256:<64-hex-digest>."
  }
}

variable "conversation_gateway_image" {
  description = "Digest-pinned Artifact Registry container image URI for conversation-gateway."
  type        = string

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.conversation_gateway_image))
    error_message = "conversation_gateway_image must be pinned by @sha256:<64-hex-digest>."
  }
}

variable "enable_sql_ha" {
  description = "Optional hardening flag: false = single-zone db-g1-small (99.0% demo SLOs); true = Regional HA db-custom-1-3840 (99.9%/99.5% prod SLOs)."
  type        = bool
  default     = false
}

variable "sql_deletion_protection" {
  description = "Protect the Cloud SQL PostgreSQL 17 instance from accidental deletion."
  type        = bool
  default     = true
}

variable "agent_model" {
  description = "Primary Gemini model ID configured on conversation-gateway."
  type        = string
  default     = "gemini-4-hydrogen"
}

variable "agent_fallback_model" {
  description = "Fallback Gemini model ID for the per-instance circuit breaker."
  type        = string
  default     = "gemini-3.8-flash"
}

variable "screen_model" {
  description = "Pre-screen classifier model ID for emergency/medical-advice screening."
  type        = string
  default     = "gemini-3.5-flash-lite"
}

variable "gemini_priority_paygo" {
  description = "Enable Vertex AI Priority PayGo headers on conversation-gateway agent model calls (1.8x token cost; off by default)."
  type        = bool
  default     = false
}

variable "gateway_max_instances" {
  description = "Upper bound on conversation-gateway Cloud Run instances (cost guardrail)."
  type        = number
  default     = 5
}

variable "gateway_min_instances" {
  description = "Minimum warm Cloud Run instances for conversation-gateway (0 scales to zero; 1 eliminates cold starts)."
  type        = number
  default     = 0

  validation {
    condition     = var.gateway_min_instances >= 0 && var.gateway_min_instances <= var.gateway_max_instances && var.gateway_min_instances == floor(var.gateway_min_instances)
    error_message = "gateway_min_instances must be an integer between 0 and gateway_max_instances."
  }
}

variable "scheduling_api_max_instances" {
  description = "Upper bound on scheduling-api Cloud Run instances (cost guardrail)."
  type        = number
  default     = 5
}

variable "scheduling_api_min_instances" {
  description = "Minimum warm Cloud Run instances for scheduling-api (0 scales to zero; 1 eliminates cold starts)."
  type        = number
  default     = 0

  validation {
    condition     = var.scheduling_api_min_instances >= 0 && var.scheduling_api_min_instances <= var.scheduling_api_max_instances && var.scheduling_api_min_instances == floor(var.scheduling_api_min_instances)
    error_message = "scheduling_api_min_instances must be an integer between 0 and scheduling_api_max_instances."
  }
}

variable "cors_allowed_origins" {
  description = "Optional additional CORS allowlist origins beyond conversation-gateway's own Cloud Run origin (never '*')."
  type        = list(string)
  default     = []

  validation {
    condition     = !contains(var.cors_allowed_origins, "*")
    error_message = "Wildcard '*' is forbidden in cors_allowed_origins."
  }
}

variable "billing_account_id" {
  description = "Billing account ID (XXXXXX-XXXXXX-XXXXXX) for the always-on monthly budget alert."
  type        = string
  default     = ""
}

variable "monthly_budget_amount" {
  description = "Monthly USD spend cap for the GCP billing budget alert (cost guardrail)."
  type        = number
  default     = 50
}

variable "alert_email" {
  description = "Required email address for Cloud Monitoring SLO and security alert notifications."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", trimspace(var.alert_email)))
    error_message = "alert_email must be a valid non-empty email address so alerts notify a real recipient."
  }
}

variable "session_purge_schedule" {
  description = "Cron schedule (America/Denver) for the 30-day session retention purge Cloud Scheduler job."
  type        = string
  default     = "0 3 * * *"
}

variable "manage_vertex_cache_config" {
  description = "When true, enforce project-level Vertex AI cacheConfig retentionType=EPHEMERAL via managed script during apply."
  type        = bool
  default     = true
}

variable "release_version" {
  description = "Application release identifier attached to logs and OpenTelemetry resources."
  type        = string
  default     = "0.1.0"
}

variable "tf_state_bucket" {
  description = "Optional GCS bucket name holding Terraform remote state (grants read-only objectViewer to ci-nightly SA for drift checks)."
  type        = string
  default     = ""
}
