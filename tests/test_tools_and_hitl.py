"""Tests for ADK tool docstrings, strict schemas, guided error recovery, and HITL gates."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from book_studio_agent.agent import create_runtime
from book_studio_agent.config import StudioConfig


class TestToolsSchemasAndHitl(unittest.TestCase):

  def setUp(self) -> None:
    self._tmp = tempfile.TemporaryDirectory(prefix="book_studio_tools_")
    self._rt = create_runtime(
        StudioConfig(app_env="local", local_data_dir=Path(self._tmp.name))
    )

  def tearDown(self) -> None:
    self._tmp.cleanup()

  def test_all_tools_have_comprehensive_docstrings(self) -> None:
    tools = [
        self._rt.brainstorm_tools.recall_user_history_and_books,
        self._rt.brainstorm_tools.list_user_generated_books,
        self._rt.brainstorm_tools.create_book_concept_blueprint,
        self._rt.brainstorm_tools.refine_chapter_outline,
        self._rt.production_tools.estimate_book_production_cost,
        self._rt.production_tools.start_book_and_audiobook_production,
        self._rt.production_tools.check_production_job_status,
        self._rt.production_tools.delete_book_from_library,
    ]
    for fn in tools:
      doc = (fn.__doc__ or "").strip()
      self.assertGreater(len(doc), 80, f"Tool {fn.__name__} needs a detailed docstring.")
      self.assertIn("Args:", doc, f"Tool {fn.__name__} docstring must document Args.")
      self.assertIn("Returns:", doc, f"Tool {fn.__name__} docstring must document Returns.")

  def test_invalid_schema_returns_guided_error_instead_of_crashing(self) -> None:
    res = self._rt.brainstorm_tools.create_book_concept_blueprint(
        title="X",
        topic_description="short",
        target_audience="dev",
        chapter_count=99,
    )
    self.assertEqual(res["status"], "error")
    self.assertEqual(res["error_code"], "INVALID_CONCEPT_SCHEMA")
    self.assertTrue(len(res["recovery_guidance"]) > 20)

    missing = self._rt.brainstorm_tools.refine_chapter_outline(
        book_id="nonexistent-book-id",
        chapter_titles=["Ch 1"],
    )
    self.assertEqual(missing["status"], "error")
    self.assertEqual(missing["error_code"], "BOOK_NOT_FOUND")
    self.assertIn("list_user_generated_books", missing["recovery_guidance"])

  def test_production_and_deletion_enforce_hitl_confirmation(self) -> None:
    created = self._rt.brainstorm_tools.create_book_concept_blueprint(
        title="Distributed Systems in Practice",
        topic_description="A comprehensive guide to consensus, tracing, and cloud reliability.",
        target_audience="Backend engineers",
        chapter_count=2,
    )
    self.assertEqual(created["status"], "success")
    book_id = created["data"]["book"]["book_id"]

    # Production without confirmation must pause.
    paused = self._rt.production_tools.start_book_and_audiobook_production(
        book_id=book_id, human_confirmed=False
    )
    self.assertEqual(paused["status"], "confirmation_required")
    self.assertIn("confirmation_id", paused["data"])

    # Production with explicit human confirmation succeeds and creates artifacts.
    started = self._rt.production_tools.start_book_and_audiobook_production(
        book_id=book_id, human_confirmed=True, run_sync=True
    )
    self.assertEqual(started["status"], "success")
    self.assertEqual(started["data"]["job"]["status"], "COMPLETED")
    self.assertEqual(started["data"]["job"]["completed_chapters"], 2)

    # Deletion without confirmation must also pause.
    del_paused = self._rt.production_tools.delete_book_from_library(
        book_id=book_id, human_confirmed=False
    )
    self.assertEqual(del_paused["status"], "confirmation_required")

    # Confirmed deletion removes both book and stored artifacts.
    deleted = self._rt.production_tools.delete_book_from_library(
        book_id=book_id, human_confirmed=True
    )
    self.assertEqual(deleted["status"], "success")
    self.assertGreaterEqual(deleted["data"]["artifacts_deleted"], 3)


if __name__ == "__main__":
  unittest.main()
