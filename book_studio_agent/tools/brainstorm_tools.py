"""Brainstorming & Memory Recall ADK tools with strict schemas and guided errors."""

from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any
import uuid

from book_studio_agent.media.vertex_clients import VertexMediaClients
from book_studio_agent.observability.logging_setup import StructuredTelemetryLogger
from book_studio_agent.observability.tracing import DistributedTracer
from book_studio_agent.plugins.memory_manager import MemoryAndCompactionManager
from book_studio_agent.schemas import (
    CreateBookConceptInput,
    RefineOutlineInput,
    ValidationError,
    error_response,
    ok_response,
)
from book_studio_agent.storage.interfaces import BookStateStore


def _utc_now_iso() -> str:
  return datetime.now(timezone.utc).isoformat()


def _resolve_user_id(tool_context: Any, fallback_user_id: str) -> str:
  if tool_context is not None:
    uid = getattr(tool_context, "user_id", None)
    if uid:
      return str(uid)
    state = getattr(tool_context, "state", None)
    if isinstance(state, dict) and state.get("user:id"):
      return str(state["user:id"])
  return fallback_user_id


class BrainstormToolbox:
  """Encapsulates schema-validated Python tools for the Brainstorm Architect Agent."""

  def __init__(
      self,
      *,
      book_store: BookStateStore,
      memory_manager: MemoryAndCompactionManager,
      media_clients: VertexMediaClients,
      logger: StructuredTelemetryLogger,
      tracer: DistributedTracer,
      default_user_id: str = "demo_author",
  ) -> None:
    self._books = book_store
    self._memory = memory_manager
    self._media = media_clients
    self._logger = logger
    self._tracer = tracer
    self._default_user_id = default_user_id

  def recall_user_history_and_books(
      self,
      topic_query: str = "",
      tool_context: Any = None,
  ) -> dict[str, Any]:
    """Recalls the logged-in user's long-term memories, last conversation state, and generated books.

    Call this tool at the start of a conversation or whenever the user asks
    "where did we leave off?" or asks about previously created books.

    Args:
      topic_query: Optional keywords to rank relevant long-term memory facts
        (for example, "quantum physics" or "voice preferences"). Leave empty to
        retrieve the most recent memories and all generated books.
      tool_context: ADK-injected ToolContext providing authenticated user_id.

    Returns:
      Structured JSON envelope containing `returning_user`, `books`,
      `long_term_memories`, `last_session`, and `pending_confirmations`.
    """
    user_id = _resolve_user_id(tool_context, self._default_user_id)
    t0 = time.perf_counter()
    with self._tracer.start_span(
        "tool.recall_user_history_and_books", {"user.id": user_id}
    ) as span_meta:
      self._logger.log_tool_intent(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="brainstorm_architect_agent",
          tool_name="recall_user_history_and_books",
          tool_args={"topic_query": topic_query},
      )
      snapshot = self._memory.build_user_resume_snapshot(user_id, query=topic_query)
      res = ok_response(
          message=(
              f"Recalled {snapshot['books_count']} book(s) and "
              f"{len(snapshot['long_term_memories'])} long-term memory fact(s)."
          ),
          data=snapshot,
      )
      self._logger.log_tool_outcome(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="brainstorm_architect_agent",
          tool_name="recall_user_history_and_books",
          outcome_status=res["status"],
          latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
          result_summary={"books_count": snapshot["books_count"]},
      )
      return res

  def list_user_generated_books(
      self,
      status_filter: str = "",
      tool_context: Any = None,
  ) -> dict[str, Any]:
    """Lists all books and audiobooks owned by the currently logged-in user.

    Args:
      status_filter: Optional filter such as ``DRAFT``, ``OUTLINED``, or
        ``COMPLETED``. Leave empty to return all books for the user.
      tool_context: ADK-injected ToolContext providing authenticated user_id.

    Returns:
      Structured JSON envelope with a list of book summaries and chapter counts.
    """
    user_id = _resolve_user_id(tool_context, self._default_user_id)
    with self._tracer.start_span(
        "tool.list_user_generated_books", {"user.id": user_id}
    ):
      books = self._books.list_books(user_id)
      if status_filter.strip():
        target = status_filter.strip().upper()
        books = [b for b in books if str(b.get("status", "")).upper() == target]
      summaries = [
          {
              "book_id": b["book_id"],
              "title": b["title"],
              "doc_type": b.get("doc_type", "book"),
              "status": b.get("status", "DRAFT"),
              "chapter_count": len(b.get("chapters", [])),
              "manuscript_uri": b.get("manuscript_uri", ""),
              "updated_at": b.get("updated_at", ""),
          }
          for b in books
      ]
      return ok_response(
          message=f"Found {len(summaries)} book(s) in library.",
          data={"books": summaries},
      )

  def create_book_concept_blueprint(
      self,
      title: str,
      topic_description: str,
      target_audience: str,
      doc_type: str = "book",
      detail_level: str = "standard",
      chapter_count: int = 4,
      generate_text: bool = True,
      generate_audio: bool = True,
      image_mode: str = "auto",
      voice_name: str = "Kore",
      narration_style: str = "auto",
      custom_style_instructions: str = "",
      tool_context: Any = None,
  ) -> dict[str, Any]:
    """Creates a new book workspace with a Stage 1 Concept/Thesis and Stage 2 Chapter Outline.

    Validates all arguments against strict Pydantic schemas, routes creative
    ideation to the Pro model tier, and persists the resulting blueprint in
    Firestore (or SQLite locally) under the logged-in user's scope.

    Args:
      title: Working title of the book, white paper, or technical guide (2-200 chars).
      topic_description: Goals, scope, and subject matter (10-2000 chars).
      target_audience: Intended reader persona and technical level (3-400 chars).
      doc_type: One of ``book``, ``white_paper``, ``technical_guide``, or ``story``.
      detail_level: Chapter depth & length preset: ``concise`` (3 sections), ``standard`` (5 sections), or ``deep`` (7 sections).
      chapter_count: Desired number of chapters (integer from 1 to 12).
      generate_text: Whether the production pipeline should create manuscript text.
      generate_audio: Whether the production pipeline should create MP3 audio clips.
      image_mode: Illustration policy: ``auto`` (natural placement), ``yes``, or ``no``.
      voice_name: Narrator voice identifier (default ``Kore``).
      narration_style: Reading style preset (``auto``, ``documentary``,
        ``conversational``, ``executive_brief``, ``storyteller``, ``academic``, ``custom``).
      custom_style_instructions: Extra instructions used when ``narration_style`` is ``custom``.
      tool_context: ADK-injected ToolContext providing authenticated user_id.

    Returns:
      Structured JSON envelope containing the created `book_id`, `thesis`,
      `visual_style_guide`, and initial ordered `chapters` list.
    """
    user_id = _resolve_user_id(tool_context, self._default_user_id)
    t0 = time.perf_counter()
    with self._tracer.start_span(
        "tool.create_book_concept_blueprint", {"user.id": user_id}
    ) as span_meta:
      self._logger.log_tool_intent(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="brainstorm_architect_agent",
          tool_name="create_book_concept_blueprint",
          tool_args={
              "title": title,
              "doc_type": doc_type,
              "chapter_count": chapter_count,
              "image_mode": image_mode,
          },
      )
      try:
        validated = CreateBookConceptInput(
            title=title,
            topic_description=topic_description,
            target_audience=target_audience,
            doc_type=doc_type,
            detail_level=detail_level,
            chapter_count=chapter_count,
            generate_text=generate_text,
            generate_audio=generate_audio,
            image_mode=image_mode,
            voice_name=voice_name,
            narration_style=narration_style,
            custom_style_instructions=custom_style_instructions,
        )
      except (ValidationError, ValueError, TypeError) as exc:
        err = error_response(
            error_code="INVALID_CONCEPT_SCHEMA",
            message=f"Concept validation failed: {exc}",
            recovery_guidance=(
                "Ask the user for valid values: title (2-200 chars), "
                "topic_description (>=10 chars), target_audience (>=3 chars), "
                "chapter_count (1-12), doc_type in (book, white_paper, "
                "technical_guide, story), image_mode in (auto, yes, no)."
            ),
        )
        self._logger.log_tool_outcome(
            trace_id=span_meta["trace_id"],
            span_id=span_meta["span_id"],
            user_id=user_id,
            session_id="",
            agent_name="brainstorm_architect_agent",
            tool_name="create_book_concept_blueprint",
            outcome_status="error",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            result_summary=err,
        )
        return err

      fallback_thesis = (
          f"'{validated.title}' equips {validated.target_audience} with a clear, "
          f"structured mastery of {validated.topic_description}."
      )
      thesis_res = self._media.generate_text(
          role="brainstorm_pro",
          prompt=(
              f"Write a crisp 2-sentence thesis for a {validated.doc_type} titled "
              f"'{validated.title}' for {validated.target_audience}. "
              f"Topic: {validated.topic_description}"
          ),
          user_id=user_id,
          fallback_text=fallback_thesis,
          gcp_project_id=str(getattr(tool_context, "gcp_project_id", "") or ""),
          gcp_access_token=str(getattr(tool_context, "gcp_access_token", "") or ""),
      )

      default_chapter_arcs = [
          ("Foundations & First Principles", "Establishes shared mental models and core vocabulary."),
          ("Core Mechanics in Action", "Walks through concrete workflows and intuitive examples."),
          ("Architecture, Patterns & Trade-Offs", "Compares real-world design choices and common pitfalls."),
          ("Production Readiness & Governance", "Covers observability, safety guardrails, and operations."),
          ("Hands-On Implementation Playbook", "Step-by-step blueprint readers can apply immediately."),
          ("Future Directions & Mastery", "Synthesizes emerging trends and next milestones."),
      ]
      chapters = []
      for i in range(validated.chapter_count):
        arc_title, arc_summary = default_chapter_arcs[i % len(default_chapter_arcs)]
        chapters.append({
            "chapter_id": str(uuid.uuid4()),
            "order": i + 1,
            "title": f"{arc_title}: {validated.title}" if i == 0 else arc_title,
            "summary": arc_summary,
            "status": "PENDING",
            "stage": "PENDING",
            "prose_uri": "",
            "spoken_script_uri": "",
            "image_uri": "",
            "audio_uri": "",
            "duration_sec": 0.0,
        })

      book_id = str(uuid.uuid4())
      book = {
          "book_id": book_id,
          "user_id": user_id,
          "title": validated.title,
          "topic_description": validated.topic_description,
          "target_audience": validated.target_audience,
          "doc_type": validated.doc_type,
          "detail_level": validated.detail_level,
          "generate_text": validated.generate_text,
          "generate_audio": validated.generate_audio,
          "image_mode": validated.image_mode,
          "voice_name": validated.voice_name,
          "narration_style": validated.narration_style,
          "custom_style_instructions": validated.custom_style_instructions,
          "thesis": thesis_res["text"],
          "visual_style_guide": (
              f"Cohesive editorial diagrams tailored for {validated.target_audience}, "
              "placed naturally after explanatory paragraphs."
          ),
          "status": "OUTLINED",
          "chapters": chapters,
          "manuscript_uri": "",
          "created_at": _utc_now_iso(),
          "updated_at": _utc_now_iso(),
      }
      self._books.save_book(user_id, book)

      res = ok_response(
          message=(
              f"Created Stage 1 Concept & Stage 2 Outline for '{validated.title}' "
              f"with {len(chapters)} chapters."
          ),
          data={"book": book},
      )
      self._logger.log_tool_outcome(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="brainstorm_architect_agent",
          tool_name="create_book_concept_blueprint",
          outcome_status="success",
          latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
          result_summary={"book_id": book_id, "chapters": len(chapters)},
      )
      return res

  def refine_chapter_outline(
      self,
      book_id: str,
      chapter_titles: list[str],
      chapter_summaries: list[str] | None = None,
      tool_context: Any = None,
  ) -> dict[str, Any]:
    """Replaces or refines the Stage 2 Chapter Outline for an existing book workspace.

    Args:
      book_id: UUID of the existing book to update.
      chapter_titles: Ordered list of 1 to 12 chapter titles.
      chapter_summaries: Optional list of chapter summaries aligned by index.
      tool_context: ADK-injected ToolContext providing authenticated user_id.

    Returns:
      Structured JSON envelope with the updated book outline, or a guided error
      if the book_id does not exist for the logged-in user.
    """
    user_id = _resolve_user_id(tool_context, self._default_user_id)
    t0 = time.perf_counter()
    with self._tracer.start_span(
        "tool.refine_chapter_outline", {"user.id": user_id, "book.id": book_id}
    ) as span_meta:
      self._logger.log_tool_intent(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="brainstorm_architect_agent",
          tool_name="refine_chapter_outline",
          tool_args={"book_id": book_id, "chapter_count": len(chapter_titles or [])},
      )
      try:
        validated = RefineOutlineInput(
            book_id=book_id,
            chapter_titles=chapter_titles,
            chapter_summaries=chapter_summaries or [],
        )
      except (ValidationError, ValueError, TypeError) as exc:
        err = error_response(
            error_code="INVALID_OUTLINE_SCHEMA",
            message=f"Outline refinement validation failed: {exc}",
            recovery_guidance="Provide a valid book_id and between 1 and 12 non-empty chapter_titles.",
        )
        self._logger.log_tool_outcome(
            trace_id=span_meta["trace_id"],
            span_id=span_meta["span_id"],
            user_id=user_id,
            session_id="",
            agent_name="brainstorm_architect_agent",
            tool_name="refine_chapter_outline",
            outcome_status="error",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            result_summary=err,
        )
        return err

      book = self._books.get_book(user_id, validated.book_id)
      if book is None:
        err = error_response(
            error_code="BOOK_NOT_FOUND",
            message=f"No book found with book_id='{validated.book_id}' for user '{user_id}'.",
            recovery_guidance=(
                "Call `list_user_generated_books` first to inspect valid book_ids "
                "owned by this user, or create a new book with `create_book_concept_blueprint`."
            ),
        )
        self._logger.log_tool_outcome(
            trace_id=span_meta["trace_id"],
            span_id=span_meta["span_id"],
            user_id=user_id,
            session_id="",
            agent_name="brainstorm_architect_agent",
            tool_name="refine_chapter_outline",
            outcome_status="error",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            result_summary=err,
        )
        return err

      summaries = validated.chapter_summaries
      book["chapters"] = [
          {
              "chapter_id": str(uuid.uuid4()),
              "order": idx,
              "title": title,
              "summary": summaries[idx - 1] if idx - 1 < len(summaries) else f"Deep dive into {title}.",
              "status": "PENDING",
              "stage": "PENDING",
              "prose_uri": "",
              "spoken_script_uri": "",
              "image_uri": "",
              "audio_uri": "",
              "duration_sec": 0.0,
          }
          for idx, title in enumerate(validated.chapter_titles, start=1)
      ]
      book["status"] = "OUTLINED"
      self._books.save_book(user_id, book)
      res = ok_response(
          message=f"Updated outline for '{book['title']}' to {len(book['chapters'])} chapters.",
          data={"book": book},
      )
      self._logger.log_tool_outcome(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="brainstorm_architect_agent",
          tool_name="refine_chapter_outline",
          outcome_status="success",
          latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
          result_summary={"book_id": book["book_id"], "chapters": len(book["chapters"])},
      )
      return res
