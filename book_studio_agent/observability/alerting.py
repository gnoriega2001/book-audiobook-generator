"""Operational alerting and time-windowed SLO metrics engine mirrored by Cloud Monitoring."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import threading
import time
from typing import Any
import uuid


def _utc_now_iso() -> str:
  return datetime.now(timezone.utc).isoformat()


def _empty_counters() -> dict[str, int]:
  return {
      "total_requests": 0,
      "tool_invocations": 0,
      "tool_errors": 0,
      "runtime_errors": 0,
      "guardrail_blocks": 0,
      "pii_redactions": 0,
      "hitl_pauses": 0,
      "memory_consolidations": 0,
      "compactions_run": 0,
      "prompt_tokens": 0,
      "completion_tokens": 0,
  }


_RUNTIME_ERROR_EVENTS = frozenset({
    "vertex_agent_loop_error",
    "production_failed",
    "llm_fallback",
    "tts_fallback",
    "dlp_error",
})


class AlertingEngine:
  """Evaluates live telemetry records with sliding time windows and user scoping."""

  def __init__(
      self,
      *,
      error_rate_threshold: float = 0.15,
      latency_ms_threshold: float = 15000.0,
      latency_window_sec: float = 900.0,
      max_alerts: int = 200,
  ) -> None:
    self._error_rate_threshold = error_rate_threshold
    self._latency_ms_threshold = latency_ms_threshold
    self._latency_window_sec = latency_window_sec
    self._lock = threading.Lock()
    self._alerts: deque[dict[str, Any]] = deque(maxlen=max_alerts)
    self._tool_outcomes: deque[bool] = deque(maxlen=50)
    self._user_tool_outcomes: dict[str, deque[bool]] = {}
    self._counters: dict[str, int] = _empty_counters()
    self._user_counters: dict[str, dict[str, int]] = {}
    # Store (monotonic_ts, latency_ms, user_id) so stale spikes expire cleanly.
    self._latencies: deque[tuple[float, float, str]] = deque(maxlen=400)

  def _inc(self, user_id: str, key: str, delta: int = 1) -> None:
    self._counters[key] += delta
    if user_id:
      uc = self._user_counters.setdefault(user_id, _empty_counters())
      uc[key] += delta

  def _prune_latencies_locked(self, now_mono: float) -> None:
    cutoff = now_mono - self._latency_window_sec
    while self._latencies and self._latencies[0][0] < cutoff:
      self._latencies.popleft()

  def _fire(
      self,
      *,
      rule_id: str,
      severity: str,
      title: str,
      summary: str,
      trace_id: str = "",
      user_id: str = "",
      metadata: dict[str, Any] | None = None,
  ) -> dict[str, Any]:
    alert = {
        "alert_id": str(uuid.uuid4()),
        "rule_id": rule_id,
        "severity": severity,
        "status": "OPEN",
        "title": title,
        "summary": summary,
        "trace_id": trace_id,
        "user_id": user_id,
        "metadata": metadata or {},
        "created_at": _utc_now_iso(),
        "acknowledged_at": None,
    }
    self._alerts.appendleft(alert)
    return alert

  def on_log_record(self, record: dict[str, Any]) -> None:
    """Ingests structured JSON log records to update SLOs and fire non-synthetic alerts."""
    ev = str(record.get("event_type", ""))
    trace_id = str(record.get("trace_id", ""))
    user_id = str(record.get("user_id", ""))
    meta = record.get("metadata") or {}
    is_synthetic = bool(meta.get("synthetic", False))
    latency = record.get("latency_ms")
    tokens = record.get("tokens") or {}
    pii_cnt = int(record.get("pii_redacted_count", 0) or 0)

    with self._lock:
      if ev == "chat_turn":
        self._inc(user_id, "total_requests")
      if ev == "memory_consolidated":
        self._inc(user_id, "memory_consolidations")
      if ev == "history_compacted":
        self._inc(user_id, "compactions_run")
      if ev == "hitl_confirmation_requested":
        self._inc(user_id, "hitl_pauses")
      if tokens:
        self._inc(user_id, "prompt_tokens", int(tokens.get("prompt_tokens", 0) or 0))
        self._inc(user_id, "completion_tokens", int(tokens.get("completion_tokens", 0) or 0))

      if pii_cnt > 0 and not is_synthetic:
        self._inc(user_id, "pii_redactions", pii_cnt)
        self._fire(
            rule_id="PII_DETECTED_AND_REDACTED",
            severity="WARNING",
            title="Sensitive PII / Credential Redacted",
            summary=(
                f"Scrubbed {pii_cnt} sensitive token(s) ({', '.join(record.get('pii_types', []))}) "
                f"during event '{ev}' before persistence."
            ),
            trace_id=trace_id,
            user_id=user_id,
            metadata={"pii_types": record.get("pii_types", []), "event_type": ev},
        )

      if ev == "guardrail_blocked" and not is_synthetic:
        self._inc(user_id, "guardrail_blocks")
        self._fire(
            rule_id="GUARDRAIL_POLICY_BLOCK",
            severity="CRITICAL",
            title="Safety / Prompt-Injection Guardrail Triggered",
            summary=str(record.get("message", "Policy guardrail blocked request.")),
            trace_id=trace_id,
            user_id=user_id,
            metadata=meta,
        )

      if ev in _RUNTIME_ERROR_EVENTS and not is_synthetic:
        self._inc(user_id, "runtime_errors")
        self._fire(
            rule_id="RUNTIME_DEPENDENCY_ERROR",
            severity="CRITICAL" if ev in ("production_failed", "vertex_agent_loop_error") else "WARNING",
            title=f"Runtime Event: {ev}",
            summary=str(record.get("message", ev)),
            trace_id=trace_id,
            user_id=user_id,
            metadata=meta,
        )

      if ev == "tool_outcome" and not is_synthetic:
        self._inc(user_id, "tool_invocations")
        is_err = meta.get("outcome_status") == "error"
        self._tool_outcomes.append(is_err)
        outcomes_window = self._tool_outcomes
        if user_id:
          uq = self._user_tool_outcomes.setdefault(user_id, deque(maxlen=50))
          uq.append(is_err)
          outcomes_window = uq
        if is_err:
          self._inc(user_id, "tool_errors")
          if len(outcomes_window) >= 4:
            rate = sum(1 for x in outcomes_window if x) / len(outcomes_window)
            if rate >= self._error_rate_threshold:
              self._fire(
                  rule_id="HIGH_TOOL_ERROR_RATE",
                  severity="CRITICAL",
                  title="High Agent Tool Error Rate",
                  summary=(
                      f"Rolling tool error rate reached {rate:.0%} "
                      f"(threshold {self._error_rate_threshold:.0%})."
                  ),
                  trace_id=trace_id,
                  user_id=user_id,
                  metadata={"tool_name": record.get("tool_name", ""), "rate": round(rate, 3)},
              )

      # Match Cloud Monitoring metric filter: non-synthetic interactive chat_turn and tool_outcome only.
      if isinstance(latency, (int, float)) and ev in ("chat_turn", "tool_outcome") and not is_synthetic:
        now_mono = time.monotonic()
        self._prune_latencies_locked(now_mono)
        self._latencies.append((now_mono, float(latency), user_id))
        if float(latency) >= self._latency_ms_threshold:
          self._fire(
              rule_id="LATENCY_SLA_BREACH",
              severity="WARNING",
              title="Latency SLA Threshold Exceeded",
              summary=(
                  f"Operation '{record.get('tool_name') or ev}' took {latency:.0f} ms "
                  f"(threshold {self._latency_ms_threshold:.0f} ms)."
              ),
              trace_id=trace_id,
              user_id=user_id,
              metadata={"latency_ms": latency, "event_type": ev},
          )

  def acknowledge_alert(self, alert_id: str) -> bool:
    with self._lock:
      for a in self._alerts:
        if a["alert_id"] == alert_id:
          a["status"] = "ACKNOWLEDGED"
          a["acknowledged_at"] = _utc_now_iso()
          return True
    return False

  def get_dashboard_summary(self, user_id: str = "") -> dict[str, Any]:
    with self._lock:
      now_mono = time.monotonic()
      self._prune_latencies_locked(now_mono)
      alerts = [a for a in self._alerts if not user_id or a.get("user_id") == user_id]
      open_alerts = [a for a in alerts if a["status"] == "OPEN"]
      lats = sorted(
          lat for _, lat, uid in self._latencies if not user_id or uid == user_id
      )
      avg_ms = round(sum(lats) / len(lats), 1) if lats else 0.0
      p95_idx = min(len(lats) - 1, int(len(lats) * 0.95)) if lats else 0
      p95_ms = round(lats[p95_idx], 1) if lats else 0.0
      scoped_counters = (
          dict(self._user_counters.get(user_id, _empty_counters()))
          if user_id
          else dict(self._counters)
      )
      tool_calls = scoped_counters["tool_invocations"]
      err_rate = (
          round(scoped_counters["tool_errors"] / tool_calls, 3)
          if tool_calls > 0
          else 0.0
      )
      return {
          "metrics": {
              **scoped_counters,
              "avg_latency_ms": avg_ms,
              "p95_latency_ms": p95_ms,
              "tool_error_rate": err_rate,
              "open_alert_count": len(open_alerts),
          },
          "alert_rules": [
              {
                  "rule_id": "HIGH_TOOL_ERROR_RATE",
                  "severity": "CRITICAL",
                  "condition": f"Rolling tool error rate >= {self._error_rate_threshold:.0%}",
                  "cloud_monitoring_metric": "logging.googleapis.com/user/book_studio_tool_errors",
              },
              {
                  "rule_id": "RUNTIME_DEPENDENCY_ERROR",
                  "severity": "CRITICAL",
                  "condition": "Production job, LLM, TTS, or DLP failure events",
                  "cloud_monitoring_metric": "logging.googleapis.com/user/book_studio_runtime_errors",
              },
              {
                  "rule_id": "LATENCY_SLA_BREACH",
                  "severity": "WARNING",
                  "condition": f"Interactive chat/tool latency >= {self._latency_ms_threshold:.0f} ms (15 min window)",
                  "cloud_monitoring_metric": "logging.googleapis.com/user/book_studio_latency_ms",
              },
              {
                  "rule_id": "GUARDRAIL_POLICY_BLOCK",
                  "severity": "CRITICAL",
                  "condition": "Non-synthetic prompt-injection or policy violation blocked",
                  "cloud_monitoring_metric": "logging.googleapis.com/user/book_studio_guardrail_blocks",
              },
              {
                  "rule_id": "PII_DETECTED_AND_REDACTED",
                  "severity": "WARNING",
                  "condition": "Sensitive PII or credential redacted from logs or memory",
                  "cloud_monitoring_metric": "logging.googleapis.com/user/book_studio_pii_redactions",
              },
          ],
          "alerts": alerts[:50],
      }
