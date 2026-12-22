"""Deterministic chapter section planning, anti-overlap context, and TTS JSON chunking.

Solves two core long-form generation challenges:
1. Prevents short chapter summaries by decomposing each chapter into explicit,
   non-overlapping sections drafted one LLM API call at a time with a rolling
   continuity ledger (covered summaries + prior section ending + reserved future
   section titles).
2. Produces both plain-text manuscripts and structured JSON TTS manifests
   pre-chunked on sentence/paragraph boundaries within TTS payload limits so
   long chapters can be synthesized a few chunks at a time and stitched cleanly.
"""

from __future__ import annotations

import json
import re
from typing import Any

from book_studio_agent.config import DEFAULT_VOICE_NAME
from book_studio_agent.schemas import ALLOWED_DETAIL_LEVELS, normalize_voice_name


DETAIL_PROFILES: dict[str, dict[str, Any]] = {
    "concise": {
        "detail_level": "concise",
        "sections_per_chapter": 3,
        "target_words_per_section": 350,
        "model_role": "fast_utility",
        "thinking_level": "LOW",
        "tts_max_chars": 1800,
        "tts_batch_size": 3,
    },
    "standard": {
        "detail_level": "standard",
        "sections_per_chapter": 5,
        "target_words_per_section": 600,
        "model_role": "production_pro",
        "thinking_level": "MEDIUM",
        "tts_max_chars": 1800,
        "tts_batch_size": 3,
    },
    "deep": {
        "detail_level": "deep",
        "sections_per_chapter": 7,
        "target_words_per_section": 800,
        "model_role": "production_pro",
        "thinking_level": "HIGH",
        "tts_max_chars": 1800,
        "tts_batch_size": 2,
    },
}

STYLE_PROMPT_MAP: dict[str, str] = {
    "auto": "Natural, warm, clear audiobook narrator pacing.",
    "documentary": "Authoritative, calm documentary narrator with crisp diction.",
    "conversational": "Friendly, engaging conversational narrator.",
    "executive_brief": "Crisp, confident executive briefing tone.",
    "storyteller": "Expressive storyteller with engaging pacing and pauses.",
    "academic": "Measured, articulate university lecturer tone.",
}

_SECTION_TEMPLATES: dict[int, list[tuple[str, str]]] = {
    3: [
        ("Foundations & Core Context", "Introduce the problem space, key terms, and why this chapter matters for the audience."),
        ("Deep Mechanics & Worked Walkthrough", "Explain how the architecture, methodology, or narrative actually works with concrete examples."),
        ("Practical Takeaways & Transition", "Synthesize key lessons, trade-offs, and bridge cleanly into the next chapter."),
    ],
    5: [
        ("Problem Framing & Mental Models", "Ground the reader in the real-world motivation, core definitions, and mental model."),
        ("Architecture & Core Mechanics", "Unpack the primary concepts, components, and causal mechanics step by step."),
        ("Concrete Walkthrough & Real-World Scenario", "Demonstrate the concepts through an end-to-end worked example tailored to the audience."),
        ("Trade-Offs, Failure Modes & Edge Cases", "Analyze common pitfalls, operational limits, and how practitioners avoid them."),
        ("Actionable Playbook & Chapter Synthesis", "Summarize concrete guidelines, decision criteria, and transition into the next chapter."),
    ],
    7: [
        ("Historical Context & Problem Motivation", "Establish why this topic exists, what fails without it, and the stakes for the reader."),
        ("Core Principles & Formal Foundations", "Define foundational principles, vocabulary, and conceptual boundaries precisely."),
        ("System Design & Detailed Mechanics", "Walk through internal mechanics, interactions, and data or narrative flows in depth."),
        ("End-to-End Worked Example", "Provide a rich, concrete step-by-step scenario applying the concepts from start to finish."),
        ("Comparative Trade-Offs & Design Alternatives", "Compare competing approaches objectively with clear criteria for when to choose each."),
        ("Pitfalls, Failure Modes & Hardening", "Examine realistic failure scenarios, edge cases, and defensive best practices."),
        ("Implementation Playbook & Forward Bridge", "Distill an actionable checklist and connect directly into the upcoming chapter."),
    ],
}


def select_drafting_strategy(
    detail_level: str = "standard",
    doc_type: str = "book",
    chapter_count: int = 4,
) -> dict[str, Any]:
  """Selects the optimal model tier, section count, and chunk parameters for book scale."""
  level = str(detail_level or "standard").strip().lower()
  if level not in ALLOWED_DETAIL_LEVELS:
    level = "standard"
  profile = dict(DETAIL_PROFILES[level])
  # Very long books (>8 chapters) at standard depth cap section count at 4 to keep runtime bounded.
  if level == "standard" and chapter_count >= 9:
    profile["sections_per_chapter"] = 4
  if doc_type == "white_paper" and level == "standard":
    profile["sections_per_chapter"] = 4
    profile["target_words_per_section"] = 550
  profile["estimated_chapter_words"] = (
      profile["sections_per_chapter"] * profile["target_words_per_section"]
  )
  return profile


def build_deterministic_section_plan(
    *,
    chapter_index: int,
    total_chapters: int,
    chapter_title: str,
    chapter_summary: str,
    detail_level: str = "standard",
    doc_type: str = "book",
    chapter_count: int | None = None,
    llm_sections_json: str = "",
) -> list[dict[str, Any]]:
  """Builds a deterministic, non-overlapping list of section specs for one chapter."""
  strategy = select_drafting_strategy(
      detail_level=detail_level,
      doc_type=doc_type,
      chapter_count=chapter_count or total_chapters,
  )
  n_sections = int(strategy["sections_per_chapter"])
  target_words = int(strategy["target_words_per_section"])

  # Optional: accept structured section titles/objectives from an LLM planner call if valid.
  parsed_custom: list[dict[str, str]] = []
  if llm_sections_json:
    try:
      cleaned = llm_sections_json.strip()
      match = re.search(r"\[[\s\S]*\]", cleaned)
      if match:
        raw_list = json.loads(match.group(0))
        if isinstance(raw_list, list):
          for item in raw_list:
            if isinstance(item, dict) and str(item.get("title", "")).strip():
              parsed_custom.append({
                  "title": str(item["title"]).strip()[:140],
                  "objective": str(item.get("objective") or item.get("focus") or "").strip()[:360],
              })
    except Exception:
      parsed_custom = []

  template_key = 3 if n_sections <= 3 else (7 if n_sections >= 7 else 5)
  defaults = _SECTION_TEMPLATES[template_key][:n_sections]

  sections: list[dict[str, Any]] = []
  for i in range(n_sections):
    if i < len(parsed_custom):
      sec_title = parsed_custom[i]["title"]
      sec_obj = parsed_custom[i]["objective"] or defaults[min(i, len(defaults) - 1)][1]
    else:
      base_title, base_obj = defaults[min(i, len(defaults) - 1)]
      sec_title = f"{base_title}: {chapter_title}" if i == 0 else base_title
      sec_obj = f"{base_obj} Focus specifically on '{chapter_title}' ({chapter_summary})."

    sections.append({
        "section_index": i + 1,
        "total_sections": n_sections,
        "title": sec_title,
        "objective": sec_obj,
        "target_words": target_words,
        "status": "PENDING",
    })

  # Annotate explicit non-overlap boundaries onto every section spec.
  all_titles = [s["title"] for s in sections]
  for i, sec in enumerate(sections):
    sec["prior_section_titles"] = all_titles[:i]
    sec["upcoming_section_titles"] = all_titles[i + 1 :]
  return sections


def build_section_planner_prompt(
    *,
    book_title: str,
    thesis: str,
    audience: str,
    doc_type: str,
    chapter_index: int,
    total_chapters: int,
    chapter_title: str,
    chapter_summary: str,
    all_chapter_titles: list[str],
    sections_per_chapter: int,
) -> str:
  """Prompt asking the LLM for distinct, mutually-exclusive section titles & objectives."""
  toc_str = "\n".join(f"  {i + 1}. {t}" for i, t in enumerate(all_chapter_titles))
  return (
      f"Plan exactly {sections_per_chapter} distinct, non-overlapping sections for "
      f"Chapter {chapter_index} of {total_chapters}: '{chapter_title}' "
      f"in the {doc_type} '{book_title}'.\n"
      f"Audience: {audience}\n"
      f"Book Thesis: {thesis}\n"
      f"Chapter Summary: {chapter_summary}\n"
      f"Full Book TOC (do NOT steal topics owned by other chapters):\n{toc_str}\n\n"
      f"Return ONLY a JSON array of {sections_per_chapter} objects, each with keys "
      f"'title' (concise section heading) and 'objective' (1-2 sentences defining what "
      "this section uniquely covers and what it leaves to other sections)."
  )


def build_section_drafting_prompt(
    *,
    book_title: str,
    thesis: str,
    audience: str,
    doc_type: str,
    chapter_index: int,
    total_chapters: int,
    chapter_title: str,
    chapter_summary: str,
    all_chapter_titles: list[str],
    section_spec: dict[str, Any],
    covered_section_summaries: list[str],
    previous_section_tail: str,
) -> str:
  """Builds a single-section drafting prompt with anti-overlap continuity context."""
  sec_idx = section_spec["section_index"]
  tot_sec = section_spec["total_sections"]
  sec_title = section_spec["title"]
  sec_obj = section_spec["objective"]
  target_words = section_spec.get("target_words", 600)
  upcoming = section_spec.get("upcoming_section_titles") or []
  other_chapters = [
      f"Ch {i + 1}: {t}"
      for i, t in enumerate(all_chapter_titles)
      if i + 1 != chapter_index
  ]

  covered_block = (
      "\n".join(f"- {s}" for s in covered_section_summaries)
      if covered_section_summaries
      else "- None yet (this is the opening section of the chapter)."
  )
  tail_block = (
      previous_section_tail.strip()[-480:]
      if previous_section_tail.strip()
      else "(Start of chapter — open cleanly without repeating the book title or generic disclaimers.)"
  )
  upcoming_block = (
      "\n".join(f"- {t}" for t in upcoming)
      if upcoming
      else "- None (this is the closing section of the chapter; conclude cleanly and bridge to the next chapter if any)."
  )
  other_ch_block = "; ".join(other_chapters[:10]) if other_chapters else "None"

  return (
      f"You are writing a full, publication-grade {doc_type}: '{book_title}'.\n"
      f"Audience: {audience}\n"
      f"Book Thesis: {thesis}\n"
      f"Current Chapter: Chapter {chapter_index} of {total_chapters} — {chapter_title}\n"
      f"Chapter Scope: {chapter_summary}\n"
      f"Other Chapters (DO NOT duplicate their material): {other_ch_block}\n\n"
      f"=== CURRENT SECTION TO WRITE ({sec_idx} of {tot_sec}) ===\n"
      f"Heading: ### {sec_title}\n"
      f"Unique Objective: {sec_obj}\n"
      f"Target Length: ~{target_words} words of rich, substantive prose.\n\n"
      f"=== ALREADY COVERED IN THIS CHAPTER (DO NOT REPEAT OR RE-INTRODUCE) ===\n"
      f"{covered_block}\n\n"
      f"=== IMMEDIATELY PRECEDING PARAGRAPH (FOR SMOOTH CONTINUITY ONLY) ===\n"
      f"{tail_block}\n\n"
      f"=== UPCOMING SECTIONS (RESERVED — DO NOT PRE-EMPT) ===\n"
      f"{upcoming_block}\n\n"
      "Writing Rules:\n"
      f"1. Start with the exact Markdown heading `### {sec_title}`.\n"
      f"2. Write ~{target_words} words of deep, concrete, engaging narrative prose with specific examples, explanations, and analysis—NOT a high-level summary or bullet stub.\n"
      "3. Continue seamlessly from the preceding paragraph without restating earlier points.\n"
      "4. Do NOT write any of the upcoming sections or add meta-commentary about writing a section."
  )


def summarize_section_for_ledger(section_title: str, section_prose: str) -> str:
  """Deterministic compact ledger entry preventing overlap in subsequent API calls."""
  plain = re.sub(r"^#+\s+.*$", "", section_prose, flags=re.MULTILINE)
  plain = re.sub(r"\s+", " ", plain).strip()
  sentences = re.split(r"(?<=[.!?])\s+", plain)
  digest = " ".join(sentences[:2])[:260].strip()
  return f"Section '{section_title}': {digest}"


def split_text_for_tts(text: str, max_chars: int = 1800) -> list[str]:
  """Deterministically splits text on paragraph/sentence boundaries under max_chars."""
  cleaned = re.sub(r"\r\n?", "\n", (text or "").strip())
  if not cleaned:
    return []
  paragraphs = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
  chunks: list[str] = []
  cur = ""
  for para in paragraphs:
    if len(para) <= max_chars:
      if cur and len(cur) + len(para) + 2 <= max_chars:
        cur = f"{cur}\n\n{para}"
      else:
        if cur:
          chunks.append(cur)
        cur = para
    else:
      if cur:
        chunks.append(cur)
        cur = ""
      sentences = re.split(r"(?<=[.!?])\s+", para)
      for sent in sentences:
        if len(sent) > max_chars:
          if cur:
            chunks.append(cur)
            cur = ""
          # Split overly long sentence on word boundaries
          words = sent.split(" ")
          piece = ""
          for w in words:
            if len(piece) + len(w) + 1 <= max_chars:
              piece = f"{piece} {w}".strip()
            else:
              if piece:
                chunks.append(piece)
              piece = w[:max_chars]
          if piece:
            chunks.append(piece)
        elif len(cur) + len(sent) + 1 <= max_chars:
          cur = f"{cur} {sent}".strip()
        else:
          chunks.append(cur)
          cur = sent
  if cur:
    chunks.append(cur)
  return chunks


def build_tts_chunk_manifest(
    *,
    book_id: str,
    chapter_id: str,
    chapter_index: int,
    chapter_title: str,
    sections: list[dict[str, Any]],
    voice_name: str = DEFAULT_VOICE_NAME,
    narration_style: str = "auto",
    max_chunk_chars: int = 1800,
) -> dict[str, Any]:
  """Builds a structured JSON manifest ready for batched TTS synthesis and stitching."""
  canonical_voice = normalize_voice_name(voice_name)
  style_prompt = STYLE_PROMPT_MAP.get(
      narration_style, narration_style or STYLE_PROMPT_MAP["auto"]
  )
  chunk_entries: list[dict[str, Any]] = []
  chunk_idx = 0

  # Opening spoken chapter title cue attached to the first chunk or standalone if needed.
  for s_pos, sec in enumerate(sections):
    sec_index = int(sec.get("section_index") or (s_pos + 1))
    sec_title = str(sec.get("title") or f"Section {sec_index}")
    spoken = str(sec.get("spoken_text") or "").strip()
    if not spoken:
      continue
    if s_pos == 0 and not spoken.lower().startswith(f"chapter {chapter_index}"):
      spoken = f"Chapter {chapter_index}: {chapter_title}. {spoken}"

    pieces = split_text_for_tts(spoken, max_chars=max_chunk_chars)
    for p_idx, piece in enumerate(pieces):
      is_last_of_section = (p_idx == len(pieces) - 1)
      chunk_entries.append({
          "chunk_index": chunk_idx,
          "section_index": sec_index,
          "section_title": sec_title,
          "text": piece,
          "char_count": len(piece),
          "pause_after_ms": 450 if is_last_of_section else 160,
          "status": "PENDING",
      })
      chunk_idx += 1

  return {
      "schema_version": "1.0",
      "book_id": book_id,
      "chapter_id": chapter_id,
      "chapter_index": chapter_index,
      "chapter_title": chapter_title,
      "voice_name": canonical_voice,
      "narration_style": narration_style,
      "style_prompt": style_prompt,
      "max_chunk_chars": max_chunk_chars,
      "total_chunks": len(chunk_entries),
      "total_chars": sum(c["char_count"] for c in chunk_entries),
      "chunks": chunk_entries,
  }
