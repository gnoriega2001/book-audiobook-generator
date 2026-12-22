"""Configuration and Strategic Model Routing loaded from environment variables."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path


DEFAULT_VOICE_NAME = "Kore"

DEFAULT_MODEL_ROUTES: dict[str, str] = {
    # Fast routing & lightweight conversational orchestration
    "coordinator": "gemini-helium",
    # Deep creative reasoning, book thesis, chapter outlines, and prose drafting
    "brainstorm_pro": "gemini-4-neon",
    "production_pro": "gemini-4-neon",
    # Fast utility tier: compaction, narration adaptation, quality critic, guardrails
    "fast_utility": "gemini-helium",
    # Public Vertex AI illustration & speech synthesis models
    "image_gen": "gemini-nano-banana-3",
    "tts_engine": "gemini-3.8-flash-tts",
}


def _parse_bool(value: str | None, default: bool = False) -> bool:
  if value is None or not value.strip():
    return default
  return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class StudioConfig:
  """Runtime settings loaded from environment variables (zero hardcoded secrets)."""

  app_env: str = "local"  # "local" | "gcp"
  service_role: str = "all"  # "all" | "web" | "worker"
  app_name: str = "book_audiobook_adk_studio"
  gcp_project_id: str = ""
  gcp_location: str = "us-central1"
  gemini_api_location: str = ""
  gemini_api_version: str = "v1"
  gemini_thinking_level_routing: str = "LOW"
  gemini_thinking_level_drafting: str = "MEDIUM"
  gemini_max_output_tokens: int = 8192
  chapter_json_repair_retries: int = 2
  gcs_artifacts_bucket: str = ""
  firestore_database: str = "(default)"
  vertex_agent_engine_id: str = ""
  local_data_dir: Path = Path("/tmp/book_studio_adk_data")
  allow_unauthenticated_demo: bool = False
  offline_demo: bool = False
  iap_jwt_audience: str = ""
  operator_emails: tuple[str, ...] = ()
  cloud_tasks_queue_path: str = ""
  cloud_run_service_url: str = ""
  cloud_run_job_name: str = ""
  cloud_tasks_service_account: str = ""
  signed_url_ttl_sec: int = 900
  max_chat_message_chars: int = 8000
  enable_cloud_dlp: bool = False
  enable_cloud_trace: bool = False
  compaction_interval: int = 6
  compaction_overlap_size: int = 2
  compaction_token_threshold: int = 12000
  compaction_event_retention_size: int = 6
  alert_error_rate_threshold: float = 0.15
  alert_latency_ms_threshold: float = 15000.0
  model_routes: dict[str, str] = field(
      default_factory=lambda: dict(DEFAULT_MODEL_ROUTES)
  )

  @property
  def effective_gemini_location(self) -> str:
    return self.gemini_api_location or self.gcp_location or "global"

  @classmethod
  def from_env(cls) -> "StudioConfig":
    routes = dict(DEFAULT_MODEL_ROUTES)
    for key in list(routes.keys()):
      override = os.getenv(f"MODEL_{key.upper()}", "").strip()
      if override:
        routes[key] = override

    raw_ops = os.getenv("OPERATOR_EMAILS", "")
    operators = tuple(e.strip().lower() for e in raw_ops.split(",") if e.strip())

    return cls(
        app_env=os.getenv("APP_ENV", "local").strip().lower(),
        service_role=os.getenv("SERVICE_ROLE", "all").strip().lower() or "all",
        app_name=os.getenv("APP_NAME", "book_audiobook_adk_studio").strip(),
        gcp_project_id=os.getenv("GOOGLE_CLOUD_PROJECT", "").strip(),
        gcp_location=os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1").strip(),
        gemini_api_location=os.getenv("GEMINI_API_LOCATION", "").strip(),
        gemini_api_version=os.getenv("GEMINI_API_VERSION", "v1").strip() or "v1",
        gemini_thinking_level_routing=(
            os.getenv("GEMINI_THINKING_LEVEL_ROUTING", "LOW").strip().upper() or "LOW"
        ),
        gemini_thinking_level_drafting=(
            os.getenv("GEMINI_THINKING_LEVEL_DRAFTING", "MEDIUM").strip().upper() or "MEDIUM"
        ),
        gemini_max_output_tokens=int(os.getenv("GEMINI_MAX_OUTPUT_TOKENS", "8192")),
        chapter_json_repair_retries=max(
            0, int(os.getenv("CHAPTER_JSON_REPAIR_RETRIES", "2"))
        ),
        gcs_artifacts_bucket=os.getenv("GCS_ARTIFACTS_BUCKET", "").strip(),
        firestore_database=os.getenv("FIRESTORE_DATABASE", "(default)").strip(),
        vertex_agent_engine_id=os.getenv("VERTEX_AGENT_ENGINE_ID", "").strip(),
        local_data_dir=Path(
            os.getenv("LOCAL_DATA_DIR", "/tmp/book_studio_adk_data")
        ),
        allow_unauthenticated_demo=_parse_bool(
            os.getenv("ALLOW_UNAUTHENTICATED_DEMO"), default=False
        ),
        offline_demo=_parse_bool(os.getenv("OFFLINE_DEMO"), default=False),
        iap_jwt_audience=os.getenv("IAP_JWT_AUDIENCE", "").strip(),
        operator_emails=operators,
        cloud_tasks_queue_path=os.getenv("CLOUD_TASKS_QUEUE_PATH", "").strip(),
        cloud_run_service_url=os.getenv("CLOUD_RUN_SERVICE_URL", "").strip().rstrip("/"),
        cloud_run_job_name=os.getenv("CLOUD_RUN_JOB_NAME", "").strip(),
        cloud_tasks_service_account=os.getenv("CLOUD_TASKS_SERVICE_ACCOUNT", "").strip(),
        signed_url_ttl_sec=max(60, int(os.getenv("SIGNED_URL_TTL_SEC", "900"))),
        max_chat_message_chars=max(
            500, int(os.getenv("MAX_CHAT_MESSAGE_CHARS", "8000"))
        ),
        enable_cloud_dlp=_parse_bool(os.getenv("ENABLE_CLOUD_DLP"), default=False),
        enable_cloud_trace=_parse_bool(os.getenv("ENABLE_CLOUD_TRACE"), default=False),
        compaction_interval=int(os.getenv("COMPACTION_INTERVAL", "6")),
        compaction_overlap_size=int(os.getenv("COMPACTION_OVERLAP_SIZE", "2")),
        compaction_token_threshold=int(os.getenv("COMPACTION_TOKEN_THRESHOLD", "12000")),
        compaction_event_retention_size=int(
            os.getenv("COMPACTION_EVENT_RETENTION_SIZE", "6")
        ),
        alert_error_rate_threshold=float(
            os.getenv("ALERT_ERROR_RATE_THRESHOLD", "0.15")
        ),
        alert_latency_ms_threshold=float(
            os.getenv("ALERT_LATENCY_MS_THRESHOLD", "15000")
        ),
        model_routes=routes,
    )

  def validate_flags(self) -> None:
    """Rejects contradictory security/runtime flag combinations."""
    if self.app_env not in ("local", "gcp"):
      raise ValueError(f"Unsupported APP_ENV='{self.app_env}'. Expected 'local' or 'gcp'.")
    if self.app_env == "gcp" and self.offline_demo:
      raise ValueError("OFFLINE_DEMO=true is forbidden when APP_ENV=gcp.")
    if self.app_env == "gcp" and not self.allow_unauthenticated_demo and not self.iap_jwt_audience:
      # Allowed only during unit tests or before LB audience is wired; logged by service startup.
      return

  def resolve_model(self, role: str) -> str:
    """Strategic Model Routing resolver for an agent or pipeline role."""
    if role not in self.model_routes:
      raise KeyError(f"Unknown model route role: {role}")
    return self.model_routes[role]

  def get_optional_api_key(self) -> str:
    """Optional API key for local testing only; GCP workloads use Workload Identity / ADC."""
    if self.app_env == "gcp":
      return ""
    return os.getenv("GOOGLE_API_KEY", "").strip()
