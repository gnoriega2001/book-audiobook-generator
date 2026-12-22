"""End-to-end integration tests covering chat, HITL enforcement, auth, Range streaming, and observability."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from backend.auth import hash_user_id, resolve_authenticated_user
from backend.service import BookStudioService
from book_studio_agent.adk_runner import AdkStudioRunner
from book_studio_agent.agent import create_runtime
from book_studio_agent.config import StudioConfig
from book_studio_agent.media.vertex_clients import build_text_generation_config
from book_studio_agent.observability.pii_redactor import PiiRedactor


class _FakeAdkEvent:
  def __init__(self, author: str, text: str = "", fn_calls: list[str] | None = None, tokens: dict | None = None) -> None:
    self.author = author
    self._fn_calls = fn_calls or []
    self.content = None
    if text:
      self.content = type(
          "Content",
          (),
          {"parts": [type("Part", (), {"text": text, "thought": False})()]},
      )()
    self.usage_metadata = None
    if tokens:
      self.usage_metadata = type(
          "Usage",
          (),
          {
              "prompt_token_count": tokens["prompt"],
              "candidates_token_count": tokens["completion"],
              "total_token_count": tokens["total"],
          },
      )()

  def get_function_calls(self):
    return [type("FC", (), {"name": n})() for n in self._fn_calls]

  def get_function_responses(self):
    return []


class _FakeAdkRunner:
  async def run_async(self, *, user_id: str, session_id: str, new_message, state_delta: dict):
    assert state_delta.get("temp:last_user_message")
    yield _FakeAdkEvent(
        "book_studio_coordinator",
        fn_calls=["recall_user_history_and_books"],
        tokens={"prompt": 80, "completion": 20, "total": 100},
    )
    yield _FakeAdkEvent(
        "brainstorm_architect_agent",
        text="Here is your multi-turn brainstorm reply from ADK Runner.",
        tokens={"prompt": 120, "completion": 45, "total": 165},
    )


class TestEndToEndStudioFlow(unittest.TestCase):

  def setUp(self) -> None:
    self._tmp = tempfile.TemporaryDirectory(prefix="book_studio_e2e_")
    cfg = StudioConfig(app_env="local", local_data_dir=Path(self._tmp.name), offline_demo=True)
    self._svc = BookStudioService(create_runtime(cfg))
    self._headers = {"X-Studio-User": "author_one"}

  def tearDown(self) -> None:
    self._svc.rt.memory_manager._bg_pool.shutdown(wait=True)
    self._tmp.cleanup()

  def test_full_conversational_book_audiobook_and_observability_lifecycle(self) -> None:
    r1 = self._svc.chat_turn(
        self._headers,
        {
            "session_id": "s1",
            "message": "Brainstorm a 2-chapter technical guide about AgentOps for cloud engineers",
        },
    )
    self.assertEqual(r1["status"], "ok")
    self.assertEqual(r1["agent_name"], "brainstorm_architect_agent")
    self.assertEqual(r1["mode"], "offline_demo")
    book_id = r1["active_book"]["book_id"]

    # Direct HTTP /produce MUST ignore client-supplied human_confirmed=True and pause at HITL.
    direct_bypass = self._svc.request_production_direct(
        self._headers, book_id, {"human_confirmed": True, "run_sync": True}
    )
    self.assertEqual(direct_bypass["status"], "confirmation_required")

    # Request production via chat -> Production Pipeline Agent pauses at HITL gate
    r2 = self._svc.chat_turn(
        self._headers,
        {"session_id": "s1", "message": "Start production for my latest book"},
    )
    self.assertEqual(r2["agent_name"], "production_pipeline_agent")
    conf_id = r2["confirmation"]["confirmation_id"]
    self.assertTrue(bool(conf_id))

    # Approve HITL confirmation atomically -> generates prose/script URIs, image, and audio
    approved = self._svc.resolve_confirmation(
        self._headers, conf_id, {"approved": True, "run_sync": True}
    )
    self.assertTrue(approved["approved"])
    self.assertEqual(approved["result"]["data"]["job"]["status"], "COMPLETED")

    # Re-resolving the same confirmation_id must NOT re-trigger production.
    replay = self._svc.resolve_confirmation(
        self._headers, conf_id, {"approved": True, "run_sync": True}
    )
    self.assertIn("Already APPROVED", replay["message"])

    # Verify chapter prose & script are stored as artifacts (URIs), hydrated lazily on read
    book_resp = self._svc.get_book(self._headers, book_id)
    ch1 = book_resp["book"]["chapters"][0]
    self.assertEqual(ch1["status"], "READY")
    self.assertTrue(bool(ch1["prose_uri"]))
    self.assertTrue(bool(ch1["spoken_script_uri"]))
    self.assertTrue(bool(ch1["prose"]))
    self.assertTrue(ch1["quality_critic"]["passed"])
    self.assertTrue(bool(ch1["audio_uri"]))
    self.assertTrue(bool(ch1["image_uri"]))

    raw_stored = self._svc.rt.book_store.get_book(self._svc._user(self._headers).user_id, book_id)
    self.assertNotIn("prose", raw_stored["chapters"][0])

    # Range streaming + malformed Range rejection
    chunk, mime, start, end, total, partial = self._svc.get_chapter_artifact(
        self._headers, book_id, ch1["chapter_id"], "audio", "bytes=0-127"
    )
    self.assertTrue(partial)
    self.assertEqual(len(chunk), 128)
    self.assertEqual((start, end), (0, 127))
    self.assertGreater(total, 128)
    self.assertIn("audio/", mime)
    with self.assertRaises(ValueError):
      self._svc.get_chapter_artifact(
          self._headers, book_id, ch1["chapter_id"], "audio", "bytes=abc-def"
      )

    # Playback bounds check
    with self.assertRaises(ValueError):
      self._svc.save_playback(
          self._headers, book_id, {"chapter_id": ch1["chapter_id"], "offset_sec": -5}
      )
    self._svc.save_playback(
        self._headers,
        book_id,
        {"chapter_id": ch1["chapter_id"], "offset_sec": 1.2, "playback_rate": 1.25},
    )
    reloaded = self._svc.get_book(self._headers, book_id)
    self.assertEqual(reloaded["playback_cursor"]["offset_sec"], 1.2)

    # Returning-user greeting & observability
    boot = self._svc.get_bootstrap_info(self._headers)
    self.assertTrue(boot["resume"]["returning_user"])
    self.assertEqual(boot["resume"]["books_count"], 1)
    self.assertIn("Welcome back", boot["greeting"])

    obs = self._svc.get_observability_dashboard(self._headers)
    self.assertGreaterEqual(obs["metrics"]["total_requests"], 2)
    self.assertGreaterEqual(obs["metrics"]["hitl_pauses"], 1)
    self.assertTrue(any(l["event_type"] == "tool_intent" for l in obs["logs"]))
    self.assertTrue(any(l["event_type"] == "tool_outcome" for l in obs["logs"]))

  def test_offline_demo_multi_turn_clarification_and_topic_isolation(self) -> None:
    headers = {"X-Studio-User": "egm_author"}
    t1 = self._svc.chat_turn(
        headers,
        {"session_id": "egm-1", "message": "i want to create a book about elephant goldfish model"},
    )
    self.assertEqual(t1["agent_name"], "brainstorm_architect_agent")
    self.assertEqual(t1["tool_calls"], [])
    self.assertIn("Intended Audience", t1["reply"])

    t2 = self._svc.chat_turn(
        headers,
        {"session_id": "egm-1", "message": "People who understand AI but don't know EGM"},
    )
    self.assertEqual(t2["tool_calls"], [])
    self.assertIn("Scope & Length", t2["reply"])

    t3 = self._svc.chat_turn(
        headers,
        {
            "session_id": "egm-1",
            "message": "A brief whitepaper about 30 pages, easy to understand for consulting engineers",
        },
    )
    self.assertIn("create_book_concept_blueprint", t3["tool_calls"])
    self.assertEqual(t3["active_book"]["title"], "Elephant Goldfish Model")
    self.assertEqual(t3["active_book"]["doc_type"], "white_paper")
    self.assertEqual(len(t3["active_book"]["chapters"]), 5)

  def test_adk_runner_adapter_captures_handoffs_and_provider_tokens(self) -> None:
    rt = create_runtime(StudioConfig(app_env="local", local_data_dir=Path(self._tmp.name) / "adk"))
    adapter = AdkStudioRunner(
        config=rt.config,
        adk_app=object(),
        memory_manager=rt.memory_manager,
        logger=rt.logger,
        tracer=rt.tracer,
        runner_override=_FakeAdkRunner(),
        memory_backend="firestore_backed_adk",
    )
    svc = BookStudioService(rt, adk_runner=adapter)
    res = svc.chat_turn(
        {"X-Studio-User": "adk_user"},
        {"session_id": "adk-s1", "message": "Let's plan a cloud reliability handbook"},
    )
    self.assertEqual(res["mode"], "adk_runner")
    self.assertEqual(res["memory_backend"], "firestore_backed_adk")
    self.assertEqual(res["agent_name"], "brainstorm_architect_agent")
    self.assertIn("recall_user_history_and_books", res["tool_calls"])
    self.assertEqual(res["tokens"]["total_tokens"], 265)
    rt.memory_manager._bg_pool.shutdown(wait=True)

  def test_gcp_auth_enforces_iap_jwt_and_collision_free_user_hashing(self) -> None:
    self.assertNotEqual(hash_user_id("a+b@example.com"), hash_user_id("a_b@example.com"))

    # Bare X-Studio-User and raw X-Goog-Authenticated-User-Email rejected in APP_ENV=gcp
    with self.assertRaises(PermissionError):
      resolve_authenticated_user(
          {"X-Studio-User": "victim", "X-Goog-Authenticated-User-Email": "accounts.google.com:victim@example.com"},
          app_env="gcp",
          allow_unauthenticated_demo=False,
      )

    # Verified IAP JWT grants access and sets operator flag only for allowlisted emails
    user = resolve_authenticated_user(
        {"X-Goog-IAP-JWT-Assertion": "valid-jwt"},
        app_env="gcp",
        allow_unauthenticated_demo=False,
        iap_jwt_audience="/projects/123/global/backendServices/456",
        operator_emails=("ops@example.com",),
        iap_verifier=lambda tok, aud: {"email": "author@example.com"},
    )
    self.assertEqual(user.auth_source, "iap")
    self.assertFalse(user.is_operator)

    # Cross-user observability isolation for non-operators in APP_ENV=gcp
    cfg_gcp = StudioConfig(
        app_env="gcp",
        local_data_dir=Path(self._tmp.name) / "gcp_sim",
        iap_jwt_audience="/projects/123/global/backendServices/456",
        operator_emails=("ops@example.com",),
    )
    rt = create_runtime(cfg_gcp)
    svc = BookStudioService(
        rt,
        iap_verifier=lambda tok, aud: {"email": f"{tok}@example.com"},
    )
    rt.logger.log("INFO", "chat_turn", "Alice private log", user_id=hash_user_id("alice@example.com"))
    rt.logger.log("INFO", "chat_turn", "Bob private log", user_id=hash_user_id("bob@example.com"))

    alice_obs = svc.get_observability_dashboard({"X-Goog-IAP-JWT-Assertion": "alice"})
    self.assertEqual(alice_obs["scope"], "user_scoped")
    self.assertTrue(all("Bob private" not in l["message"] for l in alice_obs["logs"]))

    with self.assertRaises(PermissionError):
      svc.acknowledge_alert({"X-Goog-IAP-JWT-Assertion": "alice"}, "any-id")

    # Verify per-user aggregate counters do not leak Bob's request counts to Alice.
    self.assertEqual(alice_obs["metrics"]["total_requests"], 1)
    ops_obs = svc.get_observability_dashboard({"X-Goog-IAP-JWT-Assertion": "ops"})
    self.assertEqual(ops_obs["scope"], "operator_all")
    self.assertEqual(ops_obs["metrics"]["total_requests"], 2)
    self.assertEqual(len(ops_obs["logs"]), 2)

  def test_chapter_retry_releases_lease_without_premature_failure(self) -> None:
    from unittest import mock

    uid = self._svc._user(self._headers).user_id
    created = self._svc.rt.brainstorm_tools.create_book_concept_blueprint(
        title="Retry Safe Book",
        topic_description="Testing atomic leases and retry checkpoints across chapter workers.",
        target_audience="Platform engineers",
        chapter_count=1,
        tool_context=self._svc._tool_ctx(uid),
    )
    book_id = created["data"]["book"]["book_id"]
    ch_id = created["data"]["book"]["chapters"][0]["chapter_id"]
    job = {"job_id": "job-retry-1", "book_id": book_id, "status": "QUEUED", "total_chapters": 1, "completed_chapters": 0, "failed_chapters": 0}
    self._svc.rt.book_store.save_job(uid, job)

    with mock.patch.object(
        self._svc.rt.media_clients,
        "synthesize_tts_manifest_to_file",
        side_effect=RuntimeError("transient TTS 503"),
    ):
      with self.assertRaises(RuntimeError):
        self._svc.rt.production_runner.execute_single_chapter(
            user_id=uid,
            job_id="job-retry-1",
            book_id=book_id,
            chapter_id=ch_id,
            retry_count=0,
            max_attempts=4,
        )

    mid_book = self._svc.rt.book_store.get_book(uid, book_id)
    mid_job = self._svc.rt.book_store.get_job(uid, "job-retry-1")
    self.assertEqual(mid_book["chapters"][0]["stage"], "PENDING")
    self.assertNotEqual(mid_book["chapters"][0]["status"], "FAILED")
    self.assertTrue(bool(mid_book["chapters"][0]["prose_uri"]))
    self.assertEqual(mid_job["status"], "RUNNING")

    # Retry succeeds and skips re-drafting Stage A (prose_uri already exists).
    res = self._svc.rt.production_runner.execute_single_chapter(
        user_id=uid,
        job_id="job-retry-1",
        book_id=book_id,
        chapter_id=ch_id,
        retry_count=1,
        max_attempts=4,
    )
    self.assertEqual(res["status"], "READY")
    final_book = self._svc.rt.book_store.get_book(uid, book_id)
    self.assertEqual(final_book["status"], "COMPLETED")

  def test_neon_generation_config_and_credit_card_luhn_check(self) -> None:
    cfg = StudioConfig(gemini_max_output_tokens=8192, gemini_thinking_level_drafting="MEDIUM")
    neon_cfg = build_text_generation_config(cfg, model_name="gemini-4-neon", role="production_pro")
    self.assertNotIn("temperature", neon_cfg)
    self.assertEqual(neon_cfg["thinkingConfig"]["thinkingLevel"], "MEDIUM")
    self.assertEqual(neon_cfg["maxOutputTokens"], 8192)

    redactor = PiiRedactor()
    non_luhn = "Order ID 1234567890123456"
    self.assertEqual(redactor.redact_text(non_luhn).redacted_count, 0)
    luhn_card = "Card 4111 1111 1111 1111"
    self.assertIn("[REDACTED_CREDIT_CARD]", redactor.redact_text(luhn_card).text)

  def test_worker_role_gating_oidc_verification_and_alert_isolation(self) -> None:
    from backend.service import ForbiddenError

    # Web role must reject /internal/tasks/chapter even with spoofed headers.
    web_cfg = StudioConfig(
        app_env="gcp",
        service_role="web",
        local_data_dir=Path(self._tmp.name) / "web_role",
        iap_jwt_audience="/projects/123/global/backendServices/456",
        cloud_tasks_service_account="worker@example.iam.gserviceaccount.com",
    )
    web_svc = BookStudioService(create_runtime(web_cfg))
    with self.assertRaises(ForbiddenError):
      web_svc.execute_task_chapter(
          {"x-cloudtasks-taskname": "fake", "authorization": "Bearer spoofed"},
          {"user_id": "u_victim", "job_id": "j", "book_id": "b", "chapter_id": "c"},
      )

    # Worker role rejects mismatched OIDC email.
    worker_cfg = StudioConfig(
        app_env="gcp",
        service_role="worker",
        local_data_dir=Path(self._tmp.name) / "worker_role",
        iap_jwt_audience="/projects/123/global/backendServices/456",
        cloud_tasks_service_account="worker@example.iam.gserviceaccount.com",
    )
    worker_svc = BookStudioService(
        create_runtime(worker_cfg),
        task_oidc_verifier=lambda tok: {"email": "attacker@example.com"},
    )
    with self.assertRaises(ForbiddenError):
      worker_svc.execute_task_chapter(
          {"x-cloudtasks-taskname": "t1", "authorization": "Bearer bad-sa"},
          {"user_id": "u_victim", "job_id": "j", "book_id": "b", "chapter_id": "c"},
      )

    # Synthetic latency drills must not pollute avg/p95 metrics.
    self._svc.rt.logger.log(
        "WARNING",
        "tool_outcome",
        "Synthetic drill",
        user_id="u_drill",
        latency_ms=99999.0,
        metadata={"outcome_status": "success", "synthetic": True},
    )
    self.assertEqual(self._svc.rt.alerting.get_dashboard_summary("u_drill")["metrics"]["p95_latency_ms"], 0.0)

    # DLP error callback must not recurse infinitely when triggered during logging.
    hits = {"n": 0}
    def _on_err(cls_name: str) -> None:
      hits["n"] += 1
      self._svc.rt.logger.log("ERROR", "dlp_error", f"DLP failed: {cls_name}", bypass_dlp=True)

    r = PiiRedactor(on_dlp_error=_on_err)
    r._record_dlp_error("TestErr")
    r._record_dlp_error("TestErr")
    self.assertEqual(hits["n"], 2)


if __name__ == "__main__":
  unittest.main()
