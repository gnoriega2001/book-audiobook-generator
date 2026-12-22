"""Production Pipeline ADK tools with explicit Human-in-the-Loop (HITL) confirmation gates."""

from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any
import uuid

from book_studio_agent.media.chunking import select_drafting_strategy
from book_studio_agent.media.pipeline_runner import BookProductionRunner
from book_studio_agent.observability.logging_setup import StructuredTelemetryLogger
from book_studio_agent.observability.tracing import DistributedTracer
from book_studio_agent.schemas import (
    DeleteBookInput,
    ProductionRequestInput,
    ValidationError,
    confirmation_required_response,
    error_response,
    ok_response,
)
from book_studio_agent.storage.interfaces import BookStateStore, MediaArtifactStore


def _utc_now_iso() -> str:
  return datetime.now(timezone.utc).isoformat()


def _resolve_user_id(tool_context: Any, fallback_user_id: str) -> str:
  if tool_context is not None:
    uid = getattr(tool_context, "user_id", None)
    if uid:
      return str(uid)
  return fallback_user_id


def _is_adk_confirmed(tool_context: Any) -> bool:
  if tool_context is None:
    return False
  tc = getattr(tool_context, "tool_confirmation", None)
  return bool(tc and getattr(tc, "confirmed", False))


class ProductionToolbox:
  """Schema-validated, HITL-gated tools for the Production Pipeline Agent."""

  def __init__(
      self,
      *,
      book_store: BookStateStore,
      artifact_store: MediaArtifactStore,
      runner: BookProductionRunner,
      logger: StructuredTelemetryLogger,
      tracer: DistributedTracer,
      default_user_id: str = "demo_author",
  ) -> None:
    self._books = book_store
    self._artifacts = artifact_store
    self._runner = runner
    self._logger = logger
    self._tracer = tracer
    self._default_user_id = default_user_id

  def estimate_book_production_cost(
      self,
      book_id: str,
      generate_images: str = "auto",
      generate_audio: bool = True,
      tool_context: Any = None,
  ) -> dict[str, Any]:
    """Calculates estimated words, illustration count, audio minutes, and GCP artifacts before production.

    Always call this tool before requesting Human-in-the-Loop approval for
    `start_book_and_audiobook_production`.

    Args:
      book_id: UUID of the outlined book to estimate.
      generate_images: Image generation mode (``auto``, ``yes``, or ``no``).
      generate_audio: Whether MP3 audiobook narration will be synthesized.
      tool_context: ADK-injected ToolContext providing authenticated user_id.

    Returns:
      Structured JSON envelope containing cost/resource estimates or guided error.
    """
    user_id = _resolve_user_id(tool_context, self._default_user_id)
    with self._tracer.start_span(
        "tool.estimate_book_production_cost", {"user.id": user_id, "book.id": book_id}
    ):
      book = self._books.get_book(user_id, book_id)
      if book is None:
        return error_response(
            error_code="BOOK_NOT_FOUND",
            message=f"Book '{book_id}' not found in your library.",
            recovery_guidance="Call `list_user_generated_books` to get a valid book_id.",
        )
      chapters = len(book.get("chapters", []))
      strategy = select_drafting_strategy(
          detail_level=str(book.get("detail_level") or "standard"),
          doc_type=str(book.get("doc_type") or "book"),
          chapter_count=chapters or 4,
      )
      est_words = chapters * int(strategy["estimated_chapter_words"])
      est_images = (
          0
          if generate_images == "no"
          else (chapters if generate_images == "yes" else max(1, (chapters + 1) // 2))
      )
      est_audio_min = round(est_words / 150.0, 1) if generate_audio else 0.0
      return ok_response(
          message=(
              f"Estimated scope for '{book['title']}' ({strategy['detail_level']} depth): "
              f"{chapters} chapters ({strategy['sections_per_chapter']} sections/ch), "
              f"~{est_words:,} words, {est_images} image(s), ~{est_audio_min} min audio."
          ),
          data={
              "book_id": book_id,
              "title": book["title"],
              "detail_level": strategy["detail_level"],
              "sections_per_chapter": strategy["sections_per_chapter"],
              "chapters": chapters,
              "estimated_words": est_words,
              "estimated_images": est_images,
              "estimated_audio_minutes": est_audio_min,
          },
      )

  def start_book_and_audiobook_production(
      self,
      book_id: str,
      generate_text: bool = True,
      generate_images: str = "auto",
      generate_audio: bool = True,
      voice_name: str = "Kore",
      narration_style: str = "auto",
      detail_level: str = "",
      human_confirmed: bool = False,
      run_sync: bool = False,
      tool_context: Any = None,
  ) -> dict[str, Any]:
    """Starts full-book prose drafting, quality evaluation, illustration, and audiobook generation.

    **Human-in-the-Loop (HITL) Gate:** Because generating full manuscripts,
    Imagen 3 illustrations, and Cloud TTS audio consumes cloud quota and storage,
    this tool pauses and returns `status="confirmation_required"` (and invokes
    ADK `tool_context.request_confirmation`) unless explicit human confirmation
    has been granted.

    Args:
      book_id: UUID of the outlined book to produce.
      generate_text: Generate full chapter text and compiled Markdown manuscript.
      generate_images: Illustration policy: ``auto``, ``yes``, or ``no``.
      generate_audio: Synthesize per-chapter MP3 audio clips stored in GCS.
      voice_name: Cloud TTS narrator voice identifier.
      narration_style: Narration style preset.
      detail_level: Chapter depth preset (``concise``, ``standard``, or ``deep``).
      human_confirmed: Set True ONLY after explicit user confirmation.
      run_sync: Execute synchronously (used in automated tests); False queues async job.
      tool_context: ADK-injected ToolContext supporting `request_confirmation`.

    Returns:
      Structured JSON envelope with `confirmation_required` (HITL pause) or
      queued/completed `job` metadata.
    """
    user_id = _resolve_user_id(tool_context, self._default_user_id)
    t0 = time.perf_counter()
    with self._tracer.start_span(
        "tool.start_book_and_audiobook_production",
        {"user.id": user_id, "book.id": book_id, "hitl.confirmed": human_confirmed},
    ) as span_meta:
      self._logger.log_tool_intent(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="production_pipeline_agent",
          tool_name="start_book_and_audiobook_production",
          tool_args={
              "book_id": book_id,
              "generate_text": generate_text,
              "generate_images": generate_images,
              "generate_audio": generate_audio,
              "human_confirmed": human_confirmed,
          },
      )
      try:
        validated = ProductionRequestInput(
            book_id=book_id,
            generate_text=generate_text,
            generate_images=generate_images,
            generate_audio=generate_audio,
            voice_name=voice_name,
            narration_style=narration_style,
            detail_level=detail_level or "standard",
            human_confirmed=human_confirmed,
        )
      except (ValidationError, ValueError, TypeError) as exc:
        err = error_response(
            error_code="INVALID_PRODUCTION_REQUEST",
            message=f"Production request validation failed: {exc}",
            recovery_guidance="Check book_id, generate_images (auto/yes/no), and narration_style.",
        )
        self._logger.log_tool_outcome(
            trace_id=span_meta["trace_id"],
            span_id=span_meta["span_id"],
            user_id=user_id,
            session_id="",
            agent_name="production_pipeline_agent",
            tool_name="start_book_and_audiobook_production",
            outcome_status="error",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            result_summary=err,
        )
        return err

      book = self._books.get_book(user_id, validated.book_id)
      if book is None:
        err = error_response(
            error_code="BOOK_NOT_FOUND",
            message=f"Cannot start production: book '{validated.book_id}' not found.",
            recovery_guidance="Call `list_user_generated_books` to locate a valid book_id first.",
        )
        self._logger.log_tool_outcome(
            trace_id=span_meta["trace_id"],
            span_id=span_meta["span_id"],
            user_id=user_id,
            session_id="",
            agent_name="production_pipeline_agent",
            tool_name="start_book_and_audiobook_production",
            outcome_status="error",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            result_summary=err,
        )
        return err

      confirmed = validated.human_confirmed or _is_adk_confirmed(tool_context)
      if not confirmed:
        est = self.estimate_book_production_cost(
            book_id=validated.book_id,
            generate_images=validated.generate_images,
            generate_audio=validated.generate_audio,
            tool_context=tool_context,
        ).get("data", {})
        confirmation_id = str(uuid.uuid4())
        action_summary = {
            "action": "start_book_and_audiobook_production",
            "book_id": validated.book_id,
            "title": book["title"],
            "estimate": est,
            "params": validated.model_dump(),
        }
        self._books.save_confirmation(
            user_id,
            {
                "confirmation_id": confirmation_id,
                "status": "PENDING",
                "action": "start_book_and_audiobook_production",
                "summary": action_summary,
                "created_at": _utc_now_iso(),
            },
        )
        # Invoke native ADK ToolContext.request_confirmation when running inside ADK Runner.
        if tool_context is not None and hasattr(tool_context, "request_confirmation"):
          try:
            tool_context.request_confirmation(
                hint=(
                    f"Approve production for '{book['title']}' "
                    f"({est.get('chapters', 0)} chapters, ~{est.get('estimated_audio_minutes', 0)} min audio)?"
                ),
                payload=action_summary,
            )
          except ValueError:
            pass

        self._logger.log(
            "INFO",
            "hitl_confirmation_requested",
            f"Human confirmation required before producing '{book['title']}'.",
            trace_id=span_meta["trace_id"],
            span_id=span_meta["span_id"],
            user_id=user_id,
            agent_name="production_pipeline_agent",
            tool_name="start_book_and_audiobook_production",
            metadata={"confirmation_id": confirmation_id, "book_id": validated.book_id},
        )
        resp = confirmation_required_response(
            message=(
                f"Human approval required before generating '{book['title']}' "
                f"({est.get('chapters', 0)} chapters, ~{est.get('estimated_images', 0)} illustration(s), "
                f"~{est.get('estimated_audio_minutes', 0)} min audio)."
            ),
            confirmation_id=confirmation_id,
            action_summary=action_summary,
        )
        self._logger.log_tool_outcome(
            trace_id=span_meta["trace_id"],
            span_id=span_meta["span_id"],
            user_id=user_id,
            session_id="",
            agent_name="production_pipeline_agent",
            tool_name="start_book_and_audiobook_production",
            outcome_status="confirmation_required",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            result_summary={"confirmation_id": confirmation_id},
        )
        return resp

      job = self._runner.start_production_job(
          user_id=user_id,
          book_id=validated.book_id,
          generate_text=validated.generate_text,
          generate_images=validated.generate_images,
          generate_audio=validated.generate_audio,
          voice_name=validated.voice_name,
          narration_style=validated.narration_style,
          detail_level=detail_level or str(book.get("detail_level") or validated.detail_level),
          run_sync=run_sync,
          gcp_project_id=str(getattr(tool_context, "gcp_project_id", "") or ""),
          gcp_access_token=str(getattr(tool_context, "gcp_access_token", "") or ""),
      )
      res = ok_response(
          message=f"Production job '{job['job_id']}' started for '{book['title']}' ({job['status']}).",
          data={"job": job},
      )
      self._logger.log_tool_outcome(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="production_pipeline_agent",
          tool_name="start_book_and_audiobook_production",
          outcome_status="success",
          latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
          result_summary={"job_id": job["job_id"], "job_status": job["status"]},
      )
      return res

  @staticmethod
  def build_progress_card(job: dict[str, Any], book: dict[str, Any] | None) -> dict[str, Any]:
    """Builds a structured UI smart card summarizing active or completed production progress."""
    chapters_raw = (book or {}).get("chapters", [])
    total_ch = int(job.get("total_chapters") or len(chapters_raw) or 0)
    done_ch = int(job.get("completed_chapters") or sum(1 for c in chapters_raw if c.get("status") == "READY"))
    total_sec = int(job.get("total_sections") or 0)
    done_sec = int(job.get("completed_sections") or 0)
    status = str(job.get("status") or "QUEUED")
    if status == "COMPLETED":
      pct = 100
    elif total_sec > 0:
      # Weight drafting sections ~75% and remaining chapter finalization/audio ~25%
      sec_ratio = min(1.0, done_sec / total_sec)
      ch_ratio = min(1.0, done_ch / max(1, total_ch))
      pct = min(99, int(round(sec_ratio * 70 + ch_ratio * 30)))
    elif total_ch > 0:
      pct = min(99, int(round((done_ch / total_ch) * 100)))
    else:
      pct = 0

    ch_items: list[dict[str, Any]] = []
    text_ready = False
    audio_ready = False
    total_words = 0
    for idx, c in enumerate(chapters_raw, 1):
      has_text = bool(c.get("prose_uri") or c.get("prose"))
      has_audio = bool(c.get("audio_uri"))
      if has_text:
        text_ready = True
      if has_audio:
        audio_ready = True
      wc = int(c.get("word_count") or 0)
      total_words += wc
      ch_items.append({
          "order": int(c.get("order") or idx),
          "chapter_id": str(c.get("chapter_id") or ""),
          "title": str(c.get("title") or f"Chapter {idx}"),
          "status": str(c.get("status") or "OUTLINED"),
          "stage": str(c.get("stage") or "PENDING"),
          "word_count": wc,
          "section_count": int(c.get("section_count") or 0),
          "tts_chunk_count": int(c.get("tts_chunk_count") or 0),
          "has_text": has_text,
          "has_audio": has_audio,
      })

    return {
        "type": "production_progress_card",
        "job_id": str(job.get("job_id") or ""),
        "book_id": str(job.get("book_id") or (book or {}).get("book_id") or ""),
        "book_title": str((book or {}).get("title") or "Untitled Book"),
        "status": status,
        "dispatch_mode": str(job.get("dispatch_mode") or ""),
        "detail_level": str(job.get("detail_level") or (book or {}).get("detail_level") or "standard"),
        "current_step": str(job.get("current_step") or ""),
        "progress_pct": pct,
        "completed_chapters": done_ch,
        "total_chapters": total_ch,
        "completed_sections": done_sec,
        "total_sections": total_sec,
        "total_word_count": int((book or {}).get("total_word_count") or total_words),
        "text_ready": text_ready,
        "audio_ready": audio_ready,
        "chapters": ch_items,
        "error": str(job.get("error") or ""),
        "updated_at": str(job.get("updated_at") or ""),
    }

  def check_production_job_status(
      self,
      job_id: str = "",
      tool_context: Any = None,
  ) -> dict[str, Any]:
    """Checks live background production progress, per-chapter status, and export readiness.

    If ``job_id`` is omitted or empty, automatically returns the user's most
    recent active (or latest finished) production job along with a structured
    ``progress_card`` payload for rendering in the chat UI.

    Args:
      job_id: Optional production job UUID. Leave empty to inspect the latest/active job.
      tool_context: ADK-injected ToolContext providing authenticated user_id.

    Returns:
      Structured JSON envelope with live ``job`` metadata and ``progress_card``.
    """
    user_id = _resolve_user_id(tool_context, self._default_user_id)
    cleaned_id = str(job_id or "").strip()
    with self._tracer.start_span(
        "tool.check_production_job_status", {"user.id": user_id, "job.id": cleaned_id or "latest"}
    ):
      job: dict[str, Any] | None = None
      if cleaned_id:
        job = self._books.get_job(user_id, cleaned_id)
      else:
        recent = self._books.list_jobs(user_id, limit=5)
        job = next((j for j in recent if j.get("status") in ("QUEUED", "RUNNING")), None)
        if job is None and recent:
          job = recent[0]
      if job is None:
        return error_response(
            error_code="JOB_NOT_FOUND",
            message=(
                f"No production job found with job_id='{cleaned_id}'."
                if cleaned_id
                else "No production jobs have been started yet."
            ),
            recovery_guidance="Start production on an outlined book first, or call `list_user_generated_books`.",
        )
      book = self._books.get_book(user_id, str(job.get("book_id") or ""))
      card = self.build_progress_card(job, book)
      return ok_response(
          message=(
              f"'{card['book_title']}' is {card['status']} ({card['progress_pct']}%): "
              f"{card['completed_chapters']}/{card['total_chapters']} chapters, "
              f"{card['completed_sections']}/{card['total_sections']} sections — {card['current_step']}."
          ),
          data={"job": job, "progress_card": card},
      )

  def delete_book_from_library(
      self,
      book_id: str,
      human_confirmed: bool = False,
      tool_context: Any = None,
  ) -> dict[str, Any]:
    """Permanently deletes a book and all associated GCS manuscripts, images, and audio clips.

    **Human-in-the-Loop (HITL) Gate:** Because deletion is irreversible, this tool
    always pauses for explicit human confirmation unless `human_confirmed=True`
    (or ADK `ToolConfirmation.confirmed` is True).

    Args:
      book_id: UUID of the book to delete permanently.
      human_confirmed: Set True ONLY after explicit user approval.
      tool_context: ADK-injected ToolContext supporting `request_confirmation`.

    Returns:
      Structured JSON envelope indicating `confirmation_required` or deletion counts.
    """
    user_id = _resolve_user_id(tool_context, self._default_user_id)
    t0 = time.perf_counter()
    with self._tracer.start_span(
        "tool.delete_book_from_library", {"user.id": user_id, "book.id": book_id}
    ) as span_meta:
      self._logger.log_tool_intent(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="production_pipeline_agent",
          tool_name="delete_book_from_library",
          tool_args={"book_id": book_id, "human_confirmed": human_confirmed},
      )
      try:
        validated = DeleteBookInput(book_id=book_id, human_confirmed=human_confirmed)
      except (ValidationError, ValueError) as exc:
        return error_response(
            error_code="INVALID_DELETE_REQUEST",
            message=str(exc),
            recovery_guidance="Provide a valid book_id from `list_user_generated_books`.",
        )

      book = self._books.get_book(user_id, validated.book_id)
      if book is None:
        return error_response(
            error_code="BOOK_NOT_FOUND",
            message=f"Book '{validated.book_id}' was not found.",
            recovery_guidance="Call `list_user_generated_books` to check existing book IDs.",
        )

      confirmed = validated.human_confirmed or _is_adk_confirmed(tool_context)
      if not confirmed:
        confirmation_id = str(uuid.uuid4())
        summary = {
            "action": "delete_book_from_library",
            "book_id": validated.book_id,
            "title": book["title"],
            "chapters": len(book.get("chapters", [])),
        }
        self._books.save_confirmation(
            user_id,
            {
                "confirmation_id": confirmation_id,
                "status": "PENDING",
                "action": "delete_book_from_library",
                "summary": summary,
                "created_at": _utc_now_iso(),
            },
        )
        if tool_context is not None and hasattr(tool_context, "request_confirmation"):
          try:
            tool_context.request_confirmation(
                hint=f"Permanently delete '{book['title']}' and all stored images/audio?",
                payload=summary,
            )
          except ValueError:
            pass
        self._logger.log(
            "INFO",
            "hitl_confirmation_requested",
            f"Human confirmation required before deleting '{book['title']}'.",
            trace_id=span_meta["trace_id"],
            span_id=span_meta["span_id"],
            user_id=user_id,
            agent_name="production_pipeline_agent",
            tool_name="delete_book_from_library",
            metadata={"confirmation_id": confirmation_id, "book_id": validated.book_id},
        )
        return confirmation_required_response(
            message=f"Confirm permanent deletion of '{book['title']}' and all GCS artifacts.",
            confirmation_id=confirmation_id,
            action_summary=summary,
        )

      artifacts_deleted = self._artifacts.delete_book_artifacts(user_id, validated.book_id)
      self._books.delete_book(user_id, validated.book_id)
      res = ok_response(
          message=f"Deleted '{book['title']}' and {artifacts_deleted} stored artifact file(s).",
          data={"book_id": validated.book_id, "artifacts_deleted": artifacts_deleted},
      )
      self._logger.log_tool_outcome(
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          session_id="",
          agent_name="production_pipeline_agent",
          tool_name="delete_book_from_library",
          outcome_status="success",
          latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
          result_summary={"book_id": validated.book_id, "artifacts_deleted": artifacts_deleted},
      )
      return res
