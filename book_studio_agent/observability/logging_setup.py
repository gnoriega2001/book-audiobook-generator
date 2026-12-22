"""Structured Cloud-Logging-compatible JSON logger with per-user telemetry filtering."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import logging
import sys
import threading
from typing import Any

from book_studio_agent.observability.pii_redactor import PiiRedactor


def utc_now_iso() -> str:
  return datetime.now(timezone.utc).isoformat()


class StructuredTelemetryLogger:
  """Emits PII-redacted structured JSON logs to stdout and an inspectable buffer."""

  def __init__(
      self,
      *,
      service_name: str = "book-audiobook-adk-studio",
      gcp_project_id: str = "",
      redactor: PiiRedactor | None = None,
      max_buffer_size: int = 500,
  ) -> None:
    self._service_name = service_name
    self._gcp_project_id = gcp_project_id
    self._redactor = redactor or PiiRedactor()
    self._buffer: deque[dict[str, Any]] = deque(maxlen=max_buffer_size)
    self._lock = threading.Lock()
    self._alert_hook: Any = None
    self._logger = logging.getLogger(f"{service_name}.structured")
    self._logger.setLevel(logging.INFO)
    if not self._logger.handlers:
      handler = logging.StreamHandler(sys.stdout)
      handler.setFormatter(logging.Formatter("%(message)s"))
      self._logger.addHandler(handler)
      self._logger.propagate = False

  def set_alert_hook(self, callback: Any) -> None:
    self._alert_hook = callback

  def log(
      self,
      severity: str,
      event_type: str,
      message: str,
      *,
      trace_id: str = "",
      span_id: str = "",
      user_id: str = "",
      session_id: str = "",
      agent_name: str = "",
      tool_name: str = "",
      model_name: str = "",
      latency_ms: float | None = None,
      tokens: dict[str, int] | None = None,
      metadata: dict[str, Any] | None = None,
      bypass_dlp: bool = False,
  ) -> dict[str, Any]:
    # Redact message and metadata together in one call (<=1 Cloud DLP RPC per log record).
    scrubbed, total_pii, pii_types = self._redactor.redact_object(
        {"message": message, "metadata": metadata or {}},
        use_dlp=not bypass_dlp,
    )
    clean_message = str(scrubbed["message"])
    clean_meta = scrubbed["metadata"]

    record: dict[str, Any] = {
        "timestamp": utc_now_iso(),
        "severity": severity.upper(),
        "service": self._service_name,
        "event_type": event_type,
        "message": clean_message,
        "trace_id": trace_id,
        "span_id": span_id,
        "user_id": user_id,
        "session_id": session_id,
        "agent_name": agent_name,
        "tool_name": tool_name,
        "model_name": model_name,
        "pii_redacted_count": total_pii,
        "pii_types": pii_types,
        "tokens": tokens,
        "metadata": clean_meta,
    }
    if latency_ms is not None:
      record["latency_ms"] = round(float(latency_ms), 2)
    if trace_id and self._gcp_project_id:
      record["logging.googleapis.com/trace"] = (
          f"projects/{self._gcp_project_id}/traces/{trace_id}"
      )
      if span_id:
        record["logging.googleapis.com/spanId"] = span_id

    with self._lock:
      self._buffer.append(record)

    self._logger.info(json.dumps(record, default=str))

    if self._alert_hook is not None:
      try:
        self._alert_hook(record)
      except Exception:
        pass
    return record

  def log_tool_intent(
      self,
      *,
      trace_id: str,
      span_id: str,
      user_id: str,
      session_id: str,
      agent_name: str,
      tool_name: str,
      tool_args: dict[str, Any],
  ) -> dict[str, Any]:
    return self.log(
        "INFO",
        "tool_intent",
        f"Agent '{agent_name}' intends to invoke tool '{tool_name}'.",
        trace_id=trace_id,
        span_id=span_id,
        user_id=user_id,
        session_id=session_id,
        agent_name=agent_name,
        tool_name=tool_name,
        metadata={"intended_args": tool_args},
    )

  def log_tool_outcome(
      self,
      *,
      trace_id: str,
      span_id: str,
      user_id: str,
      session_id: str,
      agent_name: str,
      tool_name: str,
      outcome_status: str,
      latency_ms: float,
      result_summary: dict[str, Any],
  ) -> dict[str, Any]:
    sev = "ERROR" if outcome_status == "error" else "INFO"
    return self.log(
        sev,
        "tool_outcome",
        f"Tool '{tool_name}' finished with status '{outcome_status}' ({latency_ms:.1f} ms).",
        trace_id=trace_id,
        span_id=span_id,
        user_id=user_id,
        session_id=session_id,
        agent_name=agent_name,
        tool_name=tool_name,
        latency_ms=latency_ms,
        metadata={"outcome_status": outcome_status, "result": result_summary},
    )

  def recent_logs(
      self,
      *,
      limit: int = 100,
      severity: str = "",
      event_type: str = "",
      trace_id: str = "",
      user_id: str = "",
  ) -> list[dict[str, Any]]:
    with self._lock:
      items = list(self._buffer)
    if user_id:
      items = [r for r in items if r.get("user_id") == user_id]
    if severity:
      sev_up = severity.upper()
      items = [r for r in items if r.get("severity") == sev_up]
    if event_type:
      items = [r for r in items if r.get("event_type") == event_type]
    if trace_id:
      items = [r for r in items if r.get("trace_id") == trace_id]
    return list(reversed(items[-limit:]))
