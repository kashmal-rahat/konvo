# Observability, Audit Logging, Burn-Rate SLOs, Operational Alerts & Cost Guardrails.

variable "project_id" {
  type = string
}

variable "project_number" {
  type = string
}

variable "gcp_region" {
  type = string
}

variable "enable_sql_ha" {
  type = bool
}

variable "scheduling_api_service_name" {
  type = string
}

variable "conversation_gateway_service_name" {
  type = string
}

variable "sql_instance_name" {
  type = string
}

variable "billing_account_id" {
  type    = string
  default = ""
}

variable "monthly_budget_amount" {
  type    = number
  default = 50
}

variable "alert_email" {
  type = string
}

locals {
  # Parameterized SLO targets (PLAN §8 / M10):
  # v1 demo (enable_sql_ha=false): 99.0% API / 99.0% turn
  # production HA (enable_sql_ha=true): 99.9% API / 99.5% turn
  api_availability_goal  = var.enable_sql_ha ? 0.999 : 0.99
  turn_availability_goal = var.enable_sql_ha ? 0.995 : 0.99
  notification_channels  = [google_monitoring_notification_channel.email.name]
}

# --- HIPAA Data Access Audit Logs (Cloud SQL & Secret Manager) ---

resource "google_project_iam_audit_config" "data_access_audit" {
  for_each = toset([
    "cloudsql.googleapis.com",
    "secretmanager.googleapis.com",
  ])

  project = var.project_id
  service = each.value

  audit_log_config {
    log_type = "ADMIN_READ"
  }
  audit_log_config {
    log_type = "DATA_READ"
  }
  audit_log_config {
    log_type = "DATA_WRITE"
  }
}

# --- Required Email Notification Channel ---

resource "google_monitoring_notification_channel" "email" {
  project      = var.project_id
  display_name = "Riverbend Operations Email"
  type         = "email"

  labels = {
    email_address = var.alert_email
  }
}

# --- Gateway Turn-Level Log-Based Metrics (TTFT Distribution & Turn Outcomes) ---

resource "google_logging_metric" "gateway_ttft_ms" {
  project         = var.project_id
  name            = "riverbend_gateway_ttft_ms"
  description     = "Distribution of conversation-gateway time to first streamed model text token (ms) from typed_text chat_turn_first_token logs."
  filter          = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.conversation_gateway_service_name}\" AND jsonPayload.event=\"chat_turn_first_token\" AND jsonPayload.turn_mode=\"typed_text\" AND jsonPayload.ttft_ms>=0"
  value_extractor = "EXTRACT(jsonPayload.ttft_ms)"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "ms"
  }

  bucket_options {
    explicit_buckets {
      bounds = [250, 500, 1000, 1500, 2000, 2500, 3000, 4000, 6000, 8000, 12000, 16000, 24000, 30000]
    }
  }
}

resource "google_logging_metric" "gateway_turn_outcomes" {
  project     = var.project_id
  name        = "riverbend_gateway_turn_outcomes"
  description = "Count of conversation-gateway chat turn outcomes labeled by result (ok|timeout|error|cancelled|session_expired)."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.conversation_gateway_service_name}\" AND jsonPayload.event=\"chat_turn_outcome\""

  label_extractors = {
    result = "EXTRACT(jsonPayload.result)"
  }

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"

    labels {
      key         = "result"
      value_type  = "STRING"
      description = "Turn outcome classification: ok, timeout, error, cancelled, or session_expired."
    }
  }
}

# --- Custom Monitoring Services & Burn-Rate SLOs ---

resource "google_monitoring_custom_service" "scheduling_api" {
  project      = var.project_id
  service_id   = "riverbend-scheduling-api"
  display_name = "Riverbend Scheduling API"
}

resource "google_monitoring_custom_service" "conversation_gateway" {
  project      = var.project_id
  service_id   = "riverbend-conversation-gateway"
  display_name = "Riverbend Conversation Gateway"
}

resource "google_monitoring_slo" "api_availability" {
  project             = var.project_id
  service             = google_monitoring_custom_service.scheduling_api.service_id
  slo_id              = "scheduling-api-availability"
  display_name        = "Scheduling API Availability (${local.api_availability_goal * 100}%)"
  goal                = local.api_availability_goal
  rolling_period_days = 30

  request_based_sli {
    good_total_ratio {
      bad_service_filter   = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.scheduling_api_service_name}\" AND metric.type=\"run.googleapis.com/request_count\" AND metric.labels.response_code_class=\"5xx\""
      total_service_filter = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.scheduling_api_service_name}\" AND metric.type=\"run.googleapis.com/request_count\""
    }
  }
}

resource "google_monitoring_slo" "api_latency_p95" {
  project             = var.project_id
  service             = google_monitoring_custom_service.scheduling_api.service_id
  slo_id              = "scheduling-api-latency-p95"
  display_name        = "Scheduling API Latency (p95 < 300ms)"
  goal                = 0.95
  rolling_period_days = 30

  request_based_sli {
    distribution_cut {
      distribution_filter = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.scheduling_api_service_name}\" AND metric.type=\"run.googleapis.com/request_latencies\""
      range {
        min = 0
        max = 300
      }
    }
  }
}

resource "google_monitoring_slo" "gateway_turn_success" {
  project             = var.project_id
  service             = google_monitoring_custom_service.conversation_gateway.service_id
  slo_id              = "gateway-turn-success"
  display_name        = "Conversation Gateway Turn Success (${local.turn_availability_goal * 100}%)"
  goal                = local.turn_availability_goal
  rolling_period_days = 30

  request_based_sli {
    good_total_ratio {
      good_service_filter  = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.gateway_turn_outcomes.name}\" AND metric.labels.result=\"ok\""
      total_service_filter = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.gateway_turn_outcomes.name}\" AND metric.labels.result!=\"cancelled\" AND metric.labels.result!=\"session_expired\""
    }
  }
}

resource "google_monitoring_slo" "gateway_ttft_p95" {
  project             = var.project_id
  service             = google_monitoring_custom_service.conversation_gateway.service_id
  slo_id              = "gateway-ttft-p95"
  display_name        = "Conversation Gateway Time to First Token (p95 < 2500ms)"
  goal                = 0.95
  rolling_period_days = 30

  request_based_sli {
    distribution_cut {
      distribution_filter = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.gateway_ttft_ms.name}\""
      range {
        min = 0
        max = 2500
      }
    }
  }
}

# --- Multi-Window, Multi-Burn-Rate SLO Alert Policies ---
# Each SLO gets three AND-combined window pairs (fast / medium / slow burn):
#   - Fast burn:   14.4x over 1h (3600s) confirmed by 5m (300s)
#   - Medium burn: 6.0x  over 6h (21600s) confirmed by 30m (1800s)
#   - Slow burn:   1.0x  over 24h (86400s — Cloud Monitoring max lookback for select_slo_burn_rate;
#                  3d/259200s exceeds GCP's 24h API limit) confirmed by 6h (21600s)

locals {
  slo_targets = {
    api_availability = {
      label = "Scheduling API Availability"
      name  = google_monitoring_slo.api_availability.name
    }
    api_latency_p95 = {
      label = "Scheduling API Latency (p95 < 300ms)"
      name  = google_monitoring_slo.api_latency_p95.name
    }
    gateway_turn_success = {
      label = "Gateway Turn Success"
      name  = google_monitoring_slo.gateway_turn_success.name
    }
    gateway_ttft_p95 = {
      label = "Gateway TTFT (p95 < 2500ms)"
      name  = google_monitoring_slo.gateway_ttft_p95.name
    }
  }

  burn_rate_tiers = {
    fast = {
      label        = "Fast Burn (14.4x / 1h + 5m)"
      severity     = "CRITICAL"
      threshold    = 14.4
      long_window  = "3600s"
      short_window = "300s"
      long_desc    = "1h"
      short_desc   = "5m"
    }
    medium = {
      label        = "Medium Burn (6x / 6h + 30m)"
      severity     = "ERROR"
      threshold    = 6.0
      long_window  = "21600s"
      short_window = "1800s"
      long_desc    = "6h"
      short_desc   = "30m"
    }
    slow = {
      label        = "Slow Burn (1x / 24h + 6h)"
      severity     = "WARNING"
      threshold    = 1.0
      long_window  = "86400s"
      short_window = "21600s"
      long_desc    = "24h"
      short_desc   = "6h"
    }
  }

  slo_burn_alerts = merge([
    for slo_key, slo in local.slo_targets : {
      for tier_key, tier in local.burn_rate_tiers :
      "${slo_key}_${tier_key}" => {
        slo_label    = slo.label
        slo_name     = slo.name
        tier_label   = tier.label
        severity     = tier.severity
        threshold    = tier.threshold
        long_window  = tier.long_window
        short_window = tier.short_window
        long_desc    = tier.long_desc
        short_desc   = tier.short_desc
      }
    }
  ]...)
}

resource "google_monitoring_alert_policy" "slo_burn_rate" {
  for_each = local.slo_burn_alerts

  project               = var.project_id
  display_name          = "Riverbend SLO — ${each.value.slo_label} — ${each.value.tier_label}"
  combiner              = "AND"
  severity              = each.value.severity
  notification_channels = local.notification_channels

  conditions {
    display_name = "Long window (> ${each.value.threshold}x over ${each.value.long_desc})"
    condition_threshold {
      filter          = "select_slo_burn_rate(\"${each.value.slo_name}\", \"${each.value.long_window}\")"
      comparison      = "COMPARISON_GT"
      threshold_value = each.value.threshold
      duration        = "0s"
      trigger {
        count = 1
      }
    }
  }

  conditions {
    display_name = "Confirming window (> ${each.value.threshold}x over ${each.value.short_desc})"
    condition_threshold {
      filter          = "select_slo_burn_rate(\"${each.value.slo_name}\", \"${each.value.short_window}\")"
      comparison      = "COMPARISON_GT"
      threshold_value = each.value.threshold
      duration        = "0s"
      trigger {
        count = 1
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "${each.value.slo_label} error budget burn rate exceeded ${each.value.threshold}x across both ${each.value.long_desc} and ${each.value.short_desc} windows."
  }
}

# --- Operational Log-Based Metrics & Alerts ---

resource "google_logging_metric" "handoff_requests" {
  project     = var.project_id
  name        = "riverbend_handoff_requests"
  description = "Count of staff handoff requests recorded by scheduling-api."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.scheduling_api_service_name}\" AND jsonPayload.event=\"http_request\" AND jsonPayload.http_route=\"/v1/handoffs\" AND jsonPayload.status_code=201"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_logging_metric" "emergency_short_circuits" {
  project     = var.project_id
  name        = "riverbend_emergency_short_circuits"
  description = "Count of 911/988 emergency short-circuits triggered in before_agent_callback."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.conversation_gateway_service_name}\" AND jsonPayload.event=\"agent_emergency_short_circuit\""

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_logging_metric" "circuit_breaker_open" {
  project     = var.project_id
  name        = "riverbend_model_circuit_breaker_open"
  description = "Count of per-instance text-chat model circuit breaker transitions to OPEN (excludes voice, which opens more readily per T7)."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.conversation_gateway_service_name}\" AND jsonPayload.event=\"model_circuit_breaker_transition\" AND jsonPayload.to_state=\"open\" AND jsonPayload.channel=\"web\""

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

# --- Part 2 Voice Log-Based Metrics & Error-Rate Alert (V6 §2) ---

resource "google_logging_metric" "voice_call_ended" {
  project     = var.project_id
  name        = "riverbend_voice_call_ended"
  description = "Count of pipeline voice_call_ended events labeled by end reason."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.conversation_gateway_service_name}\" AND jsonPayload.event=\"voice_call_ended\""

  label_extractors = {
    reason = "EXTRACT(jsonPayload.reason)"
  }

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"

    labels {
      key         = "reason"
      value_type  = "STRING"
      description = "Pipeline EndReason value for the completed voice call."
    }
  }
}

resource "google_logging_metric" "voice_call_result" {
  project     = var.project_id
  name        = "riverbend_voice_call_result"
  description = "Count of gateway voice_call_result events labeled by result (ok|disconnected|slow_client|error)."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.conversation_gateway_service_name}\" AND jsonPayload.event=\"voice_call_result\""

  label_extractors = {
    result = "EXTRACT(jsonPayload.result)"
  }

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"

    labels {
      key         = "result"
      value_type  = "STRING"
      description = "Gateway call result classification: ok, disconnected, slow_client, or error."
    }
  }
}

resource "google_logging_metric" "voice_turn_latency" {
  project         = var.project_id
  name            = "riverbend_voice_turn_latency_ms"
  description     = "Distribution of server-side voice turn latency (ms from STT final to first audio) from voice_turn_latency logs."
  filter          = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.conversation_gateway_service_name}\" AND jsonPayload.event=\"voice_turn_latency\" AND jsonPayload.first_audio_ms>=0"
  value_extractor = "EXTRACT(jsonPayload.first_audio_ms)"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "ms"
  }

  bucket_options {
    explicit_buckets {
      bounds = [250, 500, 1000, 1500, 2000, 2500, 3000, 4000, 6000, 8000, 12000, 16000]
    }
  }
}

resource "google_logging_metric" "voice_client_latency" {
  project         = var.project_id
  name            = "riverbend_voice_client_latency_ms"
  description     = "Distribution of browser-measured voice turn latency (ms from end of caller speech to first audio) from voice_client_latency logs."
  filter          = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.conversation_gateway_service_name}\" AND jsonPayload.event=\"voice_client_latency\" AND jsonPayload.ms>=0"
  value_extractor = "EXTRACT(jsonPayload.ms)"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "ms"
  }

  bucket_options {
    explicit_buckets {
      bounds = [250, 500, 1000, 1500, 2000, 2500, 3000, 4000, 6000, 8000, 12000, 16000]
    }
  }
}

resource "google_logging_metric" "verification_lockouts" {
  project     = var.project_id
  name        = "riverbend_verification_lockouts"
  description = "Count of 429 verification_locked responses on POST /v1/appointments:search."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.scheduling_api_service_name}\" AND jsonPayload.event=\"http_request\" AND jsonPayload.http_route=\"/v1/appointments:search\" AND jsonPayload.status_code=429"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_logging_metric" "access_code_failures" {
  project     = var.project_id
  name        = "riverbend_access_code_failures"
  description = "Count of invalid or locked shared chat access-code attempts."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.conversation_gateway_service_name}\" AND jsonPayload.event=\"chat_access_code_attempt\" AND (jsonPayload.result=\"invalid\" OR jsonPayload.result=\"locked\")"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "handoff_spike" {
  project               = var.project_id
  display_name          = "Riverbend Alert — Staff Handoff Spike"
  combiner              = "OR"
  notification_channels = local.notification_channels

  conditions {
    display_name = "More than 10 handoffs in 15 minutes"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.handoff_requests.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 10
      duration        = "0s"
      aggregations {
        alignment_period     = "900s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
}

resource "google_monitoring_alert_policy" "emergency_short_circuit_info" {
  project               = var.project_id
  display_name          = "Riverbend Info — Emergency Short-Circuit Triggered"
  combiner              = "OR"
  severity              = "WARNING"
  notification_channels = local.notification_channels

  conditions {
    display_name = "Any 911/988 emergency short-circuit event (informational)"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.emergency_short_circuits.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "Informational alert (non-paging): an emergency 911/988 short-circuit fired in conversation-gateway."
  }
}

resource "google_monitoring_alert_policy" "circuit_breaker_open" {
  project               = var.project_id
  display_name          = "Riverbend Alert — Model Circuit Breaker Open (Text)"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = local.notification_channels

  conditions {
    display_name = "Primary text model circuit breaker opened more than 5 times in 30 minutes"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.circuit_breaker_open.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 5
      duration        = "0s"
      aggregations {
        alignment_period     = "1800s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
}

resource "google_monitoring_alert_policy" "voice_call_error_rate" {
  project               = var.project_id
  display_name          = "Riverbend Alert — Voice Call Error Rate (> 10%)"
  combiner              = "AND"
  severity              = "ERROR"
  notification_channels = local.notification_channels

  conditions {
    display_name = "More than 10% of non-disconnected voice calls ended in error over 1 hour"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.voice_call_result.name}\" AND resource.type=\"cloud_run_revision\" AND metric.labels.result=\"error\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0.1
      duration        = "0s"

      aggregations {
        alignment_period     = "3600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      denominator_filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.voice_call_result.name}\" AND resource.type=\"cloud_run_revision\" AND metric.labels.result!=\"disconnected\""

      denominator_aggregations {
        alignment_period     = "3600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  conditions {
    display_name = "At least 5 non-disconnected voice calls completed in the hour"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.voice_call_result.name}\" AND resource.type=\"cloud_run_revision\" AND metric.labels.result!=\"disconnected\""
      comparison      = "COMPARISON_GT"
      threshold_value = 4
      duration        = "0s"

      aggregations {
        alignment_period     = "3600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "Over 10% of non-disconnected voice calls in the past hour (with at least 5 calls) ended with result=error. Deploy shutdowns and client disconnects (result=disconnected) are excluded."
  }
}

resource "google_monitoring_alert_policy" "verification_lockout_spike" {
  project               = var.project_id
  display_name          = "Riverbend Alert — Verification Lockout Spike"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = local.notification_channels

  conditions {
    display_name = "More than 5 verification lockouts in 15 minutes"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.verification_lockouts.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 5
      duration        = "0s"
      aggregations {
        alignment_period     = "900s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
}

resource "google_monitoring_alert_policy" "access_code_failure_spike" {
  project               = var.project_id
  display_name          = "Riverbend Alert — Shared Chat Access Code Failure Spike"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = local.notification_channels

  conditions {
    display_name = "More than 10 failed/locked access code attempts in 15 minutes"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.access_code_failures.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 10
      duration        = "0s"
      aggregations {
        alignment_period     = "900s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
}

resource "google_monitoring_alert_policy" "service_account_key_created" {
  project               = var.project_id
  display_name          = "Riverbend Security Alert — Service Account Key Created (ADR-010)"
  combiner              = "OR"
  severity              = "CRITICAL"
  notification_channels = local.notification_channels

  conditions {
    display_name = "Any CreateServiceAccountKey IAM audit log entry"
    condition_matched_log {
      filter = "protoPayload.serviceName=\"iam.googleapis.com\" AND protoPayload.methodName=\"google.iam.admin.v1.CreateServiceAccountKey\""
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "CRITICAL (ADR-010): A service account key was created in the project. Riverbend uses keyless WIF and attached service accounts only. Revoke immediately unless authorized."
  }
}

# --- Operations Dashboard ---

resource "google_monitoring_dashboard" "riverbend_ops" {
  project = var.project_id
  dashboard_json = jsonencode({
    displayName = "Riverbend Scheduling Assistant — Operations & Safety"
    mosaicLayout = {
      columns = 12
      tiles = [
        {
          width  = 6
          height = 4
          widget = {
            title = "Cloud Run Request Count by Response Class"
            xyChart = {
              dataSets = [{
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = "resource.type=\"cloud_run_revision\" AND metric.type=\"run.googleapis.com/request_count\""
                    aggregation = {
                      alignmentPeriod    = "60s"
                      perSeriesAligner   = "ALIGN_RATE"
                      crossSeriesReducer = "REDUCE_SUM"
                      groupByFields      = ["resource.label.service_name", "metric.label.response_code_class"]
                    }
                  }
                }
                plotType   = "LINE"
                targetAxis = "Y1"
              }]
            }
          }
        },
        {
          xPos   = 6
          width  = 6
          height = 4
          widget = {
            title = "Cloud Run HTTP Request Latency (p95, excl. WebSockets)"
            xyChart = {
              dataSets = [{
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = "resource.type=\"cloud_run_revision\" AND metric.type=\"run.googleapis.com/request_latencies\" AND metric.labels.response_code_class!=\"1xx\""
                    aggregation = {
                      alignmentPeriod    = "60s"
                      perSeriesAligner   = "ALIGN_DELTA"
                      crossSeriesReducer = "REDUCE_PERCENTILE_95"
                      groupByFields      = ["resource.label.service_name"]
                    }
                  }
                }
                plotType   = "LINE"
                targetAxis = "Y1"
              }]
            }
          }
        },
        {
          yPos   = 4
          width  = 6
          height = 4
          widget = {
            title = "Cloud SQL CPU Utilization"
            xyChart = {
              dataSets = [{
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = "resource.type=\"cloudsql_database\" AND metric.type=\"cloudsql.googleapis.com/database/cpu/utilization\""
                    aggregation = {
                      alignmentPeriod  = "60s"
                      perSeriesAligner = "ALIGN_MEAN"
                    }
                  }
                }
                plotType   = "LINE"
                targetAxis = "Y1"
              }]
            }
          }
        },
        {
          xPos   = 6
          yPos   = 4
          width  = 6
          height = 4
          widget = {
            title = "Safety & Access-Code Operational Events"
            xyChart = {
              dataSets = [
                {
                  timeSeriesQuery = {
                    timeSeriesFilter = {
                      filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.access_code_failures.name}\""
                      aggregation = {
                        alignmentPeriod    = "300s"
                        perSeriesAligner   = "ALIGN_SUM"
                        crossSeriesReducer = "REDUCE_SUM"
                      }
                    }
                  }
                  plotType   = "LINE"
                  targetAxis = "Y1"
                },
                {
                  timeSeriesQuery = {
                    timeSeriesFilter = {
                      filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.verification_lockouts.name}\""
                      aggregation = {
                        alignmentPeriod    = "300s"
                        perSeriesAligner   = "ALIGN_SUM"
                        crossSeriesReducer = "REDUCE_SUM"
                      }
                    }
                  }
                  plotType   = "LINE"
                  targetAxis = "Y1"
                },
                {
                  timeSeriesQuery = {
                    timeSeriesFilter = {
                      filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.handoff_requests.name}\""
                      aggregation = {
                        alignmentPeriod    = "300s"
                        perSeriesAligner   = "ALIGN_SUM"
                        crossSeriesReducer = "REDUCE_SUM"
                      }
                    }
                  }
                  plotType   = "LINE"
                  targetAxis = "Y1"
                }
              ]
            }
          }
        },
        {
          xPos   = 0
          yPos   = 8
          width  = 6
          height = 4
          widget = {
            title = "Voice Call End Reasons"
            xyChart = {
              dataSets = [{
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.voice_call_ended.name}\""
                    aggregation = {
                      alignmentPeriod    = "300s"
                      perSeriesAligner   = "ALIGN_SUM"
                      crossSeriesReducer = "REDUCE_SUM"
                      groupByFields      = ["metric.label.reason"]
                    }
                  }
                }
                plotType   = "LINE"
                targetAxis = "Y1"
              }]
            }
          }
        },
        {
          xPos   = 6
          yPos   = 8
          width  = 6
          height = 4
          widget = {
            title = "Voice Turn Latency (p95 — Server & Browser)"
            xyChart = {
              dataSets = [
                {
                  timeSeriesQuery = {
                    timeSeriesFilter = {
                      filter = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.voice_turn_latency.name}\""
                      aggregation = {
                        alignmentPeriod    = "300s"
                        perSeriesAligner   = "ALIGN_DELTA"
                        crossSeriesReducer = "REDUCE_PERCENTILE_95"
                      }
                    }
                  }
                  plotType       = "LINE"
                  targetAxis     = "Y1"
                  legendTemplate = "Server (STT final -> first audio)"
                },
                {
                  timeSeriesQuery = {
                    timeSeriesFilter = {
                      filter = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.voice_client_latency.name}\""
                      aggregation = {
                        alignmentPeriod    = "300s"
                        perSeriesAligner   = "ALIGN_DELTA"
                        crossSeriesReducer = "REDUCE_PERCENTILE_95"
                      }
                    }
                  }
                  plotType       = "LINE"
                  targetAxis     = "Y1"
                  legendTemplate = "Browser (end of speech -> first audio)"
                }
              ]
            }
          }
        }
      ]
    }
  })
}

# --- Always-On Cost Guardrail: Monthly Billing Budget Alert ---

resource "google_billing_budget" "project_monthly" {
  count           = var.billing_account_id != "" ? 1 : 0
  billing_account = var.billing_account_id
  display_name    = "Riverbend Monthly Cost Guardrail"

  budget_filter {
    projects               = ["projects/${var.project_number}"]
    credit_types_treatment = "INCLUDE_ALL_CREDITS"
  }

  amount {
    specified_amount {
      currency_code = "USD"
      units         = tostring(var.monthly_budget_amount)
    }
  }

  threshold_rules {
    threshold_percent = 0.5
    spend_basis       = "CURRENT_SPEND"
  }

  threshold_rules {
    threshold_percent = 0.8
    spend_basis       = "CURRENT_SPEND"
  }

  threshold_rules {
    threshold_percent = 1.0
    spend_basis       = "FORECASTED_SPEND"
  }

  dynamic "all_updates_rule" {
    for_each = length(local.notification_channels) > 0 ? [1] : []
    content {
      monitoring_notification_channels = local.notification_channels
      disable_default_iam_recipients   = false
    }
  }
}

output "dashboard_id" {
  value = google_monitoring_dashboard.riverbend_ops.id
}

output "api_availability_slo_name" {
  value = google_monitoring_slo.api_availability.name
}

output "gateway_turn_slo_name" {
  value = google_monitoring_slo.gateway_turn_success.name
}

