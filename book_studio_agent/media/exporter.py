"""Book & Audiobook exporters: Plain Text (.txt), PDF (.pdf), and Audiobook Archive (.zip).

Uses ``fpdf2`` for rich multi-page PDF typesetting (title page, TOC, headings,
wrapped prose, and embedded PNG/JPEG chapter illustrations) with a deterministic
zero-dependency PDF 1.4 fallback so exports work reliably in any Python runtime.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import re
import tempfile
import textwrap
from typing import Any
import zipfile

from book_studio_agent.storage.interfaces import MediaArtifactStore


def _safe_filename(text: str, default: str = "book") -> str:
  slug = re.sub(r"[^a-zA-Z0-9]+", "_", (text or "").strip().lower()).strip("_")
  return (slug or default)[:48]


def _markdown_to_plain_text(md: str) -> str:
  """Converts chapter Markdown to clean, readable plain text."""
  lines: list[str] = []
  for raw in (md or "").splitlines():
    line = raw.rstrip()
    m_h2 = re.match(r"^##\s+(.+)$", line)
    m_h3 = re.match(r"^###\s+(.+)$", line)
    m_h1 = re.match(r"^#\s+(.+)$", line)
    if m_h1:
      title = m_h1.group(1).strip()
      lines.extend(["", title.upper(), "=" * min(72, len(title)), ""])
    elif m_h2:
      title = m_h2.group(1).strip()
      lines.extend(["", title, "-" * min(72, len(title)), ""])
    elif m_h3:
      lines.extend(["", m_h3.group(1).strip(), ""])
    else:
      cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
      cleaned = re.sub(r"\*([^*]+)\*", r"\1", cleaned)
      cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
      lines.append(cleaned)
  return "\n".join(lines).strip()


def _read_full_artifact_bytes(artifacts: MediaArtifactStore, uri: str) -> bytes:
  """Reads an entire binary artifact in bounded chunks via MediaArtifactStore.get_artifact_range."""
  buf = bytearray()
  offset = 0
  while True:
    chunk, _start, end, total = artifacts.get_artifact_range(uri, start=offset, end=None)
    if not chunk:
      break
    buf.extend(chunk)
    offset = end + 1
    if offset >= total:
      break
  return bytes(buf)


def _hydrate_chapter_prose(ch: dict[str, Any], artifacts: MediaArtifactStore) -> str:
  prose = str(ch.get("prose") or "").strip()
  if not prose and ch.get("prose_uri"):
    try:
      prose = artifacts.get_text_artifact(str(ch["prose_uri"])).strip()
    except Exception:
      prose = ""
  if not prose:
    prose = str(ch.get("summary") or f"Chapter {ch.get('order', '')}: {ch.get('title', '')}")
  return prose


def export_book_plain_text(
    book: dict[str, Any], artifacts: MediaArtifactStore
) -> tuple[bytes, str, str]:
  """Exports the complete book manuscript as clean UTF-8 plain text (.txt)."""
  title = str(book.get("title") or "Untitled Book")
  audience = str(book.get("target_audience") or "")
  thesis = str(book.get("thesis") or "")
  doc_type = str(book.get("doc_type") or "book").replace("_", " ").title()
  chapters = book.get("chapters", [])

  out: list[str] = [
      title.upper(),
      "=" * min(78, max(20, len(title))),
      f"Format: {doc_type}",
      f"Intended Audience: {audience}",
      f"Depth: {book.get('detail_level', 'standard')}",
      "",
      "THESIS",
      "------",
      thesis,
      "",
      "TABLE OF CONTENTS",
      "-----------------",
  ]
  for idx, ch in enumerate(chapters, 1):
    out.append(f"  {idx:02d}. {ch.get('title', f'Chapter {idx}')}")
  out.append("\n" + ("=" * 78) + "\n")

  for idx, ch in enumerate(chapters, 1):
    ch_title = str(ch.get("title") or f"Chapter {idx}")
    prose = _hydrate_chapter_prose(ch, artifacts)
    plain = _markdown_to_plain_text(prose)
    if not plain.lower().startswith(f"chapter {idx}"):
      out.extend([f"CHAPTER {idx}: {ch_title.upper()}", "-" * 72, ""])
    out.append(plain)
    out.append("\n" + ("-" * 78) + "\n")

  data = ("\n".join(out).strip() + "\n").encode("utf-8")
  filename = f"{_safe_filename(title)}.txt"
  return data, "text/plain; charset=utf-8", filename


def _pdf_escape_latin1(text: str) -> str:
  cleaned = text.encode("latin-1", errors="replace").decode("latin-1")
  return cleaned.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_minimal_stdlib_pdf(title: str, plain_text: str) -> bytes:
  """Zero-dependency valid PDF 1.4 writer (multi-page Helvetica paginated output)."""
  lines: list[str] = []
  for raw in plain_text.splitlines():
    if not raw.strip():
      lines.append("")
    else:
      lines.extend(textwrap.wrap(raw, width=84) or [""])

  lines_per_page = 46
  pages = [
      lines[i : i + lines_per_page] for i in range(0, max(1, len(lines)), lines_per_page)
  ]

  objects: list[bytes] = []
  # 1: Catalog, 2: Pages, 3: Font (Helvetica)
  page_obj_ids = [4 + i * 2 for i in range(len(pages))]
  kids = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
  objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
  objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode("ascii"))
  objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

  for idx, page_lines in enumerate(pages):
    content_id = 5 + idx * 2
    page_id = 4 + idx * 2
    _ = page_id
    objects.append(
        (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
        ).encode("ascii")
    )
    stream_cmds = ["BT", "/F1 10 Tf", "54 738 Td", "14 TL"]
    for ln in page_lines:
      stream_cmds.append(f"({_pdf_escape_latin1(ln)}) Tj T*")
    stream_cmds.append(
        f"ET BT /F1 8 Tf 280 28 Td ({_pdf_escape_latin1(title[:48])} - Page {idx + 1}/{len(pages)}) Tj ET"
    )
    stream_bytes = "\n".join(stream_cmds).encode("latin-1", errors="replace")
    objects.append(
        f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
        + stream_bytes
        + b"\nendstream"
    )

  buf = io.BytesIO()
  buf.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
  offsets = [0]
  for obj_idx, body in enumerate(objects, 1):
    offsets.append(buf.tell())
    buf.write(f"{obj_idx} 0 obj\n".encode("ascii"))
    buf.write(body)
    buf.write(b"\nendobj\n")
  xref_pos = buf.tell()
  buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
  buf.write(b"0000000000 65535 f \n")
  for off in offsets[1:]:
    buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
  buf.write(
      f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
  )
  return buf.getvalue()


def export_book_pdf(
    book: dict[str, Any], artifacts: MediaArtifactStore
) -> tuple[bytes, str, str]:
  """Exports the complete book as a formatted PDF (title page, TOC, chapters, illustrations)."""
  title = str(book.get("title") or "Untitled Book")
  filename = f"{_safe_filename(title)}.pdf"
  plain_bytes, _, _ = export_book_plain_text(book, artifacts)
  plain_text = plain_bytes.decode("utf-8", errors="replace")

  try:
    from fpdf import FPDF  # type: ignore[import-not-found]

    def _safe_l1(s: str) -> str:
      return s.encode("latin-1", errors="replace").decode("latin-1")

    pdf = FPDF(format="Letter")
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_margins(20, 20, 20)

    # Cover / Title Page
    pdf.add_page()
    pdf.ln(36)
    pdf.set_font("Helvetica", "B", 24)
    pdf.multi_cell(0, 12, _safe_l1(title))
    pdf.ln(6)
    pdf.set_font("Helvetica", "I", 12)
    doc_type = str(book.get("doc_type") or "book").replace("_", " ").title()
    pdf.multi_cell(0, 7, _safe_l1(f"{doc_type} · Intended Audience: {book.get('target_audience', '')}"))
    pdf.ln(8)
    pdf.set_font("Helvetica", "", 11)
    pdf.multi_cell(0, 6.5, _safe_l1(str(book.get("thesis") or "")))

    # Table of Contents
    pdf.ln(14)
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 9, "Table of Contents", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    chapters = book.get("chapters", [])
    for idx, ch in enumerate(chapters, 1):
      pdf.multi_cell(0, 6.5, _safe_l1(f"{idx:02d}. {ch.get('title', f'Chapter {idx}')}"))

    # Chapters
    with tempfile.TemporaryDirectory(prefix="book_pdf_img_") as tmp_dir:
      for idx, ch in enumerate(chapters, 1):
        pdf.add_page()
        ch_title = str(ch.get("title") or f"Chapter {idx}")
        pdf.set_font("Helvetica", "B", 16)
        pdf.multi_cell(0, 9, _safe_l1(f"Chapter {idx}: {ch_title}"))
        pdf.ln(4)

        # Optional raster illustration (PNG/JPEG)
        img_uri = str(ch.get("image_uri") or "")
        img_mime = str(ch.get("image_mime_type") or "")
        if img_uri and ("png" in img_mime or "jpeg" in img_mime or "jpg" in img_mime):
          try:
            img_bytes = _read_full_artifact_bytes(artifacts, img_uri)
            ext = "png" if "png" in img_mime else "jpg"
            img_path = Path(tmp_dir) / f"ch_{idx:02d}.{ext}"
            img_path.write_bytes(img_bytes)
            pdf.image(str(img_path), w=140)
            pdf.ln(6)
          except Exception:
            pass

        prose = _hydrate_chapter_prose(ch, artifacts)
        for raw_line in prose.splitlines():
          line = raw_line.strip()
          if not line:
            pdf.ln(3)
            continue
          if line.startswith("## "):
            continue  # Chapter title already printed
          if line.startswith("### "):
            pdf.ln(3)
            pdf.set_font("Helvetica", "B", 12.5)
            pdf.multi_cell(0, 7, _safe_l1(line[4:].strip()))
            pdf.ln(1)
            pdf.set_font("Helvetica", "", 10.5)
          else:
            cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
            cleaned = re.sub(r"\*([^*]+)\*", r"\1", cleaned)
            cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
            pdf.set_font("Helvetica", "", 10.5)
            pdf.multi_cell(0, 6, _safe_l1(cleaned))

    raw_pdf = bytes(pdf.output())
    return raw_pdf, "application/pdf", filename
  except Exception:
    return _build_minimal_stdlib_pdf(title, plain_text), "application/pdf", filename


def export_audiobook_zip(
    book: dict[str, Any], artifacts: MediaArtifactStore
) -> tuple[bytes, str, str]:
  """Exports all numbered chapter audio files, playlist.m3u, and TTS JSON manifests as a .zip."""
  title = str(book.get("title") or "Untitled Book")
  slug = _safe_filename(title)
  chapters = book.get("chapters", [])

  buf = io.BytesIO()
  playlist_lines = ["#EXTM3U", f"#PLAYLIST:{title}"]
  manifest_chapters: list[dict[str, Any]] = []
  audio_files_added = 0

  with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for idx, ch in enumerate(chapters, 1):
      ch_title = str(ch.get("title") or f"Chapter {idx}")
      ch_slug = _safe_filename(ch_title, f"chapter_{idx:02d}")
      audio_uri = str(ch.get("audio_uri") or "")
      entry: dict[str, Any] = {
          "chapter_index": idx,
          "title": ch_title,
          "duration_sec": float(ch.get("duration_sec") or 0.0),
          "audio_file": "",
          "tts_manifest_file": "",
      }
      if audio_uri:
        try:
          audio_bytes = _read_full_artifact_bytes(artifacts, audio_uri)
          mime = str(ch.get("audio_mime_type") or "")
          ext = "mp3" if "mpeg" in mime or audio_uri.endswith(".mp3") else "wav"
          arc_audio = f"{idx:02d}_{ch_slug}.{ext}"
          zf.writestr(arc_audio, audio_bytes)
          audio_files_added += 1
          dur_int = max(1, int(round(entry["duration_sec"])))
          playlist_lines.append(f"#EXTINF:{dur_int},{idx:02d} - {ch_title}")
          playlist_lines.append(arc_audio)
          entry["audio_file"] = arc_audio
        except Exception:
          pass

      tts_uri = str(ch.get("tts_manifest_uri") or "")
      if tts_uri:
        try:
          tts_text = artifacts.get_text_artifact(tts_uri)
          arc_tts = f"tts_manifests/{idx:02d}_{ch_slug}_tts.json"
          zf.writestr(arc_tts, tts_text.encode("utf-8"))
          entry["tts_manifest_file"] = arc_tts
        except Exception:
          pass

      manifest_chapters.append(entry)

    if audio_files_added == 0:
      raise FileNotFoundError("No generated audiobook tracks are available yet for this book.")

    zf.writestr("playlist.m3u", ("\n".join(playlist_lines) + "\n").encode("utf-8"))
    zf.writestr(
        "audiobook_manifest.json",
        json.dumps(
            {
                "book_id": book.get("book_id", ""),
                "title": title,
                "voice_name": book.get("voice_name", ""),
                "narration_style": book.get("narration_style", ""),
                "detail_level": book.get("detail_level", "standard"),
                "total_tracks": audio_files_added,
                "chapters": manifest_chapters,
            },
            indent=2,
        ).encode("utf-8"),
    )

  return buf.getvalue(), "application/zip", f"{slug}_audiobook.zip"
