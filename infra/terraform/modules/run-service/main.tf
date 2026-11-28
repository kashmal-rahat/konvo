# Reusable Cloud Run v2 service module with Direct VPC egress (PRIVATE_RANGES_ONLY),
# Secret Manager mounts, OTel privacy env vars, and authoritative invoker IAM policy.

variable "project_id" {
  type = string
}

variable "gcp_region" {
  type = string
}

variable "service_name" {
  type = string
}

variable "image" {
  type = string
}

variable "service_account_email" {
  type = string
}

variable "network_name" {
  type = string
}

variable "subnetwork_name" {
  type = string
}

variable "max_instance_count" {
  type    = number
  default = 5
}

variable "min_instance_count" {
  type    = number
  default = 0
}

variable "cpu" {
  type    = string
  default = "1"
}

variable "memory" {
  type    = string
  default = "512Mi"
}

variable "timeout_seconds" {
  type    = number
  default = 60
}

variable "concurrency" {
  type    = number
  default = 80
}

variable "plain_env_vars" {
  type    = map(string)
  default = {}
}

variable "secret_env_vars" {
  description = "Map of ENV_VAR_NAME => Secret Manager secret_id (mounted as latest version)."
  type        = map(string)
  default     = {}
}

variable "invoker_iam_disabled" {
  description = "When true, disable Cloud Run Invoker IAM check for public browser services under Domain Restricted Sharing (NEVER true on scheduling-api)."
  type        = bool
  default     = false
}

variable "invoker_members" {
  description = "Authoritative list of IAM members granted roles/run.invoker when invoker_iam_disabled is false (uses iam_binding, never _member)."
  type        = list(string)
  default     = []
}

variable "deletion_protection" {
  type    = bool
  default = false
}

resource "google_cloud_run_v2_service" "this" {
  project              = var.project_id
  name                 = var.service_name
  location             = var.gcp_region
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = var.invoker_iam_disabled
  deletion_protection  = var.deletion_protection

  template {
    service_account                  = var.service_account_email
    max_instance_request_concurrency = var.concurrency
    timeout                          = "${var.timeout_seconds}s"

    scaling {
      min_instance_count = var.min_instance_count
      max_instance_count = var.max_instance_count
    }

    vpc_access {
      network_interfaces {
        network    = var.network_name
        subnetwork = var.subnetwork_name
      }
      egress = "PRIVATE_RANGES_ONLY"
    }

    containers {
      image = var.image

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = var.cpu
          memory = var.memory
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      # Mandatory HIPAA / OTel content-capture off defaults (cannot be overridden by callers)
      env {
        name  = "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"
        value = "false"
      }

      env {
        name  = "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"
        value = "NO_CONTENT"
      }

      dynamic "env" {
        for_each = var.plain_env_vars
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = var.secret_env_vars
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }

      startup_probe {
        http_get {
          path = "/health/ready"
          port = 8080
        }
        initial_delay_seconds = 1
        period_seconds        = 2
        timeout_seconds       = 5
        failure_threshold     = 20
      }

      liveness_probe {
        http_get {
          path = "/health/live"
          port = 8080
        }
        initial_delay_seconds = 15
        period_seconds        = 30
        timeout_seconds       = 5
        failure_threshold     = 3
      }
    }
  }

  lifecycle {
    # Cloud Run v2 API injects a top-level scaling block alongside template.scaling.
    ignore_changes = [scaling]
  }
}

# Authoritative invoker binding (ADR-010): replaces any stray manual invoker grant.
resource "google_cloud_run_v2_service_iam_binding" "invoker" {
  count    = var.invoker_iam_disabled ? 0 : 1
  project  = var.project_id
  location = var.gcp_region
  name     = google_cloud_run_v2_service.this.name
  role     = "roles/run.invoker"
  members  = var.invoker_members
}

output "name" {
  value = google_cloud_run_v2_service.this.name
}

output "uri" {
  value = google_cloud_run_v2_service.this.uri
}

