"""Production Google Cloud storage backends: Cloud Firestore and Cloud Storage (GCS).

All Firestore records and GCS objects are partitioned under the collision-free
hashed user profile (``users/<u_sha256>/books/<book_id>/...``). Chapter prose,
spoken narration scripts, illustrations, and MP3 audio live in GCS so Firestore
documents stay compact and well under the 1 MiB document size limit.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import re
from typing import Any
import uuid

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


def _validate_doc_id(raw: str, label: str = "id") -> str:
  cleaned = str(raw or "").strip()
  if not cleaned or len(cleaned) > 128 or "/" in cleaned or ".." in cleaned:
    raise ValueError(f"Invalid Firestore document {label}.")
  if not re.fullmatch(r"[A-Za-z0-9._-]+", cleaned):
    raise ValueError(f"Invalid characters in Firestore document {label}.")
  return cleaned


def _safe_rel_path(raw: str) -> str:
  rel = raw.lstrip("/")
  parts = [p for p in rel.split("/") if p]
  if not parts or any(p in (".", "..") for p in parts):
    raise ValueError("Invalid relative artifact path.")
  return "/".join(parts)


class FirestoreBookStateStore(BookStateStore):
  """Transactional Firestore store for book metadata, jobs, confirmations, and cursors."""

  def __init__(self, project_id: str, database: str = "(default)") -> None:
    from google.cloud import firestore  # type: ignore[import-not-found]
    from google.cloud.firestore_v1.base_query import FieldFilter  # type: ignore[import-not-found]

    self._firestore = firestore
    self._field_filter = FieldFilter
    self._db = firestore.Client(project=project_id, database=database)

  def _user_doc(self, user_id: str) -> Any:
    return self._db.collection("users").document(_user_namespace(user_id))

  def save_book(self, user_id: str, book: dict[str, Any]) -> None:
    book_id = _validate_doc_id(book["book_id"], "book_id")
    payload = dict(book)
    payload["updated_at"] = _utc_now_iso()
    self._user_doc(user_id).collection("books").document(book_id).set(payload)

  def get_book(self, user_id: str, book_id: str) -> dict[str, Any] | None:
    bid = _validate_doc_id(book_id, "book_id")
    snap = self._user_doc(user_id).collection("books").document(bid).get()
    return snap.to_dict() if snap.exists else None

  def list_books(self, user_id: str) -> list[dict[str, Any]]:
    docs = (
        self._user_doc(user_id)
        .collection("books")
        .order_by("updated_at", direction="DESCENDING")
        .stream()
    )
    return [d.to_dict() for d in docs]

  def delete_book(self, user_id: str, book_id: str) -> bool:
    bid = _validate_doc_id(book_id, "book_id")
    udoc = self._user_doc(user_id)
    ref = udoc.collection("books").document(bid)
    if not ref.get().exists:
      return False
    ref.delete()
    udoc.collection("playback_cursors").document(bid).delete()
    # Cascade delete orphaned jobs and confirmations referencing this book.
    for jdoc in udoc.collection("jobs").where(
        filter=self._field_filter("book_id", "==", bid)
    ).stream():
      jdoc.reference.delete()
    for cdoc in udoc.collection("confirmations").where(
        filter=self._field_filter("book_id", "==", bid)
    ).stream():
      cdoc.reference.delete()
    return True

  def save_job(self, user_id: str, job: dict[str, Any]) -> None:
    jid = _validate_doc_id(job["job_id"], "job_id")
    payload = dict(job)
    payload["updated_at"] = _utc_now_iso()
    self._user_doc(user_id).collection("jobs").document(jid).set(payload)

  def get_job(self, user_id: str, job_id: str) -> dict[str, Any] | None:
    jid = _validate_doc_id(job_id, "job_id")
    snap = self._user_doc(user_id).collection("jobs").document(jid).get()
    return snap.to_dict() if snap.exists else None

  def find_active_job_for_book(self, user_id: str, book_id: str) -> dict[str, Any] | None:
    bid = _validate_doc_id(book_id, "book_id")
    docs = (
        self._user_doc(user_id)
        .collection("jobs")
        .where(filter=self._field_filter("book_id", "==", bid))
        .stream()
    )
    for d in docs:
      data = d.to_dict() or {}
      if data.get("status") in ("QUEUED", "RUNNING"):
        return data
    return None

  def list_jobs(self, user_id: str, limit: int = 10) -> list[dict[str, Any]]:
    docs = self._user_doc(user_id).collection("jobs").stream()
    jobs = [d.to_dict() or {} for d in docs]
    jobs.sort(key=lambda j: str(j.get("updated_at") or ""), reverse=True)
    return jobs[: max(1, int(limit))]

  def mutate_book_atomic(
      self, user_id: str, book_id: str, mutator: Any
  ) -> dict[str, Any] | None:
    bid = _validate_doc_id(book_id, "book_id")
    ref = self._user_doc(user_id).collection("books").document(bid)
    transaction = self._db.transaction()

    @self._firestore.transactional
    def _apply(tx: Any) -> dict[str, Any] | None:
      snap = ref.get(transaction=tx)
      if not snap.exists:
        return None
      updated = mutator(dict(snap.to_dict() or {}))
      if updated is None:
        return None
      updated["updated_at"] = _utc_now_iso()
      tx.set(ref, updated)
      return updated

    return _apply(transaction)

  def mutate_job_atomic(
      self, user_id: str, job_id: str, mutator: Any
  ) -> dict[str, Any] | None:
    jid = _validate_doc_id(job_id, "job_id")
    ref = self._user_doc(user_id).collection("jobs").document(jid)
    transaction = self._db.transaction()

    @self._firestore.transactional
    def _apply(tx: Any) -> dict[str, Any] | None:
      snap = ref.get(transaction=tx)
      if not snap.exists:
        return None
      updated = mutator(dict(snap.to_dict() or {}))
      if updated is None:
        return None
      updated["updated_at"] = _utc_now_iso()
      tx.set(ref, updated)
      return updated

    return _apply(transaction)

  def complete_job_and_book_atomic(
      self, user_id: str, job: dict[str, Any], book: dict[str, Any]
  ) -> None:
    jid = _validate_doc_id(job["job_id"], "job_id")
    bid = _validate_doc_id(book["book_id"], "book_id")
    now = _utc_now_iso()
    j_payload = {**job, "updated_at": now}
    b_payload = {**book, "updated_at": now}
    udoc = self._user_doc(user_id)
    batch = self._db.batch()
    batch.set(udoc.collection("books").document(bid), b_payload)
    batch.set(udoc.collection("jobs").document(jid), j_payload)
    batch.commit()

  def mark_stale_running_jobs_failed(self, reason: str = "") -> int:
    # GCP Cloud Tasks uses per-chapter leases/retries; no global startup sweep runs here.
    return 0

  def save_confirmation(self, user_id: str, confirmation: dict[str, Any]) -> None:
    cid = _validate_doc_id(confirmation["confirmation_id"], "confirmation_id")
    payload = dict(confirmation)
    payload.setdefault("book_id", str((payload.get("summary") or {}).get("book_id", "")))
    payload["updated_at"] = _utc_now_iso()
    self._user_doc(user_id).collection("confirmations").document(cid).set(payload)

  def get_confirmation(
      self, user_id: str, confirmation_id: str
  ) -> dict[str, Any] | None:
    cid = _validate_doc_id(confirmation_id, "confirmation_id")
    snap = self._user_doc(user_id).collection("confirmations").document(cid).get()
    return snap.to_dict() if snap.exists else None

  def claim_confirmation_atomic(
      self, user_id: str, confirmation_id: str, new_status: str
  ) -> dict[str, Any] | None:
    cid = _validate_doc_id(confirmation_id, "confirmation_id")
    ref = self._user_doc(user_id).collection("confirmations").document(cid)
    transaction = self._db.transaction()

    @self._firestore.transactional
    def _claim(tx: Any) -> dict[str, Any] | None:
      snap = ref.get(transaction=tx)
      if not snap.exists:
        return None
      data = snap.to_dict() or {}
      if data.get("status") != "PENDING":
        return None
      updated = {**data, "status": new_status, "updated_at": _utc_now_iso()}
      tx.set(ref, updated)
      return updated

    return _claim(transaction)

  def list_pending_confirmations(self, user_id: str) -> list[dict[str, Any]]:
    docs = (
        self._user_doc(user_id)
        .collection("confirmations")
        .where(filter=self._field_filter("status", "==", "PENDING"))
        .stream()
    )
    return [d.to_dict() for d in docs]

  def save_playback_cursor(
      self, user_id: str, book_id: str, cursor: dict[str, Any]
  ) -> None:
    bid = _validate_doc_id(book_id, "book_id")
    payload = dict(cursor)
    payload["updated_at"] = _utc_now_iso()
    self._user_doc(user_id).collection("playback_cursors").document(bid).set(payload)

  def get_playback_cursor(
      self, user_id: str, book_id: str
  ) -> dict[str, Any] | None:
    bid = _validate_doc_id(book_id, "book_id")
    snap = self._user_doc(user_id).collection("playback_cursors").document(bid).get()
    return snap.to_dict() if snap.exists else None


class FirestoreSessionMemoryStore(SessionMemoryStore):
  """Subcollection-backed Firestore store avoiding 1 MiB limits and lost updates."""

  def __init__(self, project_id: str, database: str = "(default)") -> None:
    from google.cloud import firestore  # type: ignore[import-not-found]

    self._firestore = firestore
    self._db = firestore.Client(project=project_id, database=database)

  def _session_ref(self, user_id: str, session_id: str) -> Any:
    sid = _validate_doc_id(session_id, "session_id")
    return (
        self._db.collection("users")
        .document(_user_namespace(user_id))
        .collection("sessions")
        .document(sid)
    )

  def append_turn(
      self, user_id: str, session_id: str, turn: dict[str, Any]
  ) -> None:
    sref = self._session_ref(user_id, session_id)
    now = _utc_now_iso()
    turn_id = f"{int(datetime.now(timezone.utc).timestamp() * 1_000_000):018d}_{uuid.uuid4().hex[:6]}"
    batch = self._db.batch()
    batch.set(
        sref,
        {
            "session_id": _validate_doc_id(session_id, "session_id"),
            "updated_at": now,
            "turn_count": self._firestore.Increment(1),
        },
        merge=True,
    )
    batch.set(sref.collection("turns").document(turn_id), {**turn, "turn_id": turn_id})
    batch.commit()

  def get_session_turns(
      self, user_id: str, session_id: str
  ) -> list[dict[str, Any]]:
    docs = (
        self._session_ref(user_id, session_id)
        .collection("turns")
        .order_by("turn_id")
        .stream()
    )
    return [d.to_dict() for d in docs]

  def replace_session_turns(
      self,
      user_id: str,
      session_id: str,
      turns: list[dict[str, Any]],
      summary: str,
  ) -> None:
    sref = self._session_ref(user_id, session_id)
    # Chunk deletes/writes into batches of <=400 ops (Firestore limit is 500).
    existing = list(sref.collection("turns").stream())
    for i in range(0, len(existing), 400):
      batch = self._db.batch()
      for doc in existing[i : i + 400]:
        batch.delete(doc.reference)
      batch.commit()
    base_ts = int(datetime.now(timezone.utc).timestamp() * 1_000_000)
    for i in range(0, len(turns), 400):
      batch = self._db.batch()
      for offset, t in enumerate(turns[i : i + 400]):
        tid = f"{base_ts + i + offset:018d}_{uuid.uuid4().hex[:6]}"
        batch.set(sref.collection("turns").document(tid), {**t, "turn_id": tid})
      batch.commit()
    sref.set(
        {
            "session_id": _validate_doc_id(session_id, "session_id"),
            "summary": summary,
            "turn_count": len(turns),
            "updated_at": _utc_now_iso(),
        },
        merge=True,
    )

  def get_session_summary(self, user_id: str, session_id: str) -> str:
    snap = self._session_ref(user_id, session_id).get()
    if not snap.exists:
      return ""
    return str((snap.to_dict() or {}).get("summary", ""))

  def list_user_sessions(self, user_id: str) -> list[dict[str, Any]]:
    docs = (
        self._db.collection("users")
        .document(_user_namespace(user_id))
        .collection("sessions")
        .order_by("updated_at", direction="DESCENDING")
        .limit(10)
        .stream()
    )
    out = []
    for d in docs:
      raw = d.to_dict() or {}
      out.append({
          "session_id": raw.get("session_id", d.id),
          "turn_count": int(raw.get("turn_count", 0) or 0),
          "summary": raw.get("summary", ""),
          "updated_at": raw.get("updated_at", ""),
      })
    return out

  def save_memory_facts(
      self, user_id: str, facts: list[dict[str, Any]]
  ) -> None:
    col = (
        self._db.collection("users")
        .document(_user_namespace(user_id))
        .collection("memories")
    )
    for fact in facts:
      raw_fid = str(fact.get("fact_id") or hashlib.sha256(str(fact.get("fact", "")).encode("utf-8")).hexdigest()[:16])
      fid = _validate_doc_id(raw_fid, "fact_id")
      col.document(fid).set({**fact, "fact_id": fid, "updated_at": _utc_now_iso()}, merge=True)

  def search_memory_facts(
      self, user_id: str, query: str = "", limit: int = 12
  ) -> list[dict[str, Any]]:
    docs = (
        self._db.collection("users")
        .document(_user_namespace(user_id))
        .collection("memories")
        .order_by("updated_at", direction="DESCENDING")
        .limit(50)
        .stream()
    )
    items = [d.to_dict() for d in docs]
    if not query.strip():
      return items[:limit]
    terms = [t for t in re.split(r"\W+", query.lower()) if len(t) > 2]
    scored: list[tuple[int, dict[str, Any]]] = []
    for item in items:
      haystack = f"{item.get('fact', '')} {item.get('category', '')}".lower()
      score = sum(1 for t in terms if t in haystack)
      scored.append((score, item))
    scored.sort(key=lambda pair: (pair[0], pair[1].get("updated_at", "")), reverse=True)
    return [item for _, item in scored[:limit]]


class GcsMediaArtifactStore(MediaArtifactStore):
  """Stores user books, chapter texts, illustrations, and audio in GCS under the user profile."""

  def __init__(self, bucket_name: str, project_id: str = "") -> None:
    from google.cloud import storage  # type: ignore[import-not-found]

    self._client = storage.Client(project=project_id or None)
    self._bucket_name = bucket_name
    self._bucket = self._client.bucket(bucket_name)

  def _blob_name(self, user_id: str, book_id: str, relative_path: str) -> str:
    bid = _validate_doc_id(book_id, "book_id")
    clean_rel = _safe_rel_path(relative_path)
    return f"users/{_user_namespace(user_id)}/books/{bid}/{clean_rel}"

  def put_artifact(
      self,
      user_id: str,
      book_id: str,
      relative_path: str,
      data: bytes,
      content_type: str,
  ) -> str:
    blob_name = self._blob_name(user_id, book_id, relative_path)
    blob = self._bucket.blob(blob_name)
    blob.upload_from_string(data, content_type=content_type)
    return f"gs://{self._bucket_name}/{blob_name}"

  def put_artifact_from_file(
      self,
      user_id: str,
      book_id: str,
      relative_path: str,
      file_path: Path,
      content_type: str,
  ) -> str:
    blob_name = self._blob_name(user_id, book_id, relative_path)
    blob = self._bucket.blob(blob_name)
    blob.upload_from_filename(str(file_path), content_type=content_type)
    return f"gs://{self._bucket_name}/{blob_name}"

  def _blob_for_uri(self, uri: str) -> Any:
    prefix = f"gs://{self._bucket_name}/"
    if not uri.startswith(prefix):
      raise ValueError(f"Unsupported GCS artifact URI: {uri}")
    return self._bucket.blob(uri[len(prefix):])

  def get_text_artifact(self, uri: str) -> str:
    return self._blob_for_uri(uri).download_as_text(encoding="utf-8")

  def get_artifact_range(
      self, uri: str, start: int = 0, end: int | None = None
  ) -> tuple[bytes, int, int, int]:
    blob = self._blob_for_uri(uri)
    blob.reload()
    total = int(blob.size or 0)
    if total == 0:
      return b"", 0, 0, 0
    if start < 0 or start >= total:
      raise ValueError("Requested range start is outside artifact size.")
    actual_end = total - 1 if end is None else min(end, total - 1)
    if actual_end < start:
      raise ValueError("Requested range end precedes start.")
    # Cap un-ranged/open-ended proxy downloads to 4 MiB chunks to protect container RAM.
    max_chunk = 4 * 1024 * 1024
    if actual_end - start + 1 > max_chunk:
      actual_end = start + max_chunk - 1
    chunk = blob.download_as_bytes(start=start, end=actual_end)
    return chunk, start, actual_end, total

  def generate_signed_url(
      self, uri: str, expires_sec: int = 900, on_error: Any = None
  ) -> str | None:
    """Signs a GCS V4 URL using Workload Identity IAM ``signBlob`` when no local key exists."""
    try:
      blob = self._blob_for_uri(uri)
      exp = timedelta(seconds=max(60, expires_sec))
      import google.auth  # type: ignore[import-not-found]
      from google.auth.transport.requests import Request as AuthRequest  # type: ignore[import-not-found]

      creds, _ = google.auth.default()
      if hasattr(creds, "signer") and getattr(creds, "signer", None) is not None:
        return str(blob.generate_signed_url(version="v4", expiration=exp, method="GET"))
      if not creds.valid:
        creds.refresh(AuthRequest())
      sa_email = getattr(creds, "service_account_email", "")
      token = getattr(creds, "token", "")
      if sa_email and token:
        return str(
            blob.generate_signed_url(
                version="v4",
                expiration=exp,
                method="GET",
                service_account_email=sa_email,
                access_token=token,
            )
        )
      return None
    except Exception as exc:
      if on_error is not None:
        try:
          on_error(type(exc).__name__)
        except Exception:
          pass
      return None

  def delete_book_artifacts(self, user_id: str, book_id: str) -> int:
    bid = _validate_doc_id(book_id, "book_id")
    prefix = f"users/{_user_namespace(user_id)}/books/{bid}/"
    deleted = 0
    # Purge both live and noncurrent object versions for deletion compliance.
    for blob in self._client.list_blobs(
        self._bucket_name, prefix=prefix, versions=True
    ):
      blob.delete(generation=blob.generation)
      deleted += 1
    return deleted
