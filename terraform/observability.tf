# Cloud Logging log-based metrics, Cloud Monitoring alert policies, and AgentOps dashboard

resource "google_monitoring_notification_channel" "alert_email" {
  count        = var.alert_notification_email != "" ? 1 : 0
  project      = var.project_id
  display_name = "Book Studio AgentOps Alerts Email"
  type         = "email"
  labels = {
    email_address = var.alert_notification_email
  }

  depends_on = [google_project_service.enabled_apis]
}

locals {
  notification_channels = var.alert_notification_email != "" ? [
    google_monitoring_notification_channel.alert_email[0].name
  ] : []
}

resource "google_logging_metric" "tool_errors" {
  project     = var.project_id
  name        = "book_studio_tool_errors"
  description = "Counts non-synthetic ADK agent tool executions returning an error outcome."
  filter      = "resource.type=\"cloud_run_revision\" AND (resource.labels.service_name=\"${var.service_name}\" OR resource.labels.service_name=\"${var.service_name}-worker\") AND jsonPayload.event_type=\"tool_outcome\" AND jsonPayload.metadata.outcome_status=\"error\" AND NOT jsonPayload.metadata.synthetic=true"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.enabled_apis]
}

resource "google_logging_metric" "runtime_errors" {
  project     = var.project_id
  name        = "book_studio_runtime_errors"
  description = "Counts production failures, ADK loop errors, LLM/TTS fallbacks, and Cloud DLP errors."
  filter      = "resource.type=\"cloud_run_revision\" AND (resource.labels.service_name=\"${var.service_name}\" OR resource.labels.service_name=\"${var.service_name}-worker\") AND (jsonPayload.event_type=\"vertex_agent_loop_error\" OR jsonPayload.event_type=\"production_failed\" OR jsonPayload.event_type=\"llm_fallback\" OR jsonPayload.event_type=\"tts_fallback\" OR jsonPayload.event_type=\"dlp_error\") AND NOT jsonPayload.metadata.synthetic=true"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.enabled_apis]
}

resource "google_logging_metric" "guardrail_blocks" {
  project     = var.project_id
  name        = "book_studio_guardrail_blocks"
  description = "Counts non-synthetic prompt-injection or policy guardrail blocks."
  filter      = "resource.type=\"cloud_run_revision\" AND (resource.labels.service_name=\"${var.service_name}\" OR resource.labels.service_name=\"${var.service_name}-worker\") AND jsonPayload.event_type=\"guardrail_blocked\" AND NOT jsonPayload.metadata.synthetic=true"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.enabled_apis]
}

resource "google_logging_metric" "pii_redactions" {
  project     = var.project_id
  name        = "book_studio_pii_redactions"
  description = "Counts non-synthetic sensitive PII or credential redactions."
  filter      = "resource.type=\"cloud_run_revision\" AND (resource.labels.service_name=\"${var.service_name}\" OR resource.labels.service_name=\"${var.service_name}-worker\") AND jsonPayload.pii_redacted_count>0 AND NOT jsonPayload.metadata.synthetic=true"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.enabled_apis]
}

resource "google_logging_metric" "agent_latency_ms" {
  project         = var.project_id
  name            = "book_studio_latency_ms"
  description     = "Distribution of interactive chat_turn and tool_outcome latency in milliseconds."
  filter          = "resource.type=\"cloud_run_revision\" AND (resource.labels.service_name=\"${var.service_name}\" OR resource.labels.service_name=\"${var.service_name}-worker\") AND (jsonPayload.event_type=\"chat_turn\" OR jsonPayload.event_type=\"tool_outcome\") AND jsonPayload.latency_ms>0 AND NOT jsonPayload.metadata.synthetic=true"
  value_extractor = "EXTRACT(jsonPayload.latency_ms)"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "ms"
  }

  bucket_options {
    exponential_buckets {
      num_finite_buckets = 16
      growth_factor      = 2
      scale              = 10
    }
  }

  depends_on = [google_project_service.enabled_apis]
}

resource "google_monitoring_alert_policy" "high_tool_errors" {
  project               = var.project_id
  display_name          = "Book Studio ADK - High Tool Error Count"
  combiner              = "OR"
  notification_channels = local.notification_channels

  conditions {
    display_name = "More than 5 tool errors in 5 minutes"
    condition_threshold {
      filter          = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.tool_errors.name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 5
      duration        = "60s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  depends_on = [google_logging_metric.tool_errors]
}

resource "google_monitoring_alert_policy" "runtime_errors_alert" {
  project               = var.project_id
  display_name          = "Book Studio ADK - Runtime Dependency / Production Errors"
  combiner              = "OR"
  notification_channels = local.notification_channels

  conditions {
    display_name = "Any production, ADK loop, LLM/TTS fallback, or DLP error"
    condition_threshold {
      filter          = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.runtime_errors.name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "60s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  depends_on = [google_logging_metric.runtime_errors]
}

resource "google_monitoring_alert_policy" "guardrail_blocks_alert" {
  project               = var.project_id
  display_name          = "Book Studio ADK - Security Guardrail Triggered"
  combiner              = "OR"
  notification_channels = local.notification_channels

  conditions {
    display_name = "Non-synthetic prompt-injection or policy violation blocked"
    condition_threshold {
      filter          = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.guardrail_blocks.name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  depends_on = [google_logging_metric.guardrail_blocks]
}

resource "google_monitoring_alert_policy" "latency_sla_alert" {
  project               = var.project_id
  display_name          = "Book Studio ADK - Interactive P95 Latency SLA Breach"
  combiner              = "OR"
  notification_channels = local.notification_channels

  conditions {
    display_name = "Interactive chat/tool P95 latency exceeds SLA threshold"
    condition_threshold {
      filter          = "resource.type=\"cloud_run_revision\" AND metric.type=\"logging.googleapis.com/user/${google_logging_metric.agent_latency_ms.name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = var.alert_latency_ms_threshold
      duration        = "60s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_PERCENTILE_95"
      }
    }
  }

  depends_on = [google_logging_metric.agent_latency_ms]
}

resource "google_monitoring_dashboard" "agentops_dashboard" {
  project = var.project_id
  dashboard_json = jsonencode({
    displayName = "Book & Audiobook ADK Studio - AgentOps"
    gridLayout = {
      columns = 2
      widgets = [
        {
          title = "Tool Error Count"
          xyChart = {
            dataSets = [{
              timeSeriesQuery = {
                timeSeriesFilter = {
                  filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.tool_errors.name}\""
                  aggregation = {
                    alignmentPeriod  = "300s"
                    perSeriesAligner = "ALIGN_SUM"
                  }
                }
              }
            }]
          }
        },
        {
          title = "Runtime Dependency Errors"
          xyChart = {
            dataSets = [{
              timeSeriesQuery = {
                timeSeriesFilter = {
                  filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.runtime_errors.name}\""
                  aggregation = {
                    alignmentPeriod  = "300s"
                    perSeriesAligner = "ALIGN_SUM"
                  }
                }
              }
            }]
          }
        },
        {
          title = "Guardrail Policy Blocks"
          xyChart = {
            dataSets = [{
              timeSeriesQuery = {
                timeSeriesFilter = {
                  filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.guardrail_blocks.name}\""
                  aggregation = {
                    alignmentPeriod  = "300s"
                    perSeriesAligner = "ALIGN_SUM"
                  }
                }
              }
            }]
          }
        },
        {
          title = "PII & Secret Redactions"
          xyChart = {
            dataSets = [{
              timeSeriesQuery = {
                timeSeriesFilter = {
                  filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.pii_redactions.name}\""
                  aggregation = {
                    alignmentPeriod  = "300s"
                    perSeriesAligner = "ALIGN_SUM"
                  }
                }
              }
            }]
          }
        },
        {
          title = "Interactive Chat & Tool P95 Latency (ms)"
          xyChart = {
            dataSets = [{
              timeSeriesQuery = {
                timeSeriesFilter = {
                  filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.agent_latency_ms.name}\""
                  aggregation = {
                    alignmentPeriod  = "300s"
                    perSeriesAligner = "ALIGN_PERCENTILE_95"
                  }
                }
              }
            }]
          }
        }
      ]
    }
  })

  depends_on = [
    google_logging_metric.tool_errors,
    google_logging_metric.runtime_errors,
    google_logging_metric.guardrail_blocks,
    google_logging_metric.pii_redactions,
    google_logging_metric.agent_latency_ms,
  ]
}
