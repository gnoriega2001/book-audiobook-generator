"""Long-running deterministic book & audiobook production pipeline.

Executes full-length chapter generation without short summaries:
1. Selects model tier, section count, and TTS batch size for target depth
   (``concise`` / ``standard`` / ``deep``).
2. Deterministically decomposes each chapter into explicit, non-overlapping
   sections and drafts ONE section per LLM API call with a rolling continuity
   ledger (prior section summaries + trailing paragraph + reserved future titles).
3. Saves both full plain text / Markdown AND a structured JSON TTS manifest
   pre-chunked within TTS payload limits.
4. Synthesizes audio a few chunks at a time, inserts inter-section pauses,
   stitches chunks into a single chapter MP3/WAV, and uploads to the Library.
5. Dispatches as a long-running Cloud Run v2 Job (up to 60 min, zero HTTP
   timeouts) on GCP when ``CLOUD_RUN_JOB_NAME`` is configured, falling back to
   per-chapter Cloud Tasks or a local background pool.

Storage layout under the authenticated user's profile:
``users/<user_hash>/books/<book_id>/chapters/{idx:02d}_{slug}.md``
``users/<user_hash>/books/<book_id>/chapters/{idx:02d}_{slug}.txt``
``users/<user_hash>/books/<book_id>/chapters/{idx:02d}_{slug}_tts.json``
``users/<user_hash>/books/<book_id>/images/{idx:02d}_{slug}.{png|jpg|svg}``
``users/<user_hash>/books/<book_id>/audio/{idx:02d}_{slug}.{mp3|wav}``
``users/<user_hash>/books/<book_id>/manuscripts/{book_slug}.md``
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import tempfile
import time
from typing import Any
import uuid

from book_studio_agent.config import DEFAULT_VOICE_NAME, StudioConfig
from book_studio_agent.media.chunking import (
    build_deterministic_section_plan,
    build_section_drafting_prompt,
    build_section_planner_prompt,
    build_tts_chunk_manifest,
    select_drafting_strategy,
    summarize_section_for_ledger,
)
from book_studio_agent.media.vertex_clients import (
    VertexMediaClients,
    clean_narration_text,
    evaluate_chapter_quality,
)
from book_studio_agent.observability.logging_setup import StructuredTelemetryLogger
from book_studio_agent.observability.tracing import DistributedTracer
from book_studio_agent.storage.interfaces import BookStateStore, MediaArtifactStore


CHAPTER_LEASE_SECONDS = 900
DEFAULT_TASK_MAX_ATTEMPTS = 4


def _utc_now() -> datetime:
  return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
  return _utc_now().isoformat()


def _slugify(text: str) -> str:
  return (re.sub(r"[^a-zA-Z0-9]+", "_", text.strip().lower()).strip("_") or "chapter")[:36]


class BookProductionRunner:
  """Executes long-running chunked book & audiobook production on Cloud Run Jobs, Cloud Tasks, or locally."""

  def __init__(
      self,
      *,
      state_store: BookStateStore,
      artifact_store: MediaArtifactStore,
      media_clients: VertexMediaClients,
      logger: StructuredTelemetryLogger,
      tracer: DistributedTracer,
      config: StudioConfig | None = None,
      max_workers: int = 2,
      cloud_run_job_trigger: Any = None,
  ) -> None:
    self._state = state_store
    self._artifacts = artifact_store
    self._media = media_clients
    self._logger = logger
    self._tracer = tracer
    self._config = config or StudioConfig.from_env()
    self._pool = ThreadPoolExecutor(max_workers=max_workers)
    self._cloud_run_job_trigger = cloud_run_job_trigger

  def _trigger_cloud_run_job(self, payload: dict[str, Any]) -> str:
    """Triggers a long-running Cloud Run v2 Job execution with per-job env overrides."""
    job_name = self._config.cloud_run_job_name
    if not job_name:
      raise RuntimeError("CLOUD_RUN_JOB_NAME is not configured.")
    if self._cloud_run_job_trigger is not None:
      return str(self._cloud_run_job_trigger(job_name, payload))

    from google.cloud import run_v2  # type: ignore[import-not-found]

    client = run_v2.JobsClient()
    env_vars = [
        run_v2.EnvVar(name="JOB_USER_ID", value=str(payload["user_id"])),
        run_v2.EnvVar(name="JOB_BOOK_ID", value=str(payload["book_id"])),
        run_v2.EnvVar(name="JOB_ID", value=str(payload["job_id"])),
        run_v2.EnvVar(
            name="JOB_OPTIONS_JSON",
            value=json.dumps({
                "generate_text": bool(payload.get("generate_text", True)),
                "generate_images": str(payload.get("generate_images", "auto")),
                "generate_audio": bool(payload.get("generate_audio", True)),
                "voice_name": str(payload.get("voice_name", DEFAULT_VOICE_NAME)),
                "narration_style": str(payload.get("narration_style", "auto")),
                "detail_level": str(payload.get("detail_level", "standard")),
            }),
        ),
    ]
    req = run_v2.RunJobRequest(
        name=job_name,
        overrides=run_v2.RunJobRequest.Overrides(
            container_overrides=[
                run_v2.RunJobRequest.Overrides.ContainerOverride(env=env_vars)
            ]
        ),
    )
    operation = client.run_job(request=req)
    meta = getattr(operation, "metadata", None)
    return str(getattr(meta, "name", None) or job_name)

  def _enqueue_chapter_task(self, payload: dict[str, Any]) -> None:
    """Enqueues an OIDC-authenticated per-chapter Cloud Task (raises if misconfigured)."""
    queue_path = self._config.cloud_tasks_queue_path
    worker_url = self._config.cloud_run_service_url
    sa_email = self._config.cloud_tasks_service_account
    if not (queue_path and worker_url and sa_email):
      raise RuntimeError(
          "Cloud Tasks dispatch misconfigured: CLOUD_TASKS_QUEUE_PATH, "
          "CLOUD_RUN_SERVICE_URL (worker URL), and CLOUD_TASKS_SERVICE_ACCOUNT are required."
      )
    from google.cloud import tasks_v2  # type: ignore[import-not-found]

    client = tasks_v2.CloudTasksClient()
    task = {
        "http_request": {
            "http_method": tasks_v2.HttpMethod.POST,
            "url": f"{worker_url}/internal/tasks/chapter",
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(payload).encode("utf-8"),
            "oidc_token": {
                "service_account_email": sa_email,
                "audience": worker_url,
            },
        }
    }
    client.create_task(request={"parent": queue_path, "task": task})

  def start_production_job(
      self,
      *,
      user_id: str,
      book_id: str,
      generate_text: bool = True,
      generate_images: str = "auto",
      generate_audio: bool = True,
      voice_name: str = DEFAULT_VOICE_NAME,
      narration_style: str = "auto",
      detail_level: str = "",
      run_sync: bool = False,
      gcp_project_id: str = "",
      gcp_access_token: str = "",
  ) -> dict[str, Any]:
    existing = self._state.find_active_job_for_book(user_id, book_id)
    if existing is not None:
      return existing

    book = self._state.get_book(user_id, book_id)
    chapters = (book or {}).get("chapters", [])
    resolved_detail = (
        str(detail_level or (book or {}).get("detail_level") or "standard").strip().lower()
    )
    strategy = select_drafting_strategy(
        detail_level=resolved_detail,
        doc_type=str((book or {}).get("doc_type") or "book"),
        chapter_count=len(chapters) or 4,
    )
    job_id = str(uuid.uuid4())
    job = {
        "job_id": job_id,
        "user_id": user_id,
        "book_id": book_id,
        "status": "QUEUED",
        "dispatch_mode": "local_pool",
        "detail_level": strategy["detail_level"],
        "sections_per_chapter": strategy["sections_per_chapter"],
        "drafting_model": self._config.resolve_model(strategy["model_role"]),
        "current_step": (
            f"Queued ({strategy['detail_level']} depth: "
            f"{strategy['sections_per_chapter']} sections/chapter)"
        ),
        "completed_chapters": 0,
        "failed_chapters": 0,
        "total_chapters": len(chapters),
        "completed_sections": 0,
        "total_sections": len(chapters) * strategy["sections_per_chapter"],
        "quality_reports": [],
        "error": "",
        "created_at": _utc_now_iso(),
        "updated_at": _utc_now_iso(),
    }
    self._state.save_job(user_id, job)

    if not run_sync and self._config.app_env == "gcp":
      # Primary GCP path: trigger long-running Cloud Run v2 Job (up to 60 min, zero HTTP timeout).
      if self._config.cloud_run_job_name:
        try:
          exec_name = self._trigger_cloud_run_job({
              "user_id": user_id,
              "job_id": job_id,
              "book_id": book_id,
              "generate_text": generate_text,
              "generate_images": generate_images,
              "generate_audio": generate_audio,
              "voice_name": voice_name,
              "narration_style": narration_style,
              "detail_level": strategy["detail_level"],
          })
          self._state.mutate_job_atomic(
              user_id,
              job_id,
              lambda j: {
                  **j,
                  "dispatch_mode": "cloud_run_job",
                  "cloud_run_execution": exec_name,
                  "current_step": "Dispatched to long-running Cloud Run Job",
              },
          )
          self._logger.log(
              "INFO",
              "cloud_run_job_dispatched",
              f"Triggered Cloud Run Job execution for job {job_id}.",
              user_id=user_id,
              metadata={
                  "job_id": job_id,
                  "book_id": book_id,
                  "execution": exec_name,
                  "detail_level": strategy["detail_level"],
              },
          )
          return self._state.get_job(user_id, job_id) or job
        except Exception as exc:
          job["status"] = "FAILED"
          job["error"] = f"Cloud Run Job dispatch failed ({type(exc).__name__})."
          self._state.save_job(user_id, job)
          self._logger.log(
              "ERROR",
              "production_failed",
              f"Failed to trigger Cloud Run Job for {job_id} ({type(exc).__name__}).",
              user_id=user_id,
              metadata={"job_id": job_id, "book_id": book_id},
          )
          raise

      # Secondary GCP path: per-chapter Cloud Tasks worker dispatch.
      try:
        for ch in chapters:
          self._enqueue_chapter_task({
              "user_id": user_id,
              "job_id": job_id,
              "book_id": book_id,
              "chapter_id": ch["chapter_id"],
              "generate_text": generate_text,
              "generate_images": generate_images,
              "generate_audio": generate_audio,
              "voice_name": voice_name,
              "narration_style": narration_style,
              "detail_level": strategy["detail_level"],
          })
        self._state.mutate_job_atomic(
            user_id,
            job_id,
            lambda j: {**j, "dispatch_mode": "cloud_tasks"},
        )
      except Exception as exc:
        job["status"] = "FAILED"
        job["error"] = f"Task dispatch failed ({type(exc).__name__})."
        self._state.save_job(user_id, job)
        self._logger.log(
            "ERROR",
            "production_failed",
            f"Failed to enqueue Cloud Tasks for job {job_id} ({type(exc).__name__}).",
            user_id=user_id,
            metadata={"job_id": job_id, "book_id": book_id},
        )
        raise
      return self._state.get_job(user_id, job_id) or job

    def _run() -> None:
      self.execute_job_end_to_end(
          user_id=user_id,
          job_id=job_id,
          book_id=book_id,
          generate_text=generate_text,
          generate_images=generate_images,
          generate_audio=generate_audio,
          voice_name=voice_name,
          narration_style=narration_style,
          detail_level=strategy["detail_level"],
          gcp_project_id=gcp_project_id,
          gcp_access_token=gcp_access_token,
      )

    if run_sync:
      _run()
    else:
      self._pool.submit(_run)
    return self._state.get_job(user_id, job_id) or job

  def _claim_chapter_lease(
      self, user_id: str, book_id: str, chapter_id: str
  ) -> tuple[str, dict[str, Any] | None, int, dict[str, Any] | None]:
    """Atomically claims a chapter lease; returns (outcome, chapter_copy, order, book_copy)."""
    outcome: dict[str, Any] = {"state": "missing", "ch": None, "idx": 0}

    def _mutate(book: dict[str, Any]) -> dict[str, Any] | None:
      chapters = book.get("chapters", [])
      idx = next((i + 1 for i, c in enumerate(chapters) if c["chapter_id"] == chapter_id), 0)
      if idx == 0:
        outcome["state"] = "missing"
        return None
      ch = chapters[idx - 1]
      if ch.get("status") == "READY":
        outcome["state"] = "ready"
        outcome["ch"] = dict(ch)
        outcome["idx"] = idx
        return None
      lease_str = str(ch.get("lease_expires_at") or "")
      if ch.get("stage") == "LEASED" and lease_str:
        try:
          if datetime.fromisoformat(lease_str) > _utc_now():
            outcome["state"] = "leased"
            outcome["idx"] = idx
            return None
        except ValueError:
          pass
      ch["stage"] = "LEASED"
      ch["lease_expires_at"] = (_utc_now() + timedelta(seconds=CHAPTER_LEASE_SECONDS)).isoformat()
      outcome["state"] = "claimed"
      outcome["ch"] = dict(ch)
      outcome["idx"] = idx
      return book

    updated_book = self._state.mutate_book_atomic(user_id, book_id, _mutate)
    return outcome["state"], outcome["ch"], outcome["idx"], updated_book

  def _patch_chapter(
      self,
      user_id: str,
      book_id: str,
      chapter_id: str,
      patch: dict[str, Any],
      clear_keys: tuple[str, ...] = (),
  ) -> dict[str, Any] | None:
    def _mutate(book: dict[str, Any]) -> dict[str, Any] | None:
      for c in book.get("chapters", []):
        if c["chapter_id"] == chapter_id:
          c.update(patch)
          for k in clear_keys:
            c.pop(k, None)
          return book
      return None

    return self._state.mutate_book_atomic(user_id, book_id, _mutate)

  def _update_job_step(self, user_id: str, job_id: str, step_text: str, extra: dict[str, Any] | None = None) -> None:
    def _mut(j: dict[str, Any]) -> dict[str, Any]:
      out = {**j, "status": "RUNNING", "current_step": step_text}
      if extra:
        out.update(extra)
      return out

    self._state.mutate_job_atomic(user_id, job_id, _mut)

  def execute_single_chapter(
      self,
      *,
      user_id: str,
      job_id: str,
      book_id: str,
      chapter_id: str,
      generate_text: bool = True,
      generate_images: str = "auto",
      generate_audio: bool = True,
      voice_name: str = DEFAULT_VOICE_NAME,
      narration_style: str = "auto",
      detail_level: str = "",
      retry_count: int = 0,
      max_attempts: int = DEFAULT_TASK_MAX_ATTEMPTS,
      force_rewrite: bool = False,
      gcp_project_id: str = "",
      gcp_access_token: str = "",
  ) -> dict[str, Any]:
    """Deterministically chunks, drafts 1-API-call-per-section, creates TTS JSON, and stitches audio."""
    job_snap = self._state.get_job(user_id, job_id)
    if job_snap is None:
      raise KeyError("Job not found.")

    state, ch, idx, book = self._claim_chapter_lease(user_id, book_id, chapter_id)
    if state == "missing":
      raise KeyError(f"Chapter '{chapter_id}' not found.")
    if state == "ready":
      self._finalize_if_all_terminal(user_id, job_id, book_id)
      return {"status": "skipped_already_ready", "chapter_id": chapter_id}
    if state == "leased" or ch is None or book is None:
      return {"status": "already_leased", "chapter_id": chapter_id}

    ch_title = ch["title"]
    all_chapters = book.get("chapters", [])
    total_ch = len(all_chapters)
    all_ch_titles = [str(c.get("title", "")) for c in all_chapters]
    resolved_detail = str(
        detail_level or job_snap.get("detail_level") or book.get("detail_level") or "standard"
    ).strip().lower()
    strategy = select_drafting_strategy(
        detail_level=resolved_detail,
        doc_type=str(book.get("doc_type") or "book"),
        chapter_count=total_ch,
    )
    draft_role = str(strategy["model_role"])
    draft_model = self._config.resolve_model(draft_role)
    thinking_level = str(strategy["thinking_level"])

    style_guide = book.get("visual_style_guide") or "Clean editorial vector diagrams"
    audience = book.get("target_audience") or "General technical readers"
    slug = _slugify(ch_title)

    self._update_job_step(
        user_id,
        job_id,
        f"Chapter {idx}/{total_ch}: Planning {strategy['sections_per_chapter']} non-overlapping sections ({draft_model})",
    )

    try:
      # Stage A: Deterministic Section Planning + 1-API-Call-Per-Section Sequential Drafting
      prose_uri = str(ch.get("prose_uri") or "")
      section_records: list[dict[str, Any]] = []

      if prose_uri and not force_rewrite:
        prose_text = self._artifacts.get_text_artifact(prose_uri)
        existing_secs = ch.get("sections") or []
        if existing_secs:
          section_records = [dict(s) for s in existing_secs]
        else:
          section_records = [{
              "section_index": 1,
              "title": ch_title,
              "prose": prose_text,
              "spoken_text": clean_narration_text(prose_text),
          }]
      elif not generate_text:
        prose_text = str(ch.get("summary") or f"Chapter {idx}: {ch_title}")
        section_records = [{
            "section_index": 1,
            "title": ch_title,
            "prose": prose_text,
            "spoken_text": clean_narration_text(prose_text),
        }]
      else:
        # Stage A1: Build deterministic section blueprint (optional LLM refinement with deterministic fallback).
        llm_plan_text = ""
        if self._media.has_live_vertex(
            gcp_project_id=gcp_project_id, gcp_access_token=gcp_access_token
        ):
          try:
            plan_res = self._media.generate_text(
                role="fast_utility",
                prompt=build_section_planner_prompt(
                    book_title=book["title"],
                    thesis=str(book.get("thesis") or ""),
                    audience=audience,
                    doc_type=str(book.get("doc_type") or "book"),
                    chapter_index=idx,
                    total_chapters=total_ch,
                    chapter_title=ch_title,
                    chapter_summary=str(ch.get("summary") or ""),
                    all_chapter_titles=all_ch_titles,
                    sections_per_chapter=int(strategy["sections_per_chapter"]),
                ),
                user_id=user_id,
                fallback_text="",
                gcp_project_id=gcp_project_id,
                gcp_access_token=gcp_access_token,
            )
            llm_plan_text = plan_res.get("text", "")
          except Exception:
            llm_plan_text = ""

        section_plan = build_deterministic_section_plan(
            chapter_index=idx,
            total_chapters=total_ch,
            chapter_title=ch_title,
            chapter_summary=str(ch.get("summary") or ""),
            detail_level=resolved_detail,
            doc_type=str(book.get("doc_type") or "book"),
            chapter_count=total_ch,
            llm_sections_json=llm_plan_text,
        )

        # Stage A2: Draft ONE section per API call with rolling anti-overlap context ledger.
        covered_summaries: list[str] = []
        previous_tail = ""
        drafted_markdown_parts: list[str] = [f"## Chapter {idx}: {ch_title}"]

        for sec in section_plan:
          s_idx = int(sec["section_index"])
          s_tot = int(sec["total_sections"])
          s_title = str(sec["title"])
          self._update_job_step(
              user_id,
              job_id,
              f"Chapter {idx}/{total_ch} · Drafting Section {s_idx}/{s_tot}: {s_title} ({draft_model})",
          )

          fallback_sec_prose = (
              f"### {s_title}\n\n"
              f"Designed specifically for {audience}, this section of '{ch_title}' focuses "
              f"exclusively on {sec['objective']} Within the broader narrative of '{book['title']}', "
              f"we unpack the underlying principles step by step, illustrate concrete architectural "
              f"and practical decisions, and establish clear boundaries so this material builds "
              f"directly upon prior sections without repeating earlier concepts."
          )
          sec_prompt = build_section_drafting_prompt(
              book_title=book["title"],
              thesis=str(book.get("thesis") or ""),
              audience=audience,
              doc_type=str(book.get("doc_type") or "book"),
              chapter_index=idx,
              total_chapters=total_ch,
              chapter_title=ch_title,
              chapter_summary=str(ch.get("summary") or ""),
              all_chapter_titles=all_ch_titles,
              section_spec=sec,
              covered_section_summaries=covered_summaries,
              previous_section_tail=previous_tail,
          )
          sec_res = self._media.generate_text(
              role=draft_role,
              prompt=sec_prompt,
              user_id=user_id,
              fallback_text=fallback_sec_prose,
              gcp_project_id=gcp_project_id,
              gcp_access_token=gcp_access_token,
              thinking_level_override=thinking_level,
          )
          sec_prose = sec_res["text"].strip()
          if not sec_prose.startswith("###"):
            sec_prose = f"### {s_title}\n\n{sec_prose}"

          drafted_markdown_parts.append(sec_prose)
          covered_summaries.append(summarize_section_for_ledger(s_title, sec_prose))
          previous_tail = sec_prose[-480:]

          section_records.append({
              "section_index": s_idx,
              "title": s_title,
              "word_count": len(sec_prose.split()),
              "spoken_text": clean_narration_text(sec_prose),
              "status": "DRAFTED",
          })

          # Checkpoint section progress in job metadata so UI polling shows real-time updates.
          self._state.mutate_job_atomic(
              user_id,
              job_id,
              lambda j: {
                  **j,
                  "completed_sections": int(j.get("completed_sections", 0)) + 1,
              },
          )

        prose_text = "\n\n".join(drafted_markdown_parts)
        prose_uri = self._artifacts.put_artifact(
            user_id=user_id,
            book_id=book_id,
            relative_path=f"chapters/{idx:02d}_{slug}.md",
            data=prose_text.encode("utf-8"),
            content_type="text/markdown; charset=utf-8",
        )
        self._patch_chapter(
            user_id,
            book_id,
            chapter_id,
            {
                "prose_uri": prose_uri,
                "prose_preview": prose_text[:280],
                "word_count": len(prose_text.split()),
                "section_count": len(section_records),
                "sections_meta": [
                    {"section_index": s["section_index"], "title": s["title"], "word_count": s.get("word_count", 0)}
                    for s in section_records
                ],
                "detail_level": resolved_detail,
                "drafting_model": draft_model,
                "stage": "DRAFTED",
            },
            clear_keys=("prose",),
        )

      # Stage B: Plain-Text Spoken Script + Structured TTS-Ready JSON Chunk Manifest
      self._update_job_step(
          user_id,
          job_id,
          f"Chapter {idx}/{total_ch} · Building plain-text script & TTS JSON chunks",
      )
      spoken_uri = str(ch.get("spoken_script_uri") or "")
      tts_manifest_uri = str(ch.get("tts_manifest_uri") or "")

      if spoken_uri and tts_manifest_uri and not force_rewrite:
        spoken_script = self._artifacts.get_text_artifact(spoken_uri)
        tts_manifest = json.loads(self._artifacts.get_text_artifact(tts_manifest_uri))
      else:
        # Clean each section for spoken narration (lightweight LLM polish per section when live, deterministic fallback).
        adapted_sections: list[dict[str, Any]] = []
        for s_rec in section_records:
          raw_spoken = str(s_rec.get("spoken_text") or "")
          if self._media.has_live_vertex(
              gcp_project_id=gcp_project_id, gcp_access_token=gcp_access_token
          ) and len(raw_spoken) > 80:
            try:
              adapt_res = self._media.generate_text(
                  role="fast_utility",
                  prompt=(
                      "Convert the following book section into smooth, verbatim-faithful spoken "
                      "audiobook narration. Preserve ALL depth, examples, and length (do NOT "
                      "summarize or shorten); only strip Markdown formatting, raw symbols, or URLs:\n\n"
                      f"{raw_spoken}"
                  ),
                  user_id=user_id,
                  fallback_text=raw_spoken,
                  gcp_project_id=gcp_project_id,
                  gcp_access_token=gcp_access_token,
              )
              cleaned_sec = clean_narration_text(adapt_res["text"])
              # Guard against accidental LLM summarization (<60% of original length).
              if len(cleaned_sec) < int(len(raw_spoken) * 0.6):
                cleaned_sec = clean_narration_text(raw_spoken)
            except Exception:
              cleaned_sec = clean_narration_text(raw_spoken)
          else:
            cleaned_sec = clean_narration_text(raw_spoken)
          adapted_sections.append({**s_rec, "spoken_text": cleaned_sec})

        spoken_script = "\n\n".join(
            s["spoken_text"] for s in adapted_sections if s.get("spoken_text")
        )
        tts_manifest = build_tts_chunk_manifest(
            book_id=book_id,
            chapter_id=chapter_id,
            chapter_index=idx,
            chapter_title=ch_title,
            sections=adapted_sections,
            voice_name=voice_name,
            narration_style=narration_style,
            max_chunk_chars=int(strategy["tts_max_chars"]),
        )
        spoken_uri = self._artifacts.put_artifact(
            user_id=user_id,
            book_id=book_id,
            relative_path=f"chapters/{idx:02d}_{slug}.txt",
            data=spoken_script.encode("utf-8"),
            content_type="text/plain; charset=utf-8",
        )
        tts_manifest_uri = self._artifacts.put_artifact(
            user_id=user_id,
            book_id=book_id,
            relative_path=f"chapters/{idx:02d}_{slug}_tts.json",
            data=json.dumps(tts_manifest, indent=2).encode("utf-8"),
            content_type="application/json; charset=utf-8",
        )
        self._patch_chapter(
            user_id,
            book_id,
            chapter_id,
            {
                "spoken_script_uri": spoken_uri,
                "tts_manifest_uri": tts_manifest_uri,
                "tts_chunk_count": int(tts_manifest.get("total_chunks", 0)),
            },
            clear_keys=("spoken_script",),
        )

      # Stage C: Deterministic quality floor critic
      critic = evaluate_chapter_quality(
          chapter_title=ch_title,
          prose=prose_text,
          spoken_script=spoken_script,
          audience=audience,
      )
      critic["word_count"] = len(prose_text.split())
      critic["section_count"] = len(section_records)
      critic["tts_chunk_count"] = int(tts_manifest.get("total_chunks", 0))
      patch: dict[str, Any] = {"quality_critic": critic}

      # Stage D: Natural post-chapter illustration placement
      should_illustrate = (
          generate_images == "yes"
          or (generate_images == "auto" and idx % 2 == 1)
      )
      if should_illustrate and not ch.get("image_uri"):
        self._update_job_step(
            user_id,
            job_id,
            f"Chapter {idx}/{total_ch} · Generating editorial illustration",
        )
        img_bytes, img_mime, img_ext = self._media.generate_illustration(
            title=ch_title,
            prompt=f"Editorial illustration clarifying '{ch_title}' in '{book['title']}'",
            style_guide=style_guide,
            user_id=user_id,
            gcp_project_id=gcp_project_id,
            gcp_access_token=gcp_access_token,
        )
        patch["image_uri"] = self._artifacts.put_artifact(
            user_id=user_id,
            book_id=book_id,
            relative_path=f"images/{idx:02d}_{slug}.{img_ext}",
            data=img_bytes,
            content_type=img_mime,
        )
        patch["image_mime_type"] = img_mime
      patch["stage"] = "ILLUSTRATED"
      self._patch_chapter(user_id, book_id, chapter_id, patch)

      # Stage E: Batched Chunked TTS Synthesis from JSON Manifest + Seamless Audio Stitching
      final_patch: dict[str, Any] = {"stage": "DONE", "status": "READY", "error": ""}
      if generate_audio and not ch.get("audio_uri"):
        def _on_chunk_done(done_n: int, total_n: int, _chunk_idx: int) -> None:
          self._update_job_step(
              user_id,
              job_id,
              f"Chapter {idx}/{total_ch} · Synthesizing & stitching audio chunk {done_n}/{total_n}",
          )

        with tempfile.TemporaryDirectory(prefix="book_ch_tts_") as tmp_dir:
          out_path, audio_mime, audio_ext, duration_sec, audio_mode, completed_manifest = (
              self._media.synthesize_tts_manifest_to_file(
                  manifest=tts_manifest,
                  dest_dir=Path(tmp_dir),
                  stem=f"{idx:02d}_{slug}",
                  batch_size=int(strategy["tts_batch_size"]),
                  user_id=user_id,
                  gcp_project_id=gcp_project_id,
                  gcp_access_token=gcp_access_token,
                  on_chunk_progress=_on_chunk_done,
              )
          )
          audio_uri = self._artifacts.put_artifact_from_file(
              user_id=user_id,
              book_id=book_id,
              relative_path=f"audio/{idx:02d}_{slug}.{audio_ext}",
              file_path=out_path,
              content_type=audio_mime,
          )
          completed_manifest["stitched_audio_uri"] = audio_uri
          completed_manifest["audio_mime_type"] = audio_mime
          self._artifacts.put_artifact(
              user_id=user_id,
              book_id=book_id,
              relative_path=f"chapters/{idx:02d}_{slug}_tts.json",
              data=json.dumps(completed_manifest, indent=2).encode("utf-8"),
              content_type="application/json; charset=utf-8",
          )
          final_patch["audio_uri"] = audio_uri
          final_patch["audio_mime_type"] = audio_mime
          final_patch["duration_sec"] = duration_sec
          final_patch["audio_mode"] = audio_mode
          final_patch["tts_chunk_count"] = int(completed_manifest.get("total_chunks", 0))

      self._patch_chapter(
          user_id, book_id, chapter_id, final_patch, clear_keys=("lease_expires_at",)
      )
      self._state.mutate_job_atomic(
          user_id,
          job_id,
          lambda j: {
              **j,
              "quality_reports": [
                  r for r in j.get("quality_reports", []) if r.get("chapter_title") != ch_title
              ] + [critic],
          },
      )
      self._finalize_if_all_terminal(user_id, job_id, book_id)
      return {"status": "READY", "chapter_id": chapter_id}
    except Exception as exc:
      is_final_attempt = (retry_count + 1) >= max_attempts
      if is_final_attempt:
        self._patch_chapter(
            user_id,
            book_id,
            chapter_id,
            {"stage": "FAILED", "status": "FAILED", "error": type(exc).__name__},
            clear_keys=("lease_expires_at",),
        )
        self._finalize_if_all_terminal(user_id, job_id, book_id)
      else:
        self._patch_chapter(
            user_id,
            book_id,
            chapter_id,
            {"stage": "PENDING", "error": f"Retrying after {type(exc).__name__}"},
            clear_keys=("lease_expires_at",),
        )
      self._logger.log(
          "ERROR" if is_final_attempt else "WARNING",
          "production_failed" if is_final_attempt else "chapter_retry_scheduled",
          f"Chapter {idx} error in job {job_id} ({type(exc).__name__}, attempt {retry_count + 1}/{max_attempts}).",
          user_id=user_id,
          metadata={"job_id": job_id, "book_id": book_id, "chapter_id": chapter_id, "final": is_final_attempt},
      )
      raise

  def _finalize_if_all_terminal(
      self, user_id: str, job_id: str, book_id: str
  ) -> None:
    book = self._state.get_book(user_id, book_id)
    if book is None:
      return
    chapters = book.get("chapters", [])
    ready_count = sum(1 for c in chapters if c.get("status") == "READY")
    failed_count = sum(1 for c in chapters if c.get("status") == "FAILED")

    if ready_count + failed_count < len(chapters):
      self._state.mutate_job_atomic(
          user_id,
          job_id,
          lambda j: {
              **j,
              "completed_chapters": ready_count,
              "failed_chapters": failed_count,
              "total_chapters": len(chapters),
          },
      )
      return

    parts = [
        f"# {book['title']}\n",
        f"**Audience:** {book.get('target_audience', '')}\n",
        f"**Thesis:** {book.get('thesis', '')}\n\n---\n",
    ]
    total_words = 0
    for c in chapters:
      if c.get("prose_uri"):
        try:
          prose = self._artifacts.get_text_artifact(c["prose_uri"])
          total_words += len(prose.split())
          parts.append(f"\n{prose}\n")
        except Exception:
          pass
      if c.get("image_uri"):
        parts.append(f"\n*Illustration:* `{c['image_uri']}`\n")
    manuscript_uri = self._artifacts.put_artifact(
        user_id=user_id,
        book_id=book_id,
        relative_path=f"manuscripts/{_slugify(book['title'])}.md",
        data="\n".join(parts).encode("utf-8"),
        content_type="text/markdown; charset=utf-8",
    )

    book_status = "COMPLETED" if failed_count == 0 else ("PARTIAL_FAILED" if ready_count > 0 else "FAILED")
    job_status = "COMPLETED" if failed_count == 0 else "FAILED"
    step_msg = (
        f"Completed: {ready_count} chapters ({total_words:,} words), TTS manifests & stitched audio saved."
        if failed_count == 0
        else f"Finished with {failed_count} failed chapter(s)."
    )

    latest_book = self._state.mutate_book_atomic(
        user_id,
        book_id,
        lambda b: {
            **b,
            "manuscript_uri": manuscript_uri,
            "total_word_count": total_words,
            "status": book_status,
        },
    )
    latest_job = self._state.mutate_job_atomic(
        user_id,
        job_id,
        lambda j: {
            **j,
            "completed_chapters": ready_count,
            "failed_chapters": failed_count,
            "total_chapters": len(chapters),
            "status": job_status,
            "current_step": step_msg,
        },
    )
    if latest_job and latest_book:
      self._state.complete_job_and_book_atomic(user_id, latest_job, latest_book)

  def execute_job_end_to_end(
      self,
      *,
      user_id: str,
      job_id: str,
      book_id: str,
      generate_text: bool = True,
      generate_images: str = "auto",
      generate_audio: bool = True,
      voice_name: str = DEFAULT_VOICE_NAME,
      narration_style: str = "auto",
      detail_level: str = "standard",
      gcp_project_id: str = "",
      gcp_access_token: str = "",
  ) -> None:
    """Runs every chapter end-to-end (used by Cloud Run v2 Job and local background pool)."""
    t0 = time.perf_counter()
    with self._tracer.start_span(
        "production.book_pipeline",
        {"book.id": book_id, "user.id": user_id, "job.id": job_id, "detail.level": detail_level},
    ) as span_meta:
      book = self._state.get_book(user_id, book_id)
      if book is None:
        self._state.mutate_job_atomic(
            user_id, job_id, lambda j: {**j, "status": "FAILED", "error": "Book not found."}
        )
        return
      for ch in list(book.get("chapters", [])):
        try:
          self.execute_single_chapter(
              user_id=user_id,
              job_id=job_id,
              book_id=book_id,
              chapter_id=ch["chapter_id"],
              generate_text=generate_text,
              generate_images=generate_images,
              generate_audio=generate_audio,
              voice_name=voice_name,
              narration_style=narration_style,
              detail_level=detail_level,
              retry_count=DEFAULT_TASK_MAX_ATTEMPTS - 1,
              max_attempts=DEFAULT_TASK_MAX_ATTEMPTS,
              gcp_project_id=gcp_project_id,
              gcp_access_token=gcp_access_token,
          )
        except Exception:
          continue

      final_job = self._state.get_job(user_id, job_id) or {}
      self._logger.log(
          "INFO" if final_job.get("status") == "COMPLETED" else "ERROR",
          "production_completed" if final_job.get("status") == "COMPLETED" else "production_failed",
          f"Production job {job_id} finished with status '{final_job.get('status', 'UNKNOWN')}'.",
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
          metadata={
              "book_id": book_id,
              "completed_chapters": final_job.get("completed_chapters", 0),
              "failed_chapters": final_job.get("failed_chapters", 0),
              "detail_level": detail_level,
          },
      )

  # Backward-compatible alias
  _execute_job_sequential = execute_job_end_to_end
