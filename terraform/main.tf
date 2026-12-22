data "google_project" "current" {
  project_id = var.project_id
}

locals {
  required_apis = toset([
    "aiplatform.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
    "cloudtasks.googleapis.com",
    "cloudtrace.googleapis.com",
    "dlp.googleapis.com",
    "firebaserules.googleapis.com",
    "firestore.googleapis.com",
    "iamcredentials.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
    "storage.googleapis.com",
    "texttospeech.googleapis.com",
  ])

  artifacts_bucket_name = "${var.project_id}-${var.service_name}-artifacts"
  cloud_build_sa        = "${data.google_project.current.number}@cloudbuild.gserviceaccount.com"
}

resource "google_project_service" "enabled_apis" {
  for_each           = local.required_apis
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# Artifact Registry repository for the ADK Studio container image
resource "google_artifact_registry_repository" "studio_repo" {
  project       = var.project_id
  location      = var.region
  repository_id = var.service_name
  description   = "Container images for Book & Audiobook ADK Studio"
  format        = "DOCKER"

  depends_on = [google_project_service.enabled_apis]
}

# GCS bucket storing user-scoped chapter prose, scripts, illustrations, and MP3 audiobooks
resource "google_storage_bucket" "artifacts" {
  project                     = var.project_id
  name                        = local.artifacts_bucket_name
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      num_newer_versions = 3
    }
    action {
      type = "Delete"
    }
  }

  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 7
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.enabled_apis]
}

# Cloud Firestore Native database for metadata, jobs, sessions subcollections, and HITL state
resource "google_firestore_database" "state" {
  project                     = var.project_id
  name                        = "(default)"
  location_id                 = var.region
  type                        = "FIRESTORE_NATIVE"
  concurrency_mode            = "OPTIMISTIC"
  app_engine_integration_mode = "DISABLED"

  depends_on = [google_project_service.enabled_apis]
}

# Deny all direct browser/client Firestore access (server SA accesses via IAM)
resource "google_firebaserules_ruleset" "deny_client_firestore" {
  project = var.project_id
  source {
    files {
      name    = "firestore.rules"
      content = <<-RULES
        rules_version = '2';
        service cloud.firestore {
          match /databases/{database}/documents {
            match /{document=**} {
              allow read, write: if false;
            }
          }
        }
      RULES
    }
  }

  depends_on = [google_firestore_database.state]
}

resource "google_firebaserules_release" "firestore_release" {
  project      = var.project_id
  name         = "cloud.firestore"
  ruleset_name = google_firebaserules_ruleset.deny_client_firestore.name
}

# Cloud Tasks queue for durable, idempotent per-chapter generation workers
resource "google_cloud_tasks_queue" "chapter_worker" {
  project  = var.project_id
  name     = "${var.service_name}-chapters"
  location = var.region

  rate_limits {
    max_concurrent_dispatches = 10
    max_dispatches_per_second = 5
  }

  retry_config {
    max_attempts  = 4
    min_backoff   = "10s"
    max_backoff   = "120s"
    max_doublings = 3
  }

  depends_on = [google_project_service.enabled_apis]
}

# Dedicated least-privilege runtime service account for Cloud Run (Workload Identity / ADC)
resource "google_service_account" "studio_runtime" {
  project      = var.project_id
  account_id   = "book-studio-adk-sa"
  display_name = "Book & Audiobook ADK Studio Runtime SA"
}

resource "google_project_iam_member" "runtime_roles" {
  for_each = toset([
    "roles/aiplatform.user",
    "roles/cloudtasks.enqueuer",
    "roles/cloudtrace.agent",
    "roles/datastore.user",
    "roles/dlp.user",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.studio_runtime.email}"
}

resource "google_storage_bucket_iam_member" "artifacts_bucket_access" {
  bucket = google_storage_bucket.artifacts.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.studio_runtime.email}"
}

# Self-scoped IAM allowing the runtime SA to mint GCS V4 signed URLs and Cloud Tasks OIDC tokens
resource "google_service_account_iam_member" "runtime_token_creator" {
  service_account_id = google_service_account.studio_runtime.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.studio_runtime.email}"
}

resource "google_service_account_iam_member" "runtime_act_as_self" {
  service_account_id = google_service_account.studio_runtime.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.studio_runtime.email}"
}

# Explicit Cloud Build SA permissions for Artifact Registry push and build logs
resource "google_project_iam_member" "cloudbuild_roles" {
  for_each = toset([
    "roles/artifactregistry.writer",
    "roles/logging.logWriter",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${local.cloud_build_sa}"

  depends_on = [google_project_service.enabled_apis]
}
