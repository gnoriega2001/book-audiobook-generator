output "cloud_run_url" {
  description = "HTTPS endpoint of the deployed Book & Audiobook ADK Studio Cloud Run service."
  value       = google_cloud_run_v2_service.book_studio.uri
}

output "artifacts_bucket_name" {
  description = "GCS bucket storing user-scoped manuscripts, chapter texts, illustrations, and MP3 audiobooks."
  value       = google_storage_bucket.artifacts.name
}

output "firestore_database" {
  description = "Cloud Firestore Native database storing metadata, jobs, session subcollections, and HITL state."
  value       = google_firestore_database.state.name
}

output "chapter_worker_url" {
  description = "IAM-only Cloud Run worker endpoint invoked by Cloud Tasks."
  value       = google_cloud_run_v2_service.chapter_worker.uri
}

output "production_job_name" {
  description = "Long-running Cloud Run v2 Job resource ID for full chunked book & audiobook production."
  value       = google_cloud_run_v2_job.book_production.id
}

output "chapter_tasks_queue" {
  description = "Cloud Tasks queue resource ID for durable per-chapter generation workers."
  value       = google_cloud_tasks_queue.chapter_worker.id
}

output "artifact_registry_repo" {
  description = "Artifact Registry Docker repository URL."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.studio_repo.repository_id}"
}

output "runtime_service_account" {
  description = "Least-privilege Cloud Run runtime service account email."
  value       = google_service_account.studio_runtime.email
}

output "monitoring_dashboard_id" {
  description = "Cloud Monitoring AgentOps Dashboard resource ID."
  value       = google_monitoring_dashboard.agentops_dashboard.id
}
