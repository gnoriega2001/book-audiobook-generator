variable "project_id" {
  description = "Target Google Cloud Project ID where Book & Audiobook ADK Studio resources will be provisioned."
  type        = string
}

variable "region" {
  description = "Primary GCP region for Cloud Run, Cloud Tasks, Artifact Registry, Firestore, and GCS."
  type        = string
  default     = "us-central1"
}

variable "service_name" {
  description = "Cloud Run service name and resource prefix."
  type        = string
  default     = "book-audiobook-adk-studio"
}

variable "container_image" {
  description = "Immutable Artifact Registry container image URI (pinned by git SHA or build ID)."
  type        = string
}

variable "vertex_agent_engine_id" {
  description = "Optional Vertex AI Agent Engine ID for managed Memory Bank and Session Service."
  type        = string
  default     = ""
}

variable "alert_notification_email" {
  description = "Optional email address for Cloud Monitoring operational alert notifications."
  type        = string
  default     = ""
}

variable "allow_unauthenticated_demo" {
  description = "Set true only for isolated sandbox review; keep false behind Cloud IAP."
  type        = bool
  default     = false
}

variable "enable_iap_lb_ingress" {
  description = "Restrict Cloud Run ingress to Internal + Cloud Load Balancing when fronted by IAP."
  type        = bool
  default     = true
}

variable "iap_jwt_audience" {
  description = "Signed JWT audience for Cloud IAP verification (/projects/<num>/global/backendServices/<id>)."
  type        = string
  default     = ""
}

variable "operator_emails" {
  description = "Comma-separated operator emails permitted to view cross-user telemetry and ack alerts."
  type        = list(string)
  default     = []
}

variable "authorized_invokers" {
  description = "IAM members granted roles/run.invoker when grant_all_users_invoker is false."
  type        = list(string)
  default     = []
}

variable "grant_all_users_invoker" {
  description = "Explicitly grant roles/run.invoker to allUsers (blocked by org policies enforcing allowedPolicyMembers)."
  type        = bool
  default     = false
}

variable "enable_cloud_dlp" {
  description = "Enable batched Google Cloud DLP API inspection alongside deterministic Luhn-checked regex redaction."
  type        = bool
  default     = false
}

variable "alert_latency_ms_threshold" {
  description = "Operational alert threshold in milliseconds for interactive chat/tool latency."
  type        = number
  default     = 15000
}

variable "gemini_api_location" {
  description = "Vertex AI Gemini endpoint location (gemini-helium, gemini-4-neon, and gemini-nano-banana-3 require 'global')."
  type        = string
  default     = "global"
}

variable "gemini_thinking_level_drafting" {
  description = "Thinking level for gemini-4-neon creative drafting turns (LOW, MEDIUM, HIGH)."
  type        = string
  default     = "MEDIUM"
}

variable "gemini_max_output_tokens" {
  description = "Maximum output token budget (shared with thinking tokens on gemini-4-neon)."
  type        = number
  default     = 8192
}

variable "web_max_instance_count" {
  description = "Maximum Cloud Run web instances. Keep at 1 until ADK FirestoreSessionService or VERTEX_AGENT_ENGINE_ID is configured."
  type        = number
  default     = 1
}
