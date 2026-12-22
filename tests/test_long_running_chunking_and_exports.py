"""Unit & integration tests for chunked chapter drafting, TTS JSON stitching, Cloud Run Jobs, and exports."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import types as py_types
import unittest
from unittest import mock
import zipfile

from backend.service import BookStudioService
from book_studio_agent.agent import create_runtime
from book_studio_agent.config import StudioConfig
from book_studio_agent.media.chunking import (
    build_deterministic_section_plan,
    build_section_drafting_prompt,
    build_tts_chunk_manifest,
    select_drafting_strategy,
    split_text_for_tts,
)
from book_studio_agent.media.pipeline_runner import BookProductionRunner


class TestLongRunningChunkingAndExports(unittest.TestCase):

  def setUp(self) -> None:
    self._tmp = tempfile.TemporaryDirectory(prefix="book_studio_chunk_exp_")
    cfg = StudioConfig(
        app_env="local",
        local_data_dir=Path(self._tmp.name),
        offline_demo=True,
    )
    self._rt = create_runtime(cfg)
    self._svc = BookStudioService(self._rt)
    self._headers = {"X-Studio-User": "chunk_author"}

  def tearDown(self) -> None:
    self._svc.rt.memory_manager._bg_pool.shutdown(wait=True)
    self._tmp.cleanup()

  def test_strategy_selection_and_anti_overlap_section_plan(self) -> None:
    concise = select_drafting_strategy("concise", "book", 4)
    standard = select_drafting_strategy("standard", "book", 4)
    deep = select_drafting_strategy("deep", "book", 4)

    self.assertEqual(concise["sections_per_chapter"], 3)
    self.assertEqual(concise["model_role"], "fast_utility")
    self.assertEqual(standard["sections_per_chapter"], 5)
    self.assertEqual(standard["model_role"], "production_pro")
    self.assertEqual(deep["sections_per_chapter"], 7)
    self.assertEqual(deep["thinking_level"], "HIGH")

    plan = build_deterministic_section_plan(
        chapter_index=1,
        total_chapters=3,
        chapter_title="Distributed Tracing Fundamentals",
        chapter_summary="Context propagation, spans, and sampling.",
        detail_level="standard",
    )
    self.assertEqual(len(plan), 5)
    self.assertEqual(plan[0]["prior_section_titles"], [])
    self.assertEqual(len(plan[0]["upcoming_section_titles"]), 4)
    self.assertEqual(len(plan[2]["prior_section_titles"]), 2)
    self.assertEqual(len(plan[2]["upcoming_section_titles"]), 2)

    prompt = build_section_drafting_prompt(
        book_title="Observability Engineering",
        thesis="Trace everything clearly.",
        audience="SREs",
        doc_type="technical_guide",
        chapter_index=1,
        total_chapters=3,
        chapter_title="Distributed Tracing Fundamentals",
        chapter_summary="Context propagation and spans.",
        all_chapter_titles=["Distributed Tracing Fundamentals", "Metrics", "Alerts"],
        section_spec=plan[2],
        covered_section_summaries=["Section 1: Covered problem framing."],
        previous_section_tail="In the next section we walk through a concrete service trace.",
    )
    self.assertIn("ALREADY COVERED IN THIS CHAPTER", prompt)
    self.assertIn("Section 1: Covered problem framing.", prompt)
    self.assertIn("UPCOMING SECTIONS (RESERVED", prompt)
    self.assertIn(plan[3]["title"], prompt)

  def test_tts_manifest_chunking_respects_max_chars_and_section_pauses(self) -> None:
    long_sentence = " ".join(["Observability spans track latency accurately."] * 45)
    pieces = split_text_for_tts(long_sentence, max_chars=400)
    self.assertGreater(len(pieces), 3)
    for piece in pieces:
      self.assertLessEqual(len(piece), 400)

    manifest = build_tts_chunk_manifest(
        book_id="b-1",
        chapter_id="c-1",
        chapter_index=1,
        chapter_title="Spans",
        sections=[
            {"section_index": 1, "title": "Intro", "spoken_text": long_sentence},
            {"section_index": 2, "title": "Deep Dive", "spoken_text": "Short closing paragraph."},
        ],
        voice_name="Kore",
        narration_style="documentary",
        max_chunk_chars=400,
    )
    self.assertEqual(manifest["schema_version"], "1.0")
    self.assertEqual(manifest["voice_name"], "Kore")
    self.assertGreater(manifest["total_chunks"], 4)
    sec1_chunks = [c for c in manifest["chunks"] if c["section_index"] == 1]
    self.assertEqual(sec1_chunks[-1]["pause_after_ms"], 450)
    self.assertEqual(sec1_chunks[0]["pause_after_ms"], 160)

  def test_end_to_end_chunked_production_tts_manifest_and_pdf_txt_zip_exports(self) -> None:
    created = self._svc.create_book_direct(
        self._headers,
        {
            "title": "Reliable Multi-Agent Systems",
            "topic_description": "Practical engineering patterns for building durable multi-agent workflows.",
            "target_audience": "Staff platform engineers",
            "doc_type": "technical_guide",
            "detail_level": "concise",
            "chapter_count": 2,
            "generate_text": True,
            "generate_audio": True,
            "image_mode": "auto",
            "voice_name": "Kore",
            "narration_style": "documentary",
        },
    )
    self.assertEqual(created["status"], "success")
    book_id = created["data"]["book"]["book_id"]

    # Request HITL confirmation, approve, and execute full chunked pipeline synchronously.
    hitl = self._svc.request_production_direct(
        self._headers,
        book_id,
        {"detail_level": "concise", "generate_text": True, "generate_audio": True},
    )
    self.assertEqual(hitl["status"], "confirmation_required")
    cid = hitl["data"]["confirmation_id"]

    approved = self._svc.resolve_confirmation(
        self._headers, cid, {"approved": True, "run_sync": True}
    )
    self.assertTrue(approved["approved"])
    job = approved["result"]["data"]["job"]
    self.assertEqual(job["status"], "COMPLETED")
    self.assertEqual(job["completed_chapters"], 2)
    self.assertEqual(job["completed_sections"], 6)  # 2 chapters * 3 concise sections

    hydrated = self._svc.get_book(self._headers, book_id)["book"]
    self.assertEqual(hydrated["status"], "COMPLETED")
    self.assertGreater(hydrated["total_word_count"], 120)

    for ch in hydrated["chapters"]:
      self.assertEqual(ch["section_count"], 3)
      self.assertTrue(ch.get("prose_uri"))
      self.assertTrue(ch.get("spoken_script_uri"))
      self.assertTrue(ch.get("tts_manifest_uri"))
      self.assertTrue(ch.get("audio_uri"))
      manifest_data = json.loads(
          self._rt.artifact_store.get_text_artifact(ch["tts_manifest_uri"])
      )
      self.assertEqual(manifest_data["status"], "COMPLETED")
      self.assertGreaterEqual(manifest_data["total_chunks"], 3)
      self.assertTrue(all(c["status"] == "DONE" for c in manifest_data["chunks"]))

    # Verify Plain Text (.txt) export
    txt_bytes, txt_mime, txt_name = self._svc.export_book(self._headers, book_id, "txt")
    self.assertIn("text/plain", txt_mime)
    self.assertTrue(txt_name.endswith(".txt"))
    txt_str = txt_bytes.decode("utf-8")
    self.assertIn("RELIABLE MULTI-AGENT SYSTEMS", txt_str)
    self.assertIn("TABLE OF CONTENTS", txt_str)

    # Verify PDF (.pdf) export
    pdf_bytes, pdf_mime, pdf_name = self._svc.export_book(self._headers, book_id, "pdf")
    self.assertEqual(pdf_mime, "application/pdf")
    self.assertTrue(pdf_name.endswith(".pdf"))
    self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
    self.assertGreater(len(pdf_bytes), 500)

    # Verify Audiobook ZIP (.zip) export
    zip_bytes, zip_mime, zip_name = self._svc.export_book(self._headers, book_id, "audio.zip")
    self.assertEqual(zip_mime, "application/zip")
    self.assertTrue(zip_name.endswith("_audiobook.zip"))
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
      names = zf.namelist()
      self.assertIn("playlist.m3u", names)
      self.assertIn("audiobook_manifest.json", names)
      audio_entries = [n for n in names if n.endswith((".mp3", ".wav"))]
      manifest_entries = [n for n in names if n.startswith("tts_manifests/") and n.endswith("_tts.json")]
      self.assertEqual(len(audio_entries), 2)
      self.assertEqual(len(manifest_entries), 2)

  def test_gcp_mode_dispatches_cloud_run_job_when_configured(self) -> None:
    dispatched: list[tuple[str, dict]] = []
    gcp_cfg = StudioConfig(
        app_env="gcp",
        gcp_project_id="sandbox-proj",
        gcs_artifacts_bucket="sandbox-bucket",
        cloud_run_job_name="projects/sandbox-proj/locations/us-central1/jobs/book-studio-prod-job",
        allow_unauthenticated_demo=True,
    )
    runner = BookProductionRunner(
        state_store=self._rt.book_store,
        artifact_store=self._rt.artifact_store,
        media_clients=self._rt.media_clients,
        logger=self._rt.logger,
        tracer=self._rt.tracer,
        config=gcp_cfg,
        cloud_run_job_trigger=lambda name, payload: (
            dispatched.append((name, payload)) or f"{name}/executions/exec-001"
        ),
    )
    created = self._svc.create_book_direct(
        self._headers,
        {
            "title": "Cloud Run Job Dispatch Test",
            "topic_description": "Testing long-running Cloud Run Job dispatch contract.",
            "target_audience": "Cloud engineers",
            "detail_level": "deep",
            "chapter_count": 2,
        },
    )
    book_id = created["data"]["book"]["book_id"]
    uid = self._svc._user(self._headers).user_id

    job = runner.start_production_job(
        user_id=uid,
        book_id=book_id,
        detail_level="deep",
        run_sync=False,
    )
    self.assertEqual(len(dispatched), 1)
    self.assertEqual(dispatched[0][0], gcp_cfg.cloud_run_job_name)
    self.assertEqual(dispatched[0][1]["detail_level"], "deep")
    self.assertEqual(job["dispatch_mode"], "cloud_run_job")
    self.assertIn("exec-001", job["cloud_run_execution"])

  def test_jobs_api_bootstrap_and_chat_progress_smart_card(self) -> None:
    created = self._svc.create_book_direct(
        self._headers,
        {
            "title": "Progress Tracking Guide",
            "topic_description": "Verify live progress smart cards and export readiness flags.",
            "target_audience": "Platform builders",
            "detail_level": "concise",
            "chapter_count": 2,
        },
    )
    book_id = created["data"]["book"]["book_id"]
    uid = self._svc._user(self._headers).user_id

    # Initially no jobs; asking progress returns graceful message without card.
    empty_jobs = self._svc.list_jobs(self._headers)
    self.assertEqual(empty_jobs["jobs"], [])
    self.assertEqual(empty_jobs["active_jobs"], [])
    empty_chat = self._svc.chat_turn(
        self._headers, {"session_id": "s-prog", "message": "What is the current production progress?"}
    )
    self.assertIn("check_production_job_status", empty_chat["tool_calls"])
    self.assertIsNone(empty_chat.get("progress_card"))

    # Seed an active RUNNING job with 1 drafted chapter (no audio yet) to verify readiness flags.
    book = self._rt.book_store.get_book(uid, book_id)
    assert book is not None
    book["status"] = "PRODUCING"
    book["chapters"][0]["status"] = "READY"
    book["chapters"][0]["stage"] = "READY"
    book["chapters"][0]["prose_uri"] = "local://ch1.md"
    book["chapters"][0]["word_count"] = 650
    book["chapters"][1]["status"] = "PRODUCING"
    book["chapters"][1]["stage"] = "DRAFTING"
    self._rt.book_store.save_book(uid, book)
    self._rt.book_store.save_job(
        uid,
        {
            "job_id": "job-active-1",
            "book_id": book_id,
            "status": "RUNNING",
            "total_chapters": 2,
            "completed_chapters": 1,
            "total_sections": 6,
            "completed_sections": 4,
            "detail_level": "concise",
            "dispatch_mode": "local_pool",
            "current_step": "Drafting Chapter 2 section 2/3",
            "updated_at": "2026-12-22T18:00:00Z",
        },
    )

    boot = self._svc.get_bootstrap_info(self._headers)
    self.assertEqual(len(boot["active_jobs"]), 1)
    self.assertEqual(boot["active_jobs"][0]["type"], "production_progress_card")

    listed = self._svc.list_jobs(self._headers)
    self.assertEqual(len(listed["active_jobs"]), 1)
    self.assertEqual(listed["jobs"][0]["job_id"], "job-active-1")

    # Ask coordinator via chat (empty job_id auto-picks active job).
    chat_res = self._svc.chat_turn(
        self._headers, {"session_id": "s-prog", "message": "What is the current production progress?"}
    )
    self.assertIn("check_production_job_status", chat_res["tool_calls"])
    card = chat_res.get("progress_card")
    self.assertIsNotNone(card)
    self.assertEqual(card["type"], "production_progress_card")
    self.assertEqual(card["job_id"], "job-active-1")
    self.assertEqual(card["status"], "RUNNING")
    self.assertTrue(card["text_ready"])
    self.assertFalse(card["audio_ready"])
    self.assertGreater(card["progress_pct"], 0)
    self.assertLess(card["progress_pct"], 100)
    self.assertEqual(len(card["chapters"]), 2)
    self.assertEqual(card["chapters"][0]["has_text"], True)
    self.assertEqual(card["chapters"][0]["has_audio"], False)
    self.assertEqual(card["chapters"][1]["stage"], "DRAFTING")

  def test_tts_passes_style_via_speech_metadata_never_in_text(self) -> None:
    # Build minimal stub google.genai.types module so the test runs without google-genai installed.
    fake_types = py_types.ModuleType("google.genai.types")
    fake_types.GenerateContentConfig = lambda **kw: kw
    fake_types.SpeechConfig = lambda **kw: kw
    fake_types.VoiceConfig = lambda **kw: kw
    fake_types.PrebuiltVoiceConfig = lambda **kw: kw
    fake_genai = py_types.ModuleType("google.genai")
    fake_genai.types = fake_types
    fake_google = sys.modules.get("google") or py_types.ModuleType("google")
    setattr(fake_google, "genai", fake_genai)

    style = "Natural, warm, clear audiobook narrator pacing."
    spoken = "Chapter one begins in the quiet observatory."
    fake_pcm = b"\x01\x00" * 160
    fake_inline = py_types.SimpleNamespace(data=fake_pcm)
    fake_part = py_types.SimpleNamespace(inline_data=fake_inline)
    fake_resp = py_types.SimpleNamespace(
        candidates=[py_types.SimpleNamespace(content=py_types.SimpleNamespace(parts=[fake_part]))]
    )

    recorded_calls: list[dict] = []

    def _fake_generate(*, model, contents, config):
      recorded_calls.append({"model": model, "contents": contents, "config": config})
      return fake_resp

    mc = self._rt.media_clients
    mc._genai_client = py_types.SimpleNamespace(
        models=py_types.SimpleNamespace(generate_content=_fake_generate)
    )

    with mock.patch.dict(
        sys.modules,
        {"google": fake_google, "google.genai": fake_genai, "google.genai.types": fake_types},
    ):
      pcm, sr, ch, sw, mode = mc._synthesize_single_chunk_pcm(
          chunk_text=spoken,
          style_prompt=style,
          gemini_voice="Kore",
          cloud_tts_voice="en-US-Journey-F",
          tts_model="gemini-3.8-flash-tts",
      )
      self.assertEqual(pcm, fake_pcm)
      self.assertEqual(mode, "vertex_tts")
      self.assertEqual(len(recorded_calls), 1)
      sent_part = recorded_calls[0]["contents"][0]["parts"][0]
      self.assertEqual(sent_part["text"], spoken)
      self.assertNotIn("Natural, warm", sent_part["text"])
      self.assertEqual(sent_part["speech_metadata"], {"style": style})

      # Fallback when SDK/API rejects speech_metadata must drop metadata, never prepend style to text.
      recorded_calls.clear()
      attempt = {"n": 0}

      def _reject_once(*, model, contents, config):
        recorded_calls.append({"model": model, "contents": contents, "config": config})
        attempt["n"] += 1
        if attempt["n"] == 1:
          raise ValueError("Unknown field speech_metadata")
        return fake_resp

      mc._genai_client = py_types.SimpleNamespace(
          models=py_types.SimpleNamespace(generate_content=_reject_once)
      )
      pcm2, _, _, _, mode2 = mc._synthesize_single_chunk_pcm(
          chunk_text=spoken,
          style_prompt=style,
          gemini_voice="Kore",
          cloud_tts_voice="en-US-Journey-F",
          tts_model="gemini-3.8-flash-tts",
      )
      self.assertEqual(pcm2, fake_pcm)
      self.assertEqual(mode2, "vertex_tts")
      self.assertEqual(len(recorded_calls), 2)
      retry_part = recorded_calls[1]["contents"][0]["parts"][0]
      self.assertEqual(retry_part, {"text": spoken})
      self.assertNotIn("Natural, warm", retry_part["text"])


if __name__ == "__main__":
  unittest.main()
