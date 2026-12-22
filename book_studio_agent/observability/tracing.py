"""OpenTelemetry distributed tracing with GCP Cloud Trace and per-user waterfall export."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import secrets
import threading
import time
from typing import Any, Iterator

from book_studio_agent.observability.pii_redactor import PiiRedactor

try:
  from opentelemetry.sdk.resources import Resource  # type: ignore[import-not-found]
  from opentelemetry.sdk.trace import TracerProvider  # type: ignore[import-not-found]
  from opentelemetry.sdk.trace.export import (  # type: ignore[import-not-found]
      BatchSpanProcessor,
      SimpleSpanProcessor,
      SpanExporter,
      SpanExportResult,
  )

  HAS_OTEL = True
except ImportError:
  HAS_OTEL = False


_CURRENT_TRACE_ID: ContextVar[str] = ContextVar("book_studio_trace_id", default="")
_CURRENT_SPAN_ID: ContextVar[str] = ContextVar("book_studio_span_id", default="")


def current_trace_context() -> tuple[str, str]:
  return _CURRENT_TRACE_ID.get(), _CURRENT_SPAN_ID.get()


class DistributedTracer:
  """Instance-isolated tracer (never clobbers global OTel providers) with shutdown flush."""

  def __init__(
      self,
      *,
      service_name: str = "book-audiobook-adk-studio",
      gcp_project_id: str = "",
      enable_cloud_trace: bool = False,
      redactor: PiiRedactor | None = None,
      max_spans: int = 400,
  ) -> None:
    self._service_name = service_name
    self._redactor = redactor or PiiRedactor()
    self._spans: deque[dict[str, Any]] = deque(maxlen=max_spans)
    self._lock = threading.Lock()
    self._provider: Any = None
    self._otel_tracer: Any = None

    if HAS_OTEL:
      provider = TracerProvider(
          resource=Resource.create({"service.name": service_name})
      )
      parent_tracer = self

      class _BufferExporter(SpanExporter):
        def export(self, spans: Any) -> Any:
          for sp in spans:
            ctx = sp.get_span_context()
            parent_ctx = sp.parent
            attrs, _, _ = parent_tracer._redactor.redact_object(dict(sp.attributes or {}))
            duration_ms = round((sp.end_time - sp.start_time) / 1_000_000.0, 2)
            parent_tracer._record_span({
                "trace_id": f"{ctx.trace_id:032x}",
                "span_id": f"{ctx.span_id:016x}",
                "parent_span_id": (
                    f"{parent_ctx.span_id:016x}" if parent_ctx else ""
                ),
                "name": sp.name,
                "status": str(sp.status.status_code.name),
                "start_time": datetime.fromtimestamp(
                    sp.start_time / 1e9, tz=timezone.utc
                ).isoformat(),
                "duration_ms": duration_ms,
                "attributes": attrs,
            })
          return SpanExportResult.SUCCESS

        def shutdown(self) -> None:
          return None

      provider.add_span_processor(SimpleSpanProcessor(_BufferExporter()))

      if enable_cloud_trace and gcp_project_id:
        try:
          from opentelemetry.exporter.cloud_trace import (  # type: ignore[import-not-found]
              CloudTraceSpanExporter,
          )

          provider.add_span_processor(
              BatchSpanProcessor(CloudTraceSpanExporter(project_id=gcp_project_id))
          )
        except Exception:
          pass

      # Keep TracerProvider instance-local to preserve multi-runtime test isolation.
      self._provider = provider
      self._otel_tracer = provider.get_tracer(service_name)

  def flush(self, timeout_millis: int = 5000) -> None:
    if self._provider is not None and hasattr(self._provider, "force_flush"):
      try:
        self._provider.force_flush(timeout_millis=timeout_millis)
      except Exception:
        pass

  def shutdown(self) -> None:
    self.flush()
    if self._provider is not None and hasattr(self._provider, "shutdown"):
      try:
        self._provider.shutdown()
      except Exception:
        pass

  def _record_span(self, span_doc: dict[str, Any]) -> None:
    with self._lock:
      self._spans.append(span_doc)

  @contextmanager
  def start_span(
      self,
      name: str,
      attributes: dict[str, Any] | None = None,
  ) -> Iterator[dict[str, Any]]:
    clean_attrs, _, _ = self._redactor.redact_object(attributes or {})
    if self._otel_tracer is not None:
      with self._otel_tracer.start_as_current_span(name) as sp:
        for k, v in clean_attrs.items():
          sp.set_attribute(str(k), str(v) if not isinstance(v, (int, float, bool)) else v)
        ctx = sp.get_span_context()
        t_id = f"{ctx.trace_id:032x}"
        s_id = f"{ctx.span_id:016x}"
        tok_t = _CURRENT_TRACE_ID.set(t_id)
        tok_s = _CURRENT_SPAN_ID.set(s_id)
        meta = {"trace_id": t_id, "span_id": s_id, "attributes": clean_attrs}
        try:
          yield meta
        except Exception as exc:
          sp.record_exception(exc)
          raise
        finally:
          _CURRENT_TRACE_ID.reset(tok_t)
          _CURRENT_SPAN_ID.reset(tok_s)
      return

    parent_trace_id = _CURRENT_TRACE_ID.get()
    parent_span_id = _CURRENT_SPAN_ID.get()
    trace_id = parent_trace_id or secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    tok_t = _CURRENT_TRACE_ID.set(trace_id)
    tok_s = _CURRENT_SPAN_ID.set(span_id)
    start_iso = datetime.now(timezone.utc).isoformat()
    t0 = time.perf_counter()
    status = "OK"
    meta = {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "attributes": dict(clean_attrs),
    }
    try:
      yield meta
    except Exception as exc:
      status = "ERROR"
      meta["attributes"]["error.message"] = self._redactor.redact_text(str(exc)).text
      raise
    finally:
      dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
      safe_attrs, _, _ = self._redactor.redact_object(meta["attributes"])
      self._record_span({
          "trace_id": trace_id,
          "span_id": span_id,
          "parent_span_id": parent_span_id,
          "name": name,
          "status": status,
          "start_time": start_iso,
          "duration_ms": dur_ms,
          "attributes": safe_attrs,
      })
      _CURRENT_TRACE_ID.reset(tok_t)
      _CURRENT_SPAN_ID.reset(tok_s)

  def recent_traces(self, limit: int = 30, user_id: str = "") -> list[dict[str, Any]]:
    """Groups spans by trace_id for waterfall rendering (scoped by user_id when set)."""
    with self._lock:
      spans = list(self._spans)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for sp in spans:
      grouped.setdefault(sp["trace_id"], []).append(sp)
    traces: list[dict[str, Any]] = []
    for tid, sp_list in grouped.items():
      if user_id and not any(
          str((s.get("attributes") or {}).get("user.id", "")) == user_id
          for s in sp_list
      ):
        continue
      sp_list.sort(key=lambda s: s["start_time"])
      root = sp_list[0]
      total_ms = max(s["duration_ms"] for s in sp_list)
      has_err = any(s["status"] == "ERROR" for s in sp_list)
      traces.append({
          "trace_id": tid,
          "root_name": root["name"],
          "start_time": root["start_time"],
          "total_duration_ms": total_ms,
          "status": "ERROR" if has_err else "OK",
          "span_count": len(sp_list),
          "spans": sp_list,
      })
    traces.sort(key=lambda t: t["start_time"], reverse=True)
    return traces[:limit]
