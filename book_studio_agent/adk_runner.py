"""Single authoritative Google ADK Runner adapter executing ``adk_app``.

Ensures the ADK session exists prior to execution, forwards recalled long-term
memory context via ``state_delta``, avoids duplicate/ephemeral-loop background
consolidation (handled by ``BookStudioService`` after ``run_turn`` exits), maps
each agent name to its exact model route, and emits provider-reported
``usageMetadata`` tokens in a ``finally`` block (``None`` when unavailable).
"""

from __future__ import annotations

import asyncio
from typing import Any

from book_studio_agent.config import StudioConfig
from book_studio_agent.observability.logging_setup import StructuredTelemetryLogger
from book_studio_agent.observability.tracing import DistributedTracer
from book_studio_agent.plugins.memory_manager import (
    MemoryAndCompactionManager,
    build_adk_session_and_memory_services,
)


_ROLE_BY_AGENT: dict[str, str] = {
    "book_studio_coordinator": "coordinator",
    "brainstorm_architect_agent": "brainstorm_pro",
    "production_pipeline_agent": "production_pro",
    "quality_critic_agent": "fast_utility",
}


def _extract_tokens_from_event(event: Any) -> dict[str, int] | None:
  usage = getattr(event, "usage_metadata", None)
  if usage is None:
    return None
  p_tok = getattr(usage, "prompt_token_count", None)
  c_tok = getattr(usage, "candidates_token_count", None)
  t_tok = getattr(usage, "total_token_count", None)
  if p_tok is None and c_tok is None and t_tok is None:
    return None
  p_val = int(p_tok or 0)
  c_val = int(c_tok or 0)
  return {
      "prompt_tokens": p_val,
      "completion_tokens": c_val,
      "total_tokens": int(t_tok if t_tok is not None else p_val + c_val),
  }


def _merge_tokens(
    total: dict[str, int] | None, delta: dict[str, int] | None
) -> dict[str, int] | None:
  if delta is None:
    return total
  if total is None:
    return dict(delta)
  return {
      "prompt_tokens": total["prompt_tokens"] + delta["prompt_tokens"],
      "completion_tokens": total["completion_tokens"] + delta["completion_tokens"],
      "total_tokens": total["total_tokens"] + delta["total_tokens"],
  }


def _compact_resume_summary(resume_snapshot: dict[str, Any]) -> str:
  parts: list[str] = []
  books = resume_snapshot.get("books") or []
  if books:
    titles = ", ".join(f"{b.get('title', '')} ({b.get('status', '')})" for b in books[:5])
    parts.append(f"Books ({len(books)}): {titles}.")
  mems = resume_snapshot.get("long_term_memories") or []
  if mems:
    facts = "; ".join(str(m.get("fact", ""))[:120] for m in mems[:5])
    parts.append(f"Memories: {facts}.")
  last_s = resume_snapshot.get("last_session")
  if isinstance(last_s, dict) and last_s.get("summary"):
    parts.append(f"Last session: {str(last_s['summary'])[:240]}")
  return " ".join(parts)[:1200]


class AdkStudioRunner:
  """Thin, testable wrapper over ``google.adk.runners.Runner``."""

  def __init__(
      self,
      *,
      config: StudioConfig,
      adk_app: Any,
      memory_manager: MemoryAndCompactionManager,
      logger: StructuredTelemetryLogger,
      tracer: DistributedTracer,
      runner_override: Any = None,
      session_service_override: Any = None,
      memory_backend: str = "",
  ) -> None:
    self._config = config
    self._adk_app = adk_app
    self._memory = memory_manager
    self._logger = logger
    self._tracer = tracer
    self._runner = runner_override
    self._session_svc: Any = session_service_override
    self._memory_svc: Any = None
    self.memory_backend = memory_backend or "uninitialized"

    if self._runner is None and self._adk_app is not None:
      from google.adk.runners import Runner  # type: ignore[import-not-found]

      self._session_svc, self._memory_svc, self.memory_backend = (
          build_adk_session_and_memory_services(config, memory_manager)
      )
      self._runner = Runner(
          app=self._adk_app,
          session_service=self._session_svc,
          memory_service=self._memory_svc,
      )

  @property
  def is_ready(self) -> bool:
    return self._runner is not None

  async def _ensure_session(self, user_id: str, session_id: str) -> None:
    svc = self._session_svc
    if svc is None or not hasattr(svc, "get_session") or not hasattr(svc, "create_session"):
      return
    app_name = self._config.app_name
    existing = await svc.get_session(app_name=app_name, user_id=user_id, session_id=session_id)
    if existing is None:
      await svc.create_session(app_name=app_name, user_id=user_id, session_id=session_id)

  def _resolve_agent_model(self, agent_name: str) -> str:
    role = _ROLE_BY_AGENT.get(agent_name, "coordinator")
    return self._config.resolve_model(role)

  def run_turn(
      self,
      *,
      user_id: str,
      session_id: str,
      message: str,
      resume_snapshot: dict[str, Any],
  ) -> dict[str, Any]:
    if self._runner is None:
      raise RuntimeError("ADK Runner is not initialized (google-adk unavailable).")

    try:
      asyncio.get_running_loop()
      import concurrent.futures

      with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(
            lambda: asyncio.run(
                self.run_turn_async(
                    user_id=user_id,
                    session_id=session_id,
                    message=message,
                    resume_snapshot=resume_snapshot,
                )
            )
        ).result()
    except RuntimeError:
      return asyncio.run(
          self.run_turn_async(
              user_id=user_id,
              session_id=session_id,
              message=message,
              resume_snapshot=resume_snapshot,
          )
      )

  async def run_turn_async(
      self,
      *,
      user_id: str,
      session_id: str,
      message: str,
      resume_snapshot: dict[str, Any],
  ) -> dict[str, Any]:
    if self._runner is None:
      raise RuntimeError("ADK Runner is not initialized (google-adk unavailable).")

    await self._ensure_session(user_id, session_id)

    try:
      from google.genai import types as genai_types  # type: ignore[import-not-found]

      new_message: Any = genai_types.Content(
          role="user", parts=[genai_types.Part.from_text(text=message)]
      )
    except ImportError:
      new_message = {"role": "user", "parts": [{"text": message}]}

    state_delta = {
        "user:id": user_id,
        "temp:last_user_message": message,
        "temp:resume_books_count": resume_snapshot.get("books_count", 0),
        "temp:resume_summary": _compact_resume_summary(resume_snapshot),
        # Service layer schedules consolidation after asyncio.run exits to avoid loop cancellation.
        "temp:skip_plugin_consolidation": True,
    }

    tool_calls: list[str] = []
    final_reply = ""
    agent_name = "book_studio_coordinator"
    tokens_total: dict[str, int] | None = None
    confirmation: dict[str, Any] | None = None
    progress_card: dict[str, Any] | None = None

    with self._tracer.start_span(
        "adk.runner.turn",
        {
            "user.id": user_id,
            "session.id": session_id,
            "memory.backend": self.memory_backend,
        },
    ) as sp:
      try:
        async for event in self._runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=new_message,
            state_delta=state_delta,
        ):
          tokens_total = _merge_tokens(tokens_total, _extract_tokens_from_event(event))
          ev_author = getattr(event, "author", None)
          if ev_author:
            agent_name = str(ev_author)

          if hasattr(event, "get_function_calls"):
            for fc in event.get_function_calls() or []:
              fc_name = getattr(fc, "name", "")
              if fc_name:
                tool_calls.append(str(fc_name))
          if hasattr(event, "get_function_responses"):
            for fr in event.get_function_responses() or []:
              resp = getattr(fr, "response", None) or {}
              if isinstance(resp, dict) and resp.get("status") == "confirmation_required":
                confirmation = resp.get("data")
              if isinstance(resp, dict):
                r_data = resp.get("data")
                if isinstance(r_data, dict) and isinstance(r_data.get("progress_card"), dict):
                  progress_card = r_data["progress_card"]

          content = getattr(event, "content", None)
          if content is not None:
            for part in getattr(content, "parts", []) or []:
              txt = getattr(part, "text", None)
              if txt and not getattr(part, "thought", False):
                final_reply = str(txt).strip()
      finally:
        model_name = self._resolve_agent_model(agent_name)
        self._logger.log(
            "INFO",
            "adk_turn_completed",
            f"ADK Runner turn finished via '{agent_name}' (memory_backend={self.memory_backend}).",
            trace_id=sp["trace_id"],
            span_id=sp["span_id"],
            user_id=user_id,
            session_id=session_id,
            agent_name=agent_name,
            model_name=model_name,
            tokens=tokens_total,
            metadata={
                "mode": "adk_runner",
                "memory_backend": self.memory_backend,
                "tool_calls": tool_calls,
            },
        )

    return {
        "agent_name": agent_name,
        "model_name": self._resolve_agent_model(agent_name),
        "mode": "adk_runner",
        "memory_backend": self.memory_backend,
        "reply": final_reply or "I completed your request.",
        "tool_calls": tool_calls,
        "confirmation": confirmation,
        "progress_card": progress_card,
        "tokens": tokens_total,
    }
