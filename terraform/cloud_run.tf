# Dedicated IAM-only worker service for Cloud Tasks per-chapter execution.
# Never grants allUsers invoker; bypasses ALB/IAP ingress constraints cleanly.
resource "google_cloud_run_v2_service" "chapter_worker" {
  project  = var.project_id
  name     = "${var.service_name}-worker"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.studio_runtime.email
    timeout         = "300s"

    scaling {
      min_instance_count = 0
      max_instance_count = 10
    }

    containers {
      image = var.container_image

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "2"
          memory = "2Gi"
        }
      }

      env {
        name  = "APP_ENV"
        value = "gcp"
      }
      env {
        name  = "SERVICE_ROLE"
        value = "worker"
      }
      env {
        name  = "OFFLINE_DEMO"
        value = "false"
      }
      env {
        name  = "ALLOW_UNAUTHENTICATED_DEMO"
        value = "false"
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.gemini_api_location
      }
      env {
        name  = "GEMINI_API_LOCATION"
        value = var.gemini_api_location
      }
      env {
        name  = "GEMINI_THINKING_LEVEL_DRAFTING"
        value = var.gemini_thinking_level_drafting
      }
      env {
        name  = "GEMINI_MAX_OUTPUT_TOKENS"
        value = tostring(var.gemini_max_output_tokens)
      }
      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "TRUE"
      }
      env {
        name  = "GCS_ARTIFACTS_BUCKET"
        value = google_storage_bucket.artifacts.name
      }
      env {
        name  = "FIRESTORE_DATABASE"
        value = google_firestore_database.state.name
      }
      env {
        name  = "CLOUD_TASKS_SERVICE_ACCOUNT"
        value = google_service_account.studio_runtime.email
      }
      env {
        name  = "ENABLE_CLOUD_DLP"
        value = var.enable_cloud_dlp ? "true" : "false"
      }
      env {
        name  = "ENABLE_CLOUD_TRACE"
        value = "true"
      }
      env {
        name  = "ALERT_LATENCY_MS_THRESHOLD"
        value = tostring(var.alert_latency_ms_threshold)
      }

      startup_probe {
        http_get {
          path = "/healthz"
        }
        initial_delay_seconds = 5
        period_seconds        = 10
        failure_threshold     = 5
      }
    }
  }

  depends_on = [
    google_project_service.enabled_apis,
    google_project_iam_member.runtime_roles,
    google_storage_bucket_iam_member.artifacts_bucket_access,
    google_service_account_iam_member.runtime_token_creator,
    google_service_account_iam_member.runtime_act_as_self,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "worker_tasks_invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.chapter_worker.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.studio_runtime.email}"
}

# Long-running Cloud Run v2 Job (up to 60 min, zero HTTP timeout) for full chunked book & audiobook builds.
resource "google_cloud_run_v2_job" "book_production" {
  project  = var.project_id
  name     = "${var.service_name}-production-job"
  location = var.region

  template {
    template {
      service_account = google_service_account.studio_runtime.email
      timeout         = "3600s"
      max_retries     = 1

      containers {
        image   = var.container_image
        command = ["python", "-m", "book_studio_agent.media.job_entrypoint"]

        resources {
          limits = {
            cpu    = "2"
            memory = "4Gi"
          }
        }

        env {
          name  = "APP_ENV"
          value = "gcp"
        }
        env {
          name  = "SERVICE_ROLE"
          value = "worker"
        }
        env {
          name  = "OFFLINE_DEMO"
          value = "false"
        }
        env {
          name  = "ALLOW_UNAUTHENTICATED_DEMO"
          value = "false"
        }
        env {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = var.project_id
        }
        env {
          name  = "GOOGLE_CLOUD_LOCATION"
          value = var.gemini_api_location
        }
        env {
          name  = "GEMINI_API_LOCATION"
          value = var.gemini_api_location
        }
        env {
          name  = "GEMINI_THINKING_LEVEL_DRAFTING"
          value = var.gemini_thinking_level_drafting
        }
        env {
          name  = "GEMINI_MAX_OUTPUT_TOKENS"
          value = tostring(var.gemini_max_output_tokens)
        }
        env {
          name  = "GOOGLE_GENAI_USE_VERTEXAI"
          value = "TRUE"
        }
        env {
          name  = "GCS_ARTIFACTS_BUCKET"
          value = google_storage_bucket.artifacts.name
        }
        env {
          name  = "FIRESTORE_DATABASE"
          value = google_firestore_database.state.name
        }
        env {
          name  = "ENABLE_CLOUD_DLP"
          value = var.enable_cloud_dlp ? "true" : "false"
        }
        env {
          name  = "ENABLE_CLOUD_TRACE"
          value = "true"
        }
      }
    }
  }

  depends_on = [
    google_project_service.enabled_apis,
    google_project_iam_member.runtime_roles,
    google_storage_bucket_iam_member.artifacts_bucket_access,
    google_service_account_iam_member.runtime_token_creator,
    google_service_account_iam_member.runtime_act_as_self,
  ]
}

resource "google_cloud_run_v2_job_iam_member" "production_job_executor" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.book_production.name
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.studio_runtime.email}"
}

resource "google_cloud_run_v2_service" "book_studio" {
  project  = var.project_id
  name     = var.service_name
  location = var.region
  ingress  = var.enable_iap_lb_ingress ? "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER" : "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.studio_runtime.email
    timeout         = "300s"

    scaling {
      min_instance_count = 0
      max_instance_count = var.web_max_instance_count
    }

    containers {
      image = var.container_image

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "2"
          memory = "2Gi"
        }
      }

      env {
        name  = "APP_ENV"
        value = "gcp"
      }
      env {
        name  = "SERVICE_ROLE"
        value = "web"
      }
      env {
        name  = "OFFLINE_DEMO"
        value = "false"
      }
      env {
        name  = "ALLOW_UNAUTHENTICATED_DEMO"
        value = var.allow_unauthenticated_demo ? "true" : "false"
      }
      env {
        name  = "IAP_JWT_AUDIENCE"
        value = var.iap_jwt_audience
      }
      env {
        name  = "OPERATOR_EMAILS"
        value = join(",", var.operator_emails)
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.gemini_api_location
      }
      env {
        name  = "GEMINI_API_LOCATION"
        value = var.gemini_api_location
      }
      env {
        name  = "GEMINI_THINKING_LEVEL_DRAFTING"
        value = var.gemini_thinking_level_drafting
      }
      env {
        name  = "GEMINI_MAX_OUTPUT_TOKENS"
        value = tostring(var.gemini_max_output_tokens)
      }
      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "TRUE"
      }
      env {
        name  = "GCS_ARTIFACTS_BUCKET"
        value = google_storage_bucket.artifacts.name
      }
      env {
        name  = "FIRESTORE_DATABASE"
        value = google_firestore_database.state.name
      }
      env {
        name  = "VERTEX_AGENT_ENGINE_ID"
        value = var.vertex_agent_engine_id
      }
      env {
        name  = "CLOUD_TASKS_QUEUE_PATH"
        value = google_cloud_tasks_queue.chapter_worker.id
      }
      env {
        name  = "CLOUD_RUN_SERVICE_URL"
        value = google_cloud_run_v2_service.chapter_worker.uri
      }
      env {
        name  = "CLOUD_RUN_JOB_NAME"
        value = google_cloud_run_v2_job.book_production.id
      }
      env {
        name  = "CLOUD_TASKS_SERVICE_ACCOUNT"
        value = google_service_account.studio_runtime.email
      }
      env {
        name  = "ENABLE_CLOUD_DLP"
        value = var.enable_cloud_dlp ? "true" : "false"
      }
      env {
        name  = "ENABLE_CLOUD_TRACE"
        value = "true"
      }
      env {
        name  = "ALERT_LATENCY_MS_THRESHOLD"
        value = tostring(var.alert_latency_ms_threshold)
      }

      startup_probe {
        http_get {
          path = "/healthz"
        }
        initial_delay_seconds = 5
        period_seconds        = 10
        failure_threshold     = 5
      }

      liveness_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds = 30
      }
    }
  }

  depends_on = [
    google_cloud_run_v2_service.chapter_worker,
    google_cloud_run_v2_job.book_production,
    google_project_service.enabled_apis,
    google_project_iam_member.runtime_roles,
    google_storage_bucket_iam_member.artifacts_bucket_access,
    google_service_account_iam_member.runtime_token_creator,
    google_service_account_iam_member.runtime_act_as_self,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "public_demo_invoker" {
  count    = var.grant_all_users_invoker ? 1 : 0
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.book_studio.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}

resource "google_cloud_run_v2_service_iam_member" "authorized_invokers" {
  for_each = var.grant_all_users_invoker ? toset([]) : toset(var.authorized_invokers)
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.book_studio.name
  role     = "roles/run.invoker"
  member   = each.value
}
