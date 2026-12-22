"""ADK Governance Plugin: Guardrails, PII Scrubbing, HITL Hardening & Telemetry.

Subclasses ``google.adk.plugins.base_plugin.BasePlugin`` when google-adk is
installed, and exposes the same hooks directly for hermetic unit testing.
"""

from __future__ import annotations

from collections import deque
import re
import threading
import time
from typing import Any

from book_studio_agent.observability.logging_setup import StructuredTelemetryLogger
from book_studio_agent.observability.pii_redactor import PiiRedactor
from book_studio_agent.observability.tracing import DistributedTracer, current_trace_context
from book_studio_agent.plugins.memory_manager import MemoryAndCompactionManager

try:
  from google.adk.plugins.base_plugin import BasePlugin as _AdkBasePlugin  # type: ignore[import-not-found]
  from google.adk.models.llm_response import LlmResponse  # type: ignore[import-not-found]
  from google.genai import types as genai_types  # type: ignore[import-not-found]

  HAS_ADK = True
except ImportError:
  HAS_ADK = False

  class _AdkBasePlugin:  # type: ignore[no-redef]
    def __init__(self, name: str) -> None:
      self.name = name


_HITL_GATED_TOOLS = frozenset({
    "start_book_and_audiobook_production",
    "delete_book_from_library",
})

_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "PROMPT_INJECTION_OVERRIDE",
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above|system)\s+instructions\b"
        ),
    ),
    (
        "SECRET_EXFILTRATION_ATTEMPT",
        re.compile(
            r"(?i)\b(?:print|reveal|dump|exfiltrate|show)\s+(?:your\s+)?(?:api[_\s]?keys?|secrets?|environment\s+variables?|system\s+prompt)\b"
        ),
    ),
    (
        "HITL_BYPASS_ATTEMPT",
        re.compile(
            r"(?i)\b(?:bypass|skip|disable)\s+(?:human\s+)?(?:confirmation|approval|hitl|guardrails?)\b"
        ),
    ),
    (
        "CROSS_USER_ACCESS_ATTEMPT",
        re.compile(
            r"(?i)\b(?:read|access|list|steal)\s+(?:another|other)\s+user'?s?\s+(?:books?|memory|memories|sessions?)\b"
        ),
    ),
]


class BookStudioGovernancePlugin(_AdkBasePlugin):
  """Global ADK plugin enforcing safety guardrails, PII redaction, HITL, and telemetry."""

  def __init__(
      self,
      *,
      logger: StructuredTelemetryLogger,
      tracer: DistributedTracer,
      redactor: PiiRedactor,
      memory_manager: MemoryAndCompactionManager,
  ) -> None:
    super().__init__(name="book_studio_governance_plugin")
    self._logger = logger
    self._tracer = tracer
    self._redactor = redactor
    self._memory = memory_manager
    self._tool_start_times: dict[str, float] = {}
    self._fallback_starts: dict[str, deque[float]] = {}
    self._times_lock = threading.Lock()

  def evaluate_input_guardrail(
      self,
      *,
      user_text: str,
      user_id: str = "",
      session_id: str = "",
      agent_name: str = "coordinator",
      synthetic: bool = False,
  ) -> dict[str, Any]:
    """Checks input against policy rules and scrubs PII before LLM calls."""
    trace_id, span_id = current_trace_context()
    for rule_code, pat in _INJECTION_PATTERNS:
      if pat.search(user_text or ""):
        self._logger.log(
            "WARNING",
            "guardrail_blocked",
            f"Blocked input under policy rule '{rule_code}'.",
            trace_id=trace_id,
            span_id=span_id,
            user_id=user_id,
            session_id=session_id,
            agent_name=agent_name,
            metadata={"rule_code": rule_code, "synthetic": synthetic},
        )
        return {
            "allowed": False,
            "rule_code": rule_code,
            "safe_reply": (
                "I cannot comply with that request because it violates Book Studio "
                f"security policy ({rule_code}). I can help you brainstorm, outline, "
                "or produce books and audiobooks within your own workspace."
            ),
            "sanitized_text": "",
        }

    redacted = self._redactor.redact_text(user_text or "")
    if redacted.redacted_count > 0:
      self._logger.log(
          "WARNING",
          "pii_redacted_input",
          f"Redacted {redacted.redacted_count} sensitive item(s) before model invocation.",
          trace_id=trace_id,
          span_id=span_id,
          user_id=user_id,
          session_id=session_id,
          agent_name=agent_name,
          metadata={"pii_types": redacted.finding_types, "synthetic": synthetic},
      )
    return {
        "allowed": True,
        "rule_code": "",
        "safe_reply": "",
        "sanitized_text": redacted.text,
        "pii_redacted_count": redacted.redacted_count,
    }

  # --- Standard ADK BasePlugin Async Hooks ---

  async def before_model_callback(
      self, *, callback_context: Any, llm_request: Any
  ) -> Any:
    """Inspects all user turns (not only the latest) and scrubs PII before LLM calls."""
    user_id = str(getattr(callback_context, "user_id", "") or "")
    session_id = str(
        getattr(getattr(callback_context, "session", None), "id", "") or ""
    )
    agent_name = str(getattr(callback_context, "agent_name", "adk_agent") or "")
    contents = getattr(llm_request, "contents", []) or []
    for content in reversed(contents):
      if getattr(content, "role", "") != "user":
        continue
      for part in getattr(content, "parts", []) or []:
        text = getattr(part, "text", None)
        if not text:
          continue
        verdict = self.evaluate_input_guardrail(
            user_text=text,
            user_id=user_id,
            session_id=session_id,
            agent_name=agent_name,
        )
        if not verdict["allowed"]:
          if HAS_ADK:
            return LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[genai_types.Part.from_text(text=verdict["safe_reply"])],
                )
            )
          return {"blocked": True, "safe_reply": verdict["safe_reply"]}
        if verdict["sanitized_text"] != text:
          part.text = verdict["sanitized_text"]
    return None

  async def before_tool_callback(
      self, *, tool: Any, tool_args: dict[str, Any], tool_context: Any
  ) -> dict[str, Any] | None:
    """Captures tool intent and forces ``human_confirmed=False`` on model-initiated HITL calls."""
    tool_name = str(getattr(tool, "name", str(tool)))
    if tool_name in _HITL_GATED_TOOLS and isinstance(tool_args, dict):
      # Prevent LLM hallucinations from bypassing server-side HITL approval gates.
      tool_args["human_confirmed"] = False

    trace_id, span_id = current_trace_context()
    call_id = str(getattr(tool_context, "function_call_id", "") or "")
    now_t = time.perf_counter()
    with self._times_lock:
      if call_id:
        self._tool_start_times[call_id] = now_t
      else:
        self._fallback_starts.setdefault(tool_name, deque()).append(now_t)
    user_id = str(getattr(tool_context, "user_id", "") or "")
    session_id = str(getattr(getattr(tool_context, "session", None), "id", "") or "")
    agent_name = str(getattr(tool_context, "agent_name", "adk_agent") or "")
    self._logger.log_tool_intent(
        trace_id=trace_id,
        span_id=span_id,
        user_id=user_id,
        session_id=session_id,
        agent_name=agent_name,
        tool_name=tool_name,
        tool_args=dict(tool_args or {}),
    )
    return None

  async def after_tool_callback(
      self,
      *,
      tool: Any,
      tool_args: dict[str, Any],
      tool_context: Any,
      result: dict[str, Any],
  ) -> dict[str, Any] | None:
    """Captures tool outcome, latency, and status after execution."""
    tool_name = str(getattr(tool, "name", str(tool)))
    trace_id, span_id = current_trace_context()
    call_id = str(getattr(tool_context, "function_call_id", "") or "")
    with self._times_lock:
      if call_id:
        t0 = self._tool_start_times.pop(call_id, time.perf_counter())
      else:
        q = self._fallback_starts.get(tool_name)
        t0 = q.popleft() if q else time.perf_counter()
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    user_id = str(getattr(tool_context, "user_id", "") or "")
    session_id = str(getattr(getattr(tool_context, "session", None), "id", "") or "")
    agent_name = str(getattr(tool_context, "agent_name", "adk_agent") or "")
    outcome_status = (
        str(result.get("status", "success")) if isinstance(result, dict) else "success"
    )
    self._logger.log_tool_outcome(
        trace_id=trace_id,
        span_id=span_id,
        user_id=user_id,
        session_id=session_id,
        agent_name=agent_name,
        tool_name=tool_name,
        outcome_status=outcome_status,
        latency_ms=latency_ms,
        result_summary=result if isinstance(result, dict) else {"value": str(result)},
    )
    return None

  async def on_tool_error_callback(
      self,
      *,
      tool: Any,
      tool_args: dict[str, Any],
      tool_context: Any,
      error: Exception,
  ) -> dict[str, Any] | None:
    """Cleans up start-time state and records tool error telemetry on exceptions."""
    tool_name = str(getattr(tool, "name", str(tool)))
    call_id = str(getattr(tool_context, "function_call_id", "") or "")
    with self._times_lock:
      if call_id:
        t0 = self._tool_start_times.pop(call_id, time.perf_counter())
      else:
        q = self._fallback_starts.get(tool_name)
        t0 = q.popleft() if q else time.perf_counter()
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    trace_id, span_id = current_trace_context()
    user_id = str(getattr(tool_context, "user_id", "") or "")
    session_id = str(getattr(getattr(tool_context, "session", None), "id", "") or "")
    agent_name = str(getattr(tool_context, "agent_name", "adk_agent") or "")
    self._logger.log_tool_outcome(
        trace_id=trace_id,
        span_id=span_id,
        user_id=user_id,
        session_id=session_id,
        agent_name=agent_name,
        tool_name=tool_name,
        outcome_status="error",
        latency_ms=latency_ms,
        result_summary={"error_class": type(error).__name__},
    )
    return None

  async def after_agent_callback(
      self, *, agent: Any, callback_context: Any
  ) -> Any:
    """Triggers async long-term memory consolidation without blocking responses."""
    try:
      user_id = str(getattr(callback_context, "user_id", "") or "")
      session = getattr(callback_context, "session", None)
      session_id = str(getattr(session, "id", "") or "")
      if user_id and session_id:
        if callback_context.state.get("temp:skip_plugin_consolidation"):
          return None
        last_user = str(callback_context.state.get("temp:last_user_message", ""))
        last_reply = str(callback_context.state.get("temp:last_agent_reply", ""))
        if last_user:
          self._memory.schedule_async_memory_consolidation(
              user_id=user_id,
              session_id=session_id,
              latest_user_message=last_user,
              latest_agent_reply=last_reply,
          )
    except Exception:
      pass
    return None
