"""Tests for persistent sessions, per-user isolation, history compaction, and async memory."""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest

from book_studio_agent.agent import create_runtime
from book_studio_agent.config import StudioConfig


class TestMemoryAndCompaction(unittest.TestCase):

  def setUp(self) -> None:
    self._tmp = tempfile.TemporaryDirectory(prefix="book_studio_mem_")
    self._cfg = StudioConfig(
        app_env="local",
        local_data_dir=Path(self._tmp.name),
        compaction_interval=2,
        compaction_event_retention_size=2,
    )

  def tearDown(self) -> None:
    self._tmp.cleanup()

  def test_persistent_resume_and_user_isolation_across_restarts(self) -> None:
    rt1 = create_runtime(self._cfg)
    rt1.brainstorm_tools._default_user_id = "alice_writer"
    created = rt1.brainstorm_tools.create_book_concept_blueprint(
        title="Alice's Cloud Architecture Guide",
        topic_description="Deep dive into multi-region resilience and Terraform IaC.",
        target_audience="Cloud architects",
        chapter_count=3,
    )
    self.assertEqual(created["status"], "success")
    asyncio.run(
        rt1.memory_manager.consolidate_memory_async(
            user_id="alice_writer",
            session_id="sess-alice",
            latest_user_message=(
                "I prefer conversational style and write a book about Cloud Architecture. "
                "My private email is alice@example.com."
            ),
            latest_agent_reply="Blueprint created.",
        )
    )

    # Simulate cold restart with fresh StudioRuntime backed by the same persistent DB.
    rt2 = create_runtime(self._cfg)
    alice_snap = rt2.memory_manager.build_user_resume_snapshot("alice_writer")
    self.assertTrue(alice_snap["returning_user"])
    self.assertEqual(alice_snap["books_count"], 1)
    self.assertTrue(len(alice_snap["long_term_memories"]) >= 2)
    # Verify PII was scrubbed before persisting to long-term memory!
    for fact in alice_snap["long_term_memories"]:
      self.assertNotIn("alice@example.com", str(fact))

    # Strict cross-user isolation: bob_architect sees zero of Alice's books or memories.
    bob_snap = rt2.memory_manager.build_user_resume_snapshot("bob_architect")
    self.assertFalse(bob_snap["returning_user"])
    self.assertEqual(bob_snap["books_count"], 0)
    self.assertEqual(bob_snap["long_term_memories"], [])

  def test_history_compaction_trims_old_turns_and_preserves_summary(self) -> None:
    rt = create_runtime(self._cfg)
    for i in range(6):
      rt.memory_manager.record_turn_and_compact_if_needed(
          user_id="compact_user",
          session_id="sess-1",
          role="user" if i % 2 == 0 else "assistant",
          content=f"Turn {i}: discussing multi-agent architecture and chapter outlines.",
      )
    remaining = rt.session_store.get_session_turns("compact_user", "sess-1")
    summary = rt.session_store.get_session_summary("compact_user", "sess-1")
    self.assertLessEqual(len(remaining), 4)
    self.assertIn("Compacted", summary)


if __name__ == "__main__":
  unittest.main()
