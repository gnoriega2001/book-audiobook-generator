"""Local SQLite and filesystem storage mirrors with exact GCP Firestore/GCS contracts."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import threading
from typing import Any

from book_studio_agent.storage.interfaces import (
    BookStateStore,
    MediaArtifactStore,
    SessionMemoryStore,
)


def _utc_now_iso() -> str:
  return datetime.now(timezone.utc).isoformat()


def _user_namespace(raw: str) -> str:
  cleaned = str(raw or "").strip().lower()
  if re.fullmatch(r"u_[0-9a-f]{24}", cleaned):
    return cleaned
  digest = hashlib.sha256((cleaned or "anonymous").encode("utf-8")).hexdigest()[:24]
  return f"u_{digest}"


def _safe_segment(raw: str) -> str:
  cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(raw or "anonymous").strip())
  return cleaned.strip("_") or "anonymous"


class LocalSqliteStore(BookStateStore, SessionMemoryStore):
  """Thread-safe SQLite store mirroring Firestore books, jobs, sessions, and memories."""

  def __init__(self, db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    self._db_path = db_path
    self._lock = threading.Lock()
    self._init_schema()

  def _connect(self) -> sqlite3.Connection:
    conn = sqlite3.connect(str(self._db_path))
    conn.row_factory = sqlite3.Row
    return conn

  def _init_schema(self) -> None:
    with self._lock, self._connect() as conn:
      conn.executescript(
          """
          CREATE TABLE IF NOT EXISTS books (
            user_id TEXT NOT NULL,
            book_id TEXT NOT NULL,
            data_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, book_id)
          );
          CREATE TABLE IF NOT EXISTS jobs (
            user_id TEXT NOT NULL,
            job_id TEXT NOT NULL,
            book_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            data_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, job_id)
          );
          CREATE TABLE IF NOT EXISTS confirmations (
            user_id TEXT NOT NULL,
            confirmation_id TEXT NOT NULL,
            book_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            data_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, confirmation_id)
          );
          CREATE TABLE IF NOT EXISTS playback_cursors (
            user_id TEXT NOT NULL,
            book_id TEXT NOT NULL,
            data_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, book_id)
          );
          CREATE TABLE IF NOT EXISTS sessions (
            user_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            turns_json TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, session_id)
          );
          CREATE TABLE IF NOT EXISTS memory_facts (
            user_id TEXT NOT NULL,
            fact_id TEXT NOT NULL,
            data_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, fact_id)
          );
          """
      )
      # Lightweight column migration for pre-existing local SQLite files.
      for table in ("jobs", "confirmations"):
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if "book_id" not in cols:
          conn.execute(f"ALTER TABLE {table} ADD COLUMN book_id TEXT NOT NULL DEFAULT ''")
        if table == "jobs" and "status" not in cols:
          conn.execute("ALTER TABLE jobs ADD COLUMN status TEXT NOT NULL DEFAULT ''")

  # --- BookStateStore ---

  def save_book(self, user_id: str, book: dict[str, Any]) -> None:
    payload = dict(book)
    now = _utc_now_iso()
    payload["updated_at"] = now
    payload.setdefault("created_at", now)
    with self._lock, self._connect() as conn:
      conn.execute(
          "INSERT OR REPLACE INTO books (user_id, book_id, data_json, updated_at) VALUES (?, ?, ?, ?)",
          (user_id, payload["book_id"], json.dumps(payload), now),
      )

  def get_book(self, user_id: str, book_id: str) -> dict[str, Any] | None:
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT data_json FROM books WHERE user_id = ? AND book_id = ?",
          (user_id, book_id),
      ).fetchone()
      return json.loads(row["data_json"]) if row else None

  def list_books(self, user_id: str) -> list[dict[str, Any]]:
    with self._lock, self._connect() as conn:
      rows = conn.execute(
          "SELECT data_json FROM books WHERE user_id = ? ORDER BY updated_at DESC",
          (user_id,),
      ).fetchall()
      return [json.loads(r["data_json"]) for r in rows]

  def delete_book(self, user_id: str, book_id: str) -> bool:
    with self._lock, self._connect() as conn:
      cur = conn.execute(
          "DELETE FROM books WHERE user_id = ? AND book_id = ?",
          (user_id, book_id),
      )
      conn.execute(
          "DELETE FROM playback_cursors WHERE user_id = ? AND book_id = ?",
          (user_id, book_id),
      )
      conn.execute(
          "DELETE FROM jobs WHERE user_id = ? AND book_id = ?",
          (user_id, book_id),
      )
      conn.execute(
          "DELETE FROM confirmations WHERE user_id = ? AND book_id = ?",
          (user_id, book_id),
      )
      return cur.rowcount > 0

  def save_job(self, user_id: str, job: dict[str, Any]) -> None:
    payload = dict(job)
    now = _utc_now_iso()
    payload["updated_at"] = now
    with self._lock, self._connect() as conn:
      conn.execute(
          "INSERT OR REPLACE INTO jobs (user_id, job_id, book_id, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
          (
              user_id,
              payload["job_id"],
              str(payload.get("book_id", "")),
              str(payload.get("status", "")),
              json.dumps(payload),
              now,
          ),
      )

  def get_job(self, user_id: str, job_id: str) -> dict[str, Any] | None:
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT data_json FROM jobs WHERE user_id = ? AND job_id = ?",
          (user_id, job_id),
      ).fetchone()
      return json.loads(row["data_json"]) if row else None

  def find_active_job_for_book(self, user_id: str, book_id: str) -> dict[str, Any] | None:
    with self._lock, self._connect() as conn:
      rows = conn.execute(
          "SELECT data_json FROM jobs WHERE user_id = ? AND book_id = ? AND status IN ('QUEUED', 'RUNNING') ORDER BY updated_at DESC LIMIT 1",
          (user_id, book_id),
      ).fetchall()
      return json.loads(rows[0]["data_json"]) if rows else None

  def list_jobs(self, user_id: str, limit: int = 10) -> list[dict[str, Any]]:
    with self._lock, self._connect() as conn:
      rows = conn.execute(
          "SELECT data_json FROM jobs WHERE user_id = ? ORDER BY updated_at DESC LIMIT ?",
          (user_id, max(1, int(limit))),
      ).fetchall()
      return [json.loads(r["data_json"]) for r in rows]

  def mutate_book_atomic(
      self, user_id: str, book_id: str, mutator: Any
  ) -> dict[str, Any] | None:
    now = _utc_now_iso()
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT data_json FROM books WHERE user_id = ? AND book_id = ?",
          (user_id, book_id),
      ).fetchone()
      if not row:
        return None
      updated = mutator(json.loads(row["data_json"]))
      if updated is None:
        return None
      updated["updated_at"] = now
      conn.execute(
          "INSERT OR REPLACE INTO books (user_id, book_id, data_json, updated_at) VALUES (?, ?, ?, ?)",
          (user_id, book_id, json.dumps(updated), now),
      )
      return updated

  def mutate_job_atomic(
      self, user_id: str, job_id: str, mutator: Any
  ) -> dict[str, Any] | None:
    now = _utc_now_iso()
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT data_json FROM jobs WHERE user_id = ? AND job_id = ?",
          (user_id, job_id),
      ).fetchone()
      if not row:
        return None
      updated = mutator(json.loads(row["data_json"]))
      if updated is None:
        return None
      updated["updated_at"] = now
      conn.execute(
          "INSERT OR REPLACE INTO jobs (user_id, job_id, book_id, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
          (
              user_id,
              job_id,
              str(updated.get("book_id", "")),
              str(updated.get("status", "")),
              json.dumps(updated),
              now,
          ),
      )
      return updated

  def complete_job_and_book_atomic(
      self, user_id: str, job: dict[str, Any], book: dict[str, Any]
  ) -> None:
    now = _utc_now_iso()
    j_payload = {**job, "updated_at": now}
    b_payload = {**book, "updated_at": now}
    with self._lock, self._connect() as conn:
      conn.execute(
          "INSERT OR REPLACE INTO books (user_id, book_id, data_json, updated_at) VALUES (?, ?, ?, ?)",
          (user_id, b_payload["book_id"], json.dumps(b_payload), now),
      )
      conn.execute(
          "INSERT OR REPLACE INTO jobs (user_id, job_id, book_id, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
          (
              user_id,
              j_payload["job_id"],
              str(j_payload.get("book_id", "")),
              str(j_payload.get("status", "")),
              json.dumps(j_payload),
              now,
          ),
      )

  def mark_stale_running_jobs_failed(self, reason: str = "") -> int:
    msg = reason or "Interrupted by server restart; please re-run production."
    now = _utc_now_iso()
    with self._lock, self._connect() as conn:
      rows = conn.execute(
          "SELECT user_id, job_id, book_id, data_json FROM jobs WHERE status IN ('QUEUED', 'RUNNING')"
      ).fetchall()
      for r in rows:
        data = json.loads(r["data_json"])
        data["status"] = "FAILED"
        data["error"] = msg
        data["updated_at"] = now
        conn.execute(
            "UPDATE jobs SET status = 'FAILED', data_json = ?, updated_at = ? WHERE user_id = ? AND job_id = ?",
            (json.dumps(data), now, r["user_id"], r["job_id"]),
        )
      return len(rows)

  def save_confirmation(self, user_id: str, confirmation: dict[str, Any]) -> None:
    payload = dict(confirmation)
    book_id = str(
        payload.get("book_id") or (payload.get("summary") or {}).get("book_id") or ""
    )
    payload["book_id"] = book_id
    now = _utc_now_iso()
    payload["updated_at"] = now
    with self._lock, self._connect() as conn:
      conn.execute(
          "INSERT OR REPLACE INTO confirmations (user_id, confirmation_id, book_id, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
          (
              user_id,
              payload["confirmation_id"],
              book_id,
              str(payload.get("status", "PENDING")),
              json.dumps(payload),
              now,
          ),
      )

  def get_confirmation(
      self, user_id: str, confirmation_id: str
  ) -> dict[str, Any] | None:
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT data_json FROM confirmations WHERE user_id = ? AND confirmation_id = ?",
          (user_id, confirmation_id),
      ).fetchone()
      return json.loads(row["data_json"]) if row else None

  def claim_confirmation_atomic(
      self, user_id: str, confirmation_id: str, new_status: str
  ) -> dict[str, Any] | None:
    now = _utc_now_iso()
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT data_json FROM confirmations WHERE user_id = ? AND confirmation_id = ? AND status = 'PENDING'",
          (user_id, confirmation_id),
      ).fetchone()
      if not row:
        return None
      data = json.loads(row["data_json"])
      data["status"] = new_status
      data["updated_at"] = now
      conn.execute(
          "UPDATE confirmations SET status = ?, data_json = ?, updated_at = ? WHERE user_id = ? AND confirmation_id = ? AND status = 'PENDING'",
          (new_status, json.dumps(data), now, user_id, confirmation_id),
      )
      return data

  def list_pending_confirmations(self, user_id: str) -> list[dict[str, Any]]:
    with self._lock, self._connect() as conn:
      rows = conn.execute(
          "SELECT data_json FROM confirmations WHERE user_id = ? AND status = 'PENDING' ORDER BY updated_at DESC",
          (user_id,),
      ).fetchall()
      return [json.loads(r["data_json"]) for r in rows]

  def save_playback_cursor(
      self, user_id: str, book_id: str, cursor: dict[str, Any]
  ) -> None:
    payload = dict(cursor)
    now = _utc_now_iso()
    payload["updated_at"] = now
    with self._lock, self._connect() as conn:
      conn.execute(
          "INSERT OR REPLACE INTO playback_cursors (user_id, book_id, data_json, updated_at) VALUES (?, ?, ?, ?)",
          (user_id, book_id, json.dumps(payload), now),
      )

  def get_playback_cursor(
      self, user_id: str, book_id: str
  ) -> dict[str, Any] | None:
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT data_json FROM playback_cursors WHERE user_id = ? AND book_id = ?",
          (user_id, book_id),
      ).fetchone()
      return json.loads(row["data_json"]) if row else None

  # --- SessionMemoryStore ---

  def append_turn(
      self, user_id: str, session_id: str, turn: dict[str, Any]
  ) -> None:
    now = _utc_now_iso()
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT turns_json, summary FROM sessions WHERE user_id = ? AND session_id = ?",
          (user_id, session_id),
      ).fetchone()
      turns = json.loads(row["turns_json"]) if row else []
      summary = row["summary"] if row else ""
      turns.append(turn)
      conn.execute(
          "INSERT OR REPLACE INTO sessions (user_id, session_id, turns_json, summary, updated_at) VALUES (?, ?, ?, ?, ?)",
          (user_id, session_id, json.dumps(turns), summary, now),
      )

  def get_session_turns(
      self, user_id: str, session_id: str
  ) -> list[dict[str, Any]]:
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT turns_json FROM sessions WHERE user_id = ? AND session_id = ?",
          (user_id, session_id),
      ).fetchone()
      return json.loads(row["turns_json"]) if row else []

  def replace_session_turns(
      self,
      user_id: str,
      session_id: str,
      turns: list[dict[str, Any]],
      summary: str,
  ) -> None:
    now = _utc_now_iso()
    with self._lock, self._connect() as conn:
      conn.execute(
          "INSERT OR REPLACE INTO sessions (user_id, session_id, turns_json, summary, updated_at) VALUES (?, ?, ?, ?, ?)",
          (user_id, session_id, json.dumps(turns), summary, now),
      )

  def get_session_summary(self, user_id: str, session_id: str) -> str:
    with self._lock, self._connect() as conn:
      row = conn.execute(
          "SELECT summary FROM sessions WHERE user_id = ? AND session_id = ?",
          (user_id, session_id),
      ).fetchone()
      return str(row["summary"]) if row else ""

  def list_user_sessions(self, user_id: str) -> list[dict[str, Any]]:
    with self._lock, self._connect() as conn:
      rows = conn.execute(
          "SELECT session_id, turns_json, summary, updated_at FROM sessions WHERE user_id = ? ORDER BY updated_at DESC LIMIT 10",
          (user_id,),
      ).fetchall()
      return [
          {
              "session_id": r["session_id"],
              "turn_count": len(json.loads(r["turns_json"])),
              "summary": r["summary"],
              "updated_at": r["updated_at"],
          }
          for r in rows
      ]

  def save_memory_facts(
      self, user_id: str, facts: list[dict[str, Any]]
  ) -> None:
    now = _utc_now_iso()
    with self._lock, self._connect() as conn:
      for fact in facts:
        fid = str(fact.get("fact_id") or _safe_segment(fact.get("fact", ""))[:48])
        payload = {**fact, "fact_id": fid, "updated_at": now}
        conn.execute(
            "INSERT OR REPLACE INTO memory_facts (user_id, fact_id, data_json, updated_at) VALUES (?, ?, ?, ?)",
            (user_id, fid, json.dumps(payload), now),
        )

  def search_memory_facts(
      self, user_id: str, query: str = "", limit: int = 12
  ) -> list[dict[str, Any]]:
    with self._lock, self._connect() as conn:
      rows = conn.execute(
          "SELECT data_json FROM memory_facts WHERE user_id = ? ORDER BY updated_at DESC LIMIT 50",
          (user_id,),
      ).fetchall()
    items = [json.loads(r["data_json"]) for r in rows]
    if not query.strip():
      return items[:limit]
    terms = [t for t in re.split(r"\W+", query.lower()) if len(t) > 2]
    scored = []
    for item in items:
      haystack = f"{item.get('fact', '')} {item.get('category', '')}".lower()
      score = sum(1 for t in terms if t in haystack)
      scored.append((score, item))
    scored.sort(key=lambda pair: (pair[0], pair[1].get("updated_at", "")), reverse=True)
    return [item for _, item in scored[:limit]]


class LocalFsArtifactStore(MediaArtifactStore):
  """Local filesystem mirror of GCS object layout under users/<user_hash>/books/<book_id>/."""

  def __init__(self, root_dir: Path) -> None:
    self._root = root_dir.resolve()
    self._root.mkdir(parents=True, exist_ok=True)

  def _target_path(self, user_id: str, book_id: str, relative_path: str) -> tuple[str, Path]:
    clean_rel = relative_path.lstrip("/")
    rel = f"users/{_user_namespace(user_id)}/books/{_safe_segment(book_id)}/{clean_rel}"
    dest = (self._root / rel).resolve()
    if self._root not in dest.parents:
      raise ValueError("Invalid artifact relative path.")
    return rel, dest

  def put_artifact(
      self,
      user_id: str,
      book_id: str,
      relative_path: str,
      data: bytes,
      content_type: str,
  ) -> str:
    rel, dest = self._target_path(user_id, book_id, relative_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return f"local://{rel}"

  def put_artifact_from_file(
      self,
      user_id: str,
      book_id: str,
      relative_path: str,
      file_path: Path,
      content_type: str,
  ) -> str:
    rel, dest = self._target_path(user_id, book_id, relative_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(file_path, dest)
    return f"local://{rel}"

  def _path_for_uri(self, uri: str) -> Path:
    if not uri.startswith("local://"):
      raise ValueError(f"Unsupported local artifact URI: {uri}")
    rel = uri[len("local://"):]
    path = (self._root / rel).resolve()
    if self._root not in path.parents or not path.is_file():
      raise FileNotFoundError(f"Artifact not found: {uri}")
    return path

  def get_text_artifact(self, uri: str) -> str:
    return self._path_for_uri(uri).read_text(encoding="utf-8")

  def get_artifact_range(
      self, uri: str, start: int = 0, end: int | None = None
  ) -> tuple[bytes, int, int, int]:
    path = self._path_for_uri(uri)
    total = path.stat().st_size
    if total == 0:
      return b"", 0, 0, 0
    if start < 0 or start >= total:
      raise ValueError("Requested range start is outside artifact size.")
    actual_end = total - 1 if end is None else min(end, total - 1)
    if actual_end < start:
      raise ValueError("Requested range end precedes start.")
    with path.open("rb") as fh:
      fh.seek(start)
      chunk = fh.read(actual_end - start + 1)
    return chunk, start, actual_end, total

  def generate_signed_url(
      self, uri: str, expires_sec: int = 900, on_error: Any = None
  ) -> str | None:
    return None

  def delete_book_artifacts(self, user_id: str, book_id: str) -> int:
    target = (
        self._root / "users" / _user_namespace(user_id) / "books" / _safe_segment(book_id)
    ).resolve()
    if not target.exists() or self._root not in target.parents:
      return 0
    count = sum(1 for p in target.rglob("*") if p.is_file())
    shutil.rmtree(target)
    return count
