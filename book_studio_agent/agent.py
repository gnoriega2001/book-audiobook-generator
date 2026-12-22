"""ADK Entrypoint exposing `root_agent`, `app`, and `StudioRuntime` container.

Directly compatible with:
- `adk web` (visual ADK developer UI)
- `adk run book_studio_agent` (CLI interactive agent)
- `adk eval book_studio_agent evals/golden_dataset.evalset.json`
- Cloud Run FastAPI + Web Studio UI (`backend/fastapi_app.py`)
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any

from book_studio_agent.config import StudioConfig
from book_studio_agent.media.pipeline_runner import BookProductionRunner
from book_studio_agent.media.vertex_clients import VertexMediaClients
from book_studio_agent.observability.alerting import AlertingEngine
from book_studio_agent.observability.logging_setup import StructuredTelemetryLogger
from book_studio_agent.observability.pii_redactor import PiiRedactor
from book_studio_agent.observability.tracing import DistributedTracer
from book_studio_agent.plugins.governance_plugin import BookStudioGovernancePlugin
from book_studio_agent.plugins.memory_manager import MemoryAndCompactionManager
from book_studio_agent.storage.interfaces import (
    BookStateStore,
    MediaArtifactStore,
    SessionMemoryStore,
)
from book_studio_agent.storage.local_stores import LocalFsArtifactStore, LocalSqliteStore
from book_studio_agent.tools.brainstorm_tools import BrainstormToolbox
from book_studio_agent.tools.production_tools import ProductionToolbox


@dataclass
class StudioRuntime:
  """Dependency-injected runtime container shared by ADK App, FastAPI, and tests."""

  config: StudioConfig
  redactor: PiiRedactor
  logger: StructuredTelemetryLogger
  tracer: DistributedTracer
  alerting: AlertingEngine
  book_store: BookStateStore
  session_store: SessionMemoryStore
  artifact_store: MediaArtifactStore
  media_clients: VertexMediaClients
  memory_manager: MemoryAndCompactionManager
  production_runner: BookProductionRunner
  brainstorm_tools: BrainstormToolbox
  production_tools: ProductionToolbox
  governance_plugin: BookStudioGovernancePlugin
  root_agent: Any = None
  adk_app: Any = None


def create_runtime(config: StudioConfig | None = None) -> StudioRuntime:
  """Builds the wired StudioRuntime using GCP stores in `gcp` mode or SQLite/FS locally."""
  cfg = config or StudioConfig.from_env()
  logger_ref: list[StructuredTelemetryLogger] = []

  def _emit_dlp_error(error_class: str) -> None:
    if logger_ref:
      logger_ref[0].log(
          "ERROR",
          "dlp_error",
          f"Cloud DLP call failed ({error_class}); regex defense-in-depth remained active.",
          metadata={"error_class": error_class},
          bypass_dlp=True,
      )

  redactor = PiiRedactor(
      enable_cloud_dlp=cfg.enable_cloud_dlp,
      gcp_project_id=cfg.gcp_project_id,
      on_dlp_error=_emit_dlp_error,
  )
  logger = StructuredTelemetryLogger(
      service_name=cfg.app_name,
      gcp_project_id=cfg.gcp_project_id,
      redactor=redactor,
  )
  logger_ref.append(logger)
  for init_err in redactor.init_errors:
    _emit_dlp_error(init_err)
  alerting = AlertingEngine(
      error_rate_threshold=cfg.alert_error_rate_threshold,
      latency_ms_threshold=cfg.alert_latency_ms_threshold,
  )
  logger.set_alert_hook(alerting.on_log_record)
  tracer = DistributedTracer(
      service_name=cfg.app_name,
      gcp_project_id=cfg.gcp_project_id,
      enable_cloud_trace=cfg.enable_cloud_trace,
      redactor=redactor,
  )

  book_store: BookStateStore
  session_store: SessionMemoryStore
  artifact_store: MediaArtifactStore

  if cfg.app_env == "gcp" and cfg.gcp_project_id and cfg.gcs_artifacts_bucket:
    from book_studio_agent.storage.gcp_stores import (
        FirestoreBookStateStore,
        FirestoreSessionMemoryStore,
        GcsMediaArtifactStore,
    )

    book_store = FirestoreBookStateStore(
        project_id=cfg.gcp_project_id, database=cfg.firestore_database
    )
    session_store = FirestoreSessionMemoryStore(
        project_id=cfg.gcp_project_id, database=cfg.firestore_database
    )
    artifact_store = GcsMediaArtifactStore(
        bucket_name=cfg.gcs_artifacts_bucket, project_id=cfg.gcp_project_id
    )
  else:
    sqlite_store = LocalSqliteStore(cfg.local_data_dir / "studio.db")
    book_store = sqlite_store
    session_store = sqlite_store
    artifact_store = LocalFsArtifactStore(cfg.local_data_dir / "artifacts")

  media_clients = VertexMediaClients(cfg, logger, tracer)
  memory_manager = MemoryAndCompactionManager(
      config=cfg,
      session_store=session_store,
      book_store=book_store,
      redactor=redactor,
      logger=logger,
      tracer=tracer,
  )
  production_runner = BookProductionRunner(
      state_store=book_store,
      artifact_store=artifact_store,
      media_clients=media_clients,
      logger=logger,
      tracer=tracer,
      config=cfg,
  )
  brainstorm_tools = BrainstormToolbox(
      book_store=book_store,
      memory_manager=memory_manager,
      media_clients=media_clients,
      logger=logger,
      tracer=tracer,
  )
  production_tools = ProductionToolbox(
      book_store=book_store,
      artifact_store=artifact_store,
      runner=production_runner,
      logger=logger,
      tracer=tracer,
  )
  governance_plugin = BookStudioGovernancePlugin(
      logger=logger,
      tracer=tracer,
      redactor=redactor,
      memory_manager=memory_manager,
  )

  root_agent = None
  adk_app = None
  try:
    from google.adk.apps.app import App, EventsCompactionConfig, ResumabilityConfig  # type: ignore[import-not-found]

    from book_studio_agent.agents.brainstorm_agent import build_brainstorm_agent
    from book_studio_agent.agents.coordinator_agent import build_coordinator_agent
    from book_studio_agent.agents.production_agent import build_production_agent

    b_agent = build_brainstorm_agent(cfg, brainstorm_tools)
    p_agent = build_production_agent(cfg, production_tools)
    root_agent = build_coordinator_agent(
        config=cfg,
        brainstorm_toolbox=brainstorm_tools,
        brainstorm_agent=b_agent,
        production_agent=p_agent,
        production_toolbox=production_tools,
    )
    adk_app = App(
        name=cfg.app_name,
        root_agent=root_agent,
        plugins=[governance_plugin],
        events_compaction_config=EventsCompactionConfig(
            compaction_interval=cfg.compaction_interval,
            overlap_size=cfg.compaction_overlap_size,
            token_threshold=cfg.compaction_token_threshold,
            event_retention_size=cfg.compaction_event_retention_size,
        ),
        resumability_config=ResumabilityConfig(is_resumable=True),
    )
  except ImportError as exc:
    if cfg.app_env == "gcp":
      logging.getLogger(__name__).error("google-adk import unavailable (%s); ADK App disabled.", exc)

  return StudioRuntime(
      config=cfg,
      redactor=redactor,
      logger=logger,
      tracer=tracer,
      alerting=alerting,
      book_store=book_store,
      session_store=session_store,
      artifact_store=artifact_store,
      media_clients=media_clients,
      memory_manager=memory_manager,
      production_runner=production_runner,
      brainstorm_tools=brainstorm_tools,
      production_tools=production_tools,
      governance_plugin=governance_plugin,
      root_agent=root_agent,
      adk_app=adk_app,
  )


# Module-level ADK convention exports for `adk web`, `adk run`, and `adk eval`.
_DEFAULT_RUNTIME = create_runtime()
root_agent = _DEFAULT_RUNTIME.root_agent
app = _DEFAULT_RUNTIME.adk_app
