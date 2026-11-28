# Cloud SQL for PostgreSQL 17 module (single-project, private IP only, IAM auth, no CMEK).
# edition = "ENTERPRISE" is explicitly set (Postgres 17 defaults to ENTERPRISE_PLUS,
# which rejects shared-core db-g1-small and standard db-custom-* tiers).

variable "project_id" {
  type = string
}

variable "gcp_region" {
  type = string
}

variable "network_self_link" {
  type = string
}

variable "private_vpc_connection_id" {
  type = string
}

variable "enable_sql_ha" {
  type    = bool
  default = false
}

variable "deletion_protection" {
  type    = bool
  default = true
}

variable "scheduling_api_sa_email" {
  type = string
}

variable "conversation_gateway_sa_email" {
  type = string
}

variable "db_migrate_sa_email" {
  type = string
}

locals {
  scheduling_api_db_user       = trimsuffix(var.scheduling_api_sa_email, ".gserviceaccount.com")
  conversation_gateway_db_user = trimsuffix(var.conversation_gateway_sa_email, ".gserviceaccount.com")
  db_migrate_db_user           = trimsuffix(var.db_migrate_sa_email, ".gserviceaccount.com")
}

resource "google_sql_database_instance" "riverbend" {
  project             = var.project_id
  name                = "riverbend-sql"
  region              = var.gcp_region
  database_version    = "POSTGRES_17"
  deletion_protection = var.deletion_protection

  settings {
    edition           = "ENTERPRISE"
    tier              = var.enable_sql_ha ? "db-custom-1-3840" : "db-g1-small"
    availability_type = var.enable_sql_ha ? "REGIONAL" : "ZONAL"
    disk_type         = "PD_SSD"
    disk_size         = 10
    disk_autoresize   = true

    ip_configuration {
      ipv4_enabled                                  = false
      private_network                               = var.network_self_link
      ssl_mode                                      = "ENCRYPTED_ONLY"
      enable_private_path_for_google_cloud_services = true
    }

    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
      start_time                     = "09:00" # 02:00/03:00 America/Denver
      transaction_log_retention_days = 7

      backup_retention_settings {
        retained_backups = 7
        retention_unit   = "COUNT"
      }
    }

    maintenance_window {
      day          = 7 # Sunday (clinic closed)
      hour         = 10
      update_track = "stable"
    }

    # IAM auth + CIS/HIPAA audit logging (log_min_duration_statement=-1 prevents PII in SQL logs)
    database_flags {
      name  = "cloudsql.iam_authentication"
      value = "on"
    }
    database_flags {
      name  = "log_checkpoints"
      value = "on"
    }
    database_flags {
      name  = "log_connections"
      value = "on"
    }
    database_flags {
      name  = "log_disconnections"
      value = "on"
    }
    database_flags {
      name  = "log_lock_waits"
      value = "on"
    }
    database_flags {
      name  = "log_temp_files"
      value = "0"
    }
    database_flags {
      name  = "log_min_duration_statement"
      value = "-1"
    }
    database_flags {
      name  = "log_min_messages"
      value = "warning"
    }
  }

  lifecycle {
    precondition {
      condition     = length(var.private_vpc_connection_id) > 0
      error_message = "Private Services Access VPC peering must exist before creating private-IP Cloud SQL."
    }
  }
}

resource "google_sql_database" "scheduling" {
  project  = var.project_id
  instance = google_sql_database_instance.riverbend.name
  name     = "scheduling"
}

resource "google_sql_database" "agent_sessions" {
  project  = var.project_id
  instance = google_sql_database_instance.riverbend.name
  name     = "agent_sessions"
}

# Dedicated migration IAM user assigned cloudsqlsuperuser declaratively via Terraform
# (hashicorp/google >= 7.36 database_roles) so a fresh apply can CREATE EXTENSION btree_gist,
# own schema tables, and REVOKE UPDATE/DELETE/TRUNCATE on appointment_events from the
# runtime scheduling-api IAM role. Runtime IAM users intentionally receive no database_roles.
resource "google_sql_user" "db_migrate" {
  project        = var.project_id
  instance       = google_sql_database_instance.riverbend.name
  name           = local.db_migrate_db_user
  type           = "CLOUD_IAM_SERVICE_ACCOUNT"
  database_roles = ["cloudsqlsuperuser"]
}

resource "google_sql_user" "scheduling_api" {
  project  = var.project_id
  instance = google_sql_database_instance.riverbend.name
  name     = local.scheduling_api_db_user
  type     = "CLOUD_IAM_SERVICE_ACCOUNT"
}

resource "google_sql_user" "conversation_gateway" {
  project  = var.project_id
  instance = google_sql_database_instance.riverbend.name
  name     = local.conversation_gateway_db_user
  type     = "CLOUD_IAM_SERVICE_ACCOUNT"
}

output "instance_name" {
  value = google_sql_database_instance.riverbend.name
}

output "connection_name" {
  value = google_sql_database_instance.riverbend.connection_name
}

output "private_ip_address" {
  value = google_sql_database_instance.riverbend.private_ip_address
}

output "scheduling_db_name" {
  value = google_sql_database.scheduling.name
}

output "session_db_name" {
  value = google_sql_database.agent_sessions.name
}

output "scheduling_api_db_user" {
  value = local.scheduling_api_db_user
}

output "conversation_gateway_db_user" {
  value = local.conversation_gateway_db_user
}

output "db_migrate_db_user" {
  value = local.db_migrate_db_user
}
