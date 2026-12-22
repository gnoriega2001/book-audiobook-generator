"""Persistent session state, history compaction, and async long-term memory manager.

Supports:
1. Vertex AI Agent Engine (``VertexAiSessionService`` + ``VertexAiMemoryBankService``)
   when ``VERTEX_AGENT_ENGINE_ID`` is configured in ``APP_ENV=gcp``.
2. Persistent Firestore / SQLite fallback with explicit ``memory_backend`` telemetry.
3. Sliding-window history compaction and non-blocking long-term memory consolidation
   with strong ``asyncio.Task`` references (preventing mid-flight garbage collection).
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import re
from typing import Any

from book_studio_agent.config import StudioConfig
from book_studio_agent.observability.logging_setup import StructuredTelemetryLogger
from book_studio_agent.observability.pii_redactor import PiiRedactor
from book_studio_agent.observability.tracing import DistributedTracer, current_trace_context
from book_studio_agent.storage.interfaces import BookStateStore, SessionMemoryStore


def _utc_now_iso() -> str:
  return datetime.now(timezone.utc).isoformat()


def estimate_turns_tokens(turns: list[dict[str, Any]]) -> int:
  """Fast deterministic token estimator (~4 chars per token) for compaction triggers."""
  total_chars = sum(len(str(t.get("content", ""))) for t in turns)
  return max(0, total_chars // 4)


def build_adk_session_and_memory_services(
    config: StudioConfig,
    memory_manager: "MemoryAndCompactionManager | None" = None,
) -> tuple[Any, Any, str]:
  """Builds ADK SessionService and MemoryService plus explicit ``memory_backend`` tag.

  Uses ``VertexAiSessionService`` and ``VertexAiMemoryBankService`` when
  ``VERTEX_AGENT_ENGINE_ID`` is set in ``APP_ENV=gcp``. Otherwise uses ADK
  ``InMemorySessionService`` / ``InMemoryMemoryService`` for single-turn ADK
  execution while ``MemoryAndCompactionManager`` mirrors durable turns and
  long-term memory facts in Firestore (or SQLite locally) until a dedicated
  Firestore ``BaseSessionService`` adapter is added for multi-replica scaling.
  """
  if config.app_env == "gcp" and config.gcp_project_id and config.vertex_agent_engine_id:
    from google.adk.memory.vertex_ai_memory_bank_service import (  # type: ignore[import-not-found]
        VertexAiMemoryBankService,
    )
    from google.adk.sessions import VertexAiSessionService  # type: ignore[import-not-found]

    session_svc = VertexAiSessionService(
        project=config.gcp_project_id,
        location=config.gcp_location,
        agent_engine_id=config.vertex_agent_engine_id,
    )
    memory_svc = VertexAiMemoryBankService(
        project=config.gcp_project_id,
        location=config.gcp_location,
        agent_engine_id=config.vertex_agent_engine_id,
    )
    return session_svc, memory_svc, "vertex_memory_bank"

  from google.adk.memory.in_memory_memory_service import InMemoryMemoryService  # type: ignore[import-not-found]
  from google.adk.sessions import InMemorySessionService  # type: ignore[import-not-found]

  # Local/default runtime mirrors persistent turns & memories in Firestore/SQLite via MemoryAndCompactionManager.
  backend_tag = (
      "firestore_backed_adk"
      if (config.app_env == "gcp" and memory_manager is not None)
      else "local_sqlite_backed_adk"
  )
  return InMemorySessionService(), InMemoryMemoryService(), backend_tag


class MemoryAndCompactionManager:
  """Coordinates session compaction, PII-safe long-term memory, and async consolidation."""

  def __init__(
      self,
      *,
      config: StudioConfig,
      session_store: SessionMemoryStore,
      book_store: BookStateStore,
      redactor: PiiRedactor,
      logger: StructuredTelemetryLogger,
      tracer: DistributedTracer,
  ) -> None:
    self._config = config
    self._sessions = session_store
    self._books = book_store
    self._redactor = redactor
    self._logger = logger
    self._tracer = tracer
    self._bg_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mem-async")
    self._bg_tasks: set[asyncio.Task[Any]] = set()

  def record_turn_and_compact_if_needed(
      self,
      *,
      user_id: str,
      session_id: str,
      role: str,
      content: str,
      agent_name: str = "",
  ) -> dict[str, Any]:
    """Persists a PII-scrubbed turn and triggers sliding-window compaction when needed."""
    redacted = self._redactor.redact_text(content)
    turn = {
        "role": role,
        "content": redacted.text,
        "agent_name": agent_name,
        "timestamp": _utc_now_iso(),
    }
    self._sessions.append_turn(user_id, session_id, turn)
    compacted = self.compact_history_if_needed(user_id=user_id, session_id=session_id)
    return {"turn": turn, "compacted": compacted, "pii_redacted": redacted.redacted_count}

  def compact_history_if_needed(
      self,
      *,
      user_id: str,
      session_id: str,
      max_turns: int | None = None,
      token_threshold: int | None = None,
  ) -> bool:
    """Compacts older conversation turns into a concise rolling summary."""
    turns = self._sessions.get_session_turns(user_id, session_id)
    keep_recent = max(2, self._config.compaction_event_retention_size)
    turn_limit = max_turns or (self._config.compaction_interval * 2)
    tok_limit = token_threshold or self._config.compaction_token_threshold

    est_tokens = estimate_turns_tokens(turns)
    if len(turns) <= turn_limit and est_tokens < tok_limit:
      return False
    if len(turns) <= keep_recent:
      return False

    trace_id, span_id = current_trace_context()
    with self._tracer.start_span(
        "memory.compact_history",
        {
            "user.id": user_id,
            "session.id": session_id,
            "turns.before": len(turns),
            "tokens.before": est_tokens,
        },
    ):
      older = turns[:-keep_recent]
      retained = turns[-keep_recent:]
      prev_summary = self._sessions.get_session_summary(user_id, session_id)

      snippets = []
      for t in older:
        text = str(t.get("content", "")).strip().replace("\n", " ")
        if text:
          snippets.append(f"{t.get('role', 'user')}: {text[:140]}")
      joined = " | ".join(snippets[-8:])
      new_summary = (
          f"{prev_summary}\nCompacted ({len(older)} turns): {joined}".strip()
          if prev_summary
          else f"Compacted ({len(older)} turns): {joined}"
      )[-1800:]

      self._sessions.replace_session_turns(user_id, session_id, retained, new_summary)
      self._logger.log(
          "INFO",
          "history_compacted",
          f"Compacted {len(older)} turns into rolling summary; retained {len(retained)} recent turns.",
          trace_id=trace_id,
          span_id=span_id,
          user_id=user_id,
          session_id=session_id,
          metadata={
              "turns_compacted": len(older),
              "turns_retained": len(retained),
              "tokens_before": est_tokens,
              "tokens_after": estimate_turns_tokens(retained),
          },
      )
      return True

  def _on_bg_task_done(self, task: asyncio.Task[Any]) -> None:
    self._bg_tasks.discard(task)
    try:
      exc = task.exception()
    except asyncio.CancelledError:
      return
    if exc is not None:
      self._logger.log(
          "WARNING",
          "memory_consolidation_error",
          f"Background memory consolidation failed ({type(exc).__name__}).",
      )

  def schedule_async_memory_consolidation(
      self,
      *,
      user_id: str,
      session_id: str,
      latest_user_message: str,
      latest_agent_reply: str,
  ) -> None:
    """Schedules non-blocking memory extraction while retaining strong task references."""
    try:
      loop = asyncio.get_running_loop()
      task = loop.create_task(
          self.consolidate_memory_async(
              user_id=user_id,
              session_id=session_id,
              latest_user_message=latest_user_message,
              latest_agent_reply=latest_agent_reply,
          )
      )
      self._bg_tasks.add(task)
      task.add_done_callback(self._on_bg_task_done)
    except RuntimeError:
      self._bg_pool.submit(
          self.consolidate_memory_sync,
          user_id,
          session_id,
          latest_user_message,
          latest_agent_reply,
      )

  async def consolidate_memory_async(
      self,
      *,
      user_id: str,
      session_id: str,
      latest_user_message: str,
      latest_agent_reply: str,
  ) -> list[dict[str, Any]]:
    return await asyncio.to_thread(
        self.consolidate_memory_sync,
        user_id,
        session_id,
        latest_user_message,
        latest_agent_reply,
    )

  def consolidate_memory_sync(
      self,
      user_id: str,
      session_id: str,
      latest_user_message: str,
      latest_agent_reply: str,
  ) -> list[dict[str, Any]]:
    """Extracts durable, PII-redacted user preferences and project milestones."""
    with self._tracer.start_span(
        "memory.async_consolidate",
        {"user.id": user_id, "session.id": session_id},
    ) as span_meta:
      clean_user = self._redactor.redact_text(latest_user_message).text
      clean_agent = self._redactor.redact_text(latest_agent_reply).text
      facts: list[dict[str, Any]] = []

      pref_patterns = [
          ("voice_preference", r"(?i)\b(?:prefer|use|like)\s+(?:the\s+)?voice\s+([A-Za-z0-9\-]+)"),
          ("style_preference", r"(?i)\b(documentary|conversational|executive_brief|storyteller|academic)\s+(?:style|tone)"),
          ("audience_preference", r"(?i)\baudience(?:\s+is|\s*:\s*|\s+of)\s+([^.\n]{4,100})"),
          ("topic_interest", r"(?i)\b(?:write|create|book|white\s*paper|guide)\s+(?:a\s+|an\s+)?(?:book|white\s*paper|guide)?\s*(?:about|on)\s+([^.\n]{4,120})"),
      ]
      for category, pat in pref_patterns:
        match = re.search(pat, clean_user)
        if match:
          val = match.group(1).strip()
          fact_text = f"User {category.replace('_', ' ')}: {val}"
          fid = hashlib.sha256(f"{category}:{val.lower()}".encode("utf-8")).hexdigest()[:16]
          facts.append({
              "fact_id": fid,
              "category": category,
              "fact": fact_text,
              "source_session_id": session_id,
          })

      if clean_user:
        checkpoint = f"Last conversation topic: {clean_user[:160]}"
        facts.append({
            "fact_id": "last_conversation_checkpoint",
            "category": "continuity",
            "fact": checkpoint,
            "last_agent_summary": clean_agent[:200],
            "source_session_id": session_id,
        })

      if facts:
        self._sessions.save_memory_facts(user_id, facts)
        self._logger.log(
            "INFO",
            "memory_consolidated",
            f"Consolidated {len(facts)} PII-redacted long-term memory fact(s) asynchronously.",
            trace_id=span_meta["trace_id"],
            span_id=span_meta["span_id"],
            user_id=user_id,
            session_id=session_id,
            metadata={"fact_count": len(facts), "categories": [f["category"] for f in facts]},
        )
      return facts

  def build_user_resume_snapshot(self, user_id: str, query: str = "") -> dict[str, Any]:
    """Recalls where the logged-in user left off and all previously generated books."""
    books = self._books.list_books(user_id)
    sessions = self._sessions.list_user_sessions(user_id)
    memories = self._sessions.search_memory_facts(user_id, query=query, limit=10)
    pending_hitl = self._books.list_pending_confirmations(user_id)

    book_summaries = [
        {
            "book_id": b["book_id"],
            "title": b["title"],
            "doc_type": b.get("doc_type", "book"),
            "status": b.get("status", "DRAFT"),
            "chapter_count": len(b.get("chapters", [])),
            "ready_chapters": sum(
                1 for c in b.get("chapters", []) if c.get("status") == "READY"
            ),
            "has_audio": any(bool(c.get("audio_uri")) for c in b.get("chapters", [])),
            "updated_at": b.get("updated_at", ""),
        }
        for b in books
    ]

    last_session = sessions[0] if sessions else None
    return {
        "user_id": user_id,
        "returning_user": bool(books or memories or sessions),
        "books_count": len(book_summaries),
        "books": book_summaries,
        "long_term_memories": memories,
        "last_session": last_session,
        "pending_confirmations": pending_hitl,
    }
