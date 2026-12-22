"""Storage interfaces for GCP Firestore state, GCS media artifacts, and memory."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


class BookStateStore(ABC):
  """Persists per-user books, blueprints, jobs, playback cursors, and HITL confirmations."""

  @abstractmethod
  def save_book(self, user_id: str, book: dict[str, Any]) -> None: ...

  @abstractmethod
  def get_book(self, user_id: str, book_id: str) -> dict[str, Any] | None: ...

  @abstractmethod
  def list_books(self, user_id: str) -> list[dict[str, Any]]: ...

  @abstractmethod
  def delete_book(self, user_id: str, book_id: str) -> bool: ...

  @abstractmethod
  def save_job(self, user_id: str, job: dict[str, Any]) -> None: ...

  @abstractmethod
  def get_job(self, user_id: str, job_id: str) -> dict[str, Any] | None: ...

  @abstractmethod
  def find_active_job_for_book(self, user_id: str, book_id: str) -> dict[str, Any] | None: ...

  @abstractmethod
  def list_jobs(self, user_id: str, limit: int = 10) -> list[dict[str, Any]]: ...

  @abstractmethod
  def mutate_book_atomic(
      self, user_id: str, book_id: str, mutator: Any
  ) -> dict[str, Any] | None:
    """Runs ``mutator(book_dict) -> updated_book_or_None`` inside a transaction/lock."""

  @abstractmethod
  def mutate_job_atomic(
      self, user_id: str, job_id: str, mutator: Any
  ) -> dict[str, Any] | None:
    """Runs ``mutator(job_dict) -> updated_job_or_None`` inside a transaction/lock."""

  @abstractmethod
  def complete_job_and_book_atomic(
      self, user_id: str, job: dict[str, Any], book: dict[str, Any]
  ) -> None: ...

  @abstractmethod
  def mark_stale_running_jobs_failed(self, reason: str = "") -> int: ...

  @abstractmethod
  def save_confirmation(self, user_id: str, confirmation: dict[str, Any]) -> None: ...

  @abstractmethod
  def get_confirmation(self, user_id: str, confirmation_id: str) -> dict[str, Any] | None: ...

  @abstractmethod
  def claim_confirmation_atomic(
      self, user_id: str, confirmation_id: str, new_status: str
  ) -> dict[str, Any] | None:
    """Atomically transitions a PENDING confirmation to APPROVED/REJECTED; returns None if not PENDING."""

  @abstractmethod
  def list_pending_confirmations(self, user_id: str) -> list[dict[str, Any]]: ...

  @abstractmethod
  def save_playback_cursor(self, user_id: str, book_id: str, cursor: dict[str, Any]) -> None: ...

  @abstractmethod
  def get_playback_cursor(self, user_id: str, book_id: str) -> dict[str, Any] | None: ...


class SessionMemoryStore(ABC):
  """Persists per-user conversational turns, compacted summaries, and long-term memories."""

  @abstractmethod
  def append_turn(self, user_id: str, session_id: str, turn: dict[str, Any]) -> None: ...

  @abstractmethod
  def get_session_turns(self, user_id: str, session_id: str) -> list[dict[str, Any]]: ...

  @abstractmethod
  def replace_session_turns(
      self, user_id: str, session_id: str, turns: list[dict[str, Any]], summary: str
  ) -> None: ...

  @abstractmethod
  def get_session_summary(self, user_id: str, session_id: str) -> str: ...

  @abstractmethod
  def list_user_sessions(self, user_id: str) -> list[dict[str, Any]]: ...

  @abstractmethod
  def save_memory_facts(self, user_id: str, facts: list[dict[str, Any]]) -> None: ...

  @abstractmethod
  def search_memory_facts(
      self, user_id: str, query: str = "", limit: int = 12
  ) -> list[dict[str, Any]]: ...


class MediaArtifactStore(ABC):
  """Persists chapter prose, scripts, illustrations, and audio under the user's namespace."""

  @abstractmethod
  def put_artifact(
      self,
      user_id: str,
      book_id: str,
      relative_path: str,
      data: bytes,
      content_type: str,
  ) -> str:
    """Stores bytes and returns a canonical URI (``gs://...`` or ``local://...``)."""

  @abstractmethod
  def put_artifact_from_file(
      self,
      user_id: str,
      book_id: str,
      relative_path: str,
      file_path: Path,
      content_type: str,
  ) -> str:
    """Streams a file from disk into artifact storage to avoid buffering large media in RAM."""

  @abstractmethod
  def get_text_artifact(self, uri: str) -> str:
    """Reads a UTF-8 text artifact (chapter prose or spoken script) from storage."""

  @abstractmethod
  def get_artifact_range(
      self, uri: str, start: int = 0, end: int | None = None
  ) -> tuple[bytes, int, int, int]:
    """Reads an inclusive byte range and returns (chunk, start, end, total_size)."""

  @abstractmethod
  def generate_signed_url(
      self, uri: str, expires_sec: int = 900, on_error: Any = None
  ) -> str | None:
    """Returns a short-lived signed URL when supported (GCS V4), else None."""

  @abstractmethod
  def delete_book_artifacts(self, user_id: str, book_id: str) -> int: ...
