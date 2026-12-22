"""Explicitly labeled Offline Demo Fixture router for zero-install preview environments.

This module runs ONLY when ``OFFLINE_DEMO=true`` (or locally when ``google-adk``
is not installed). It is forbidden in ``APP_ENV=gcp`` and never represents live
Vertex AI or ADK multi-agent model execution.
"""

from __future__ import annotations

import re
from typing import Any

from backend.auth import AuthenticatedUser
from book_studio_agent.agent import StudioRuntime
from book_studio_agent.config import DEFAULT_VOICE_NAME


def _match_book_in_text(books: list[dict[str, Any]], low_text: str) -> dict[str, Any] | None:
  for b in books:
    if b["title"].lower() in low_text or b["book_id"].lower() in low_text:
      return b
  return None


def run_offline_demo_turn(
    *,
    rt: StudioRuntime,
    user: AuthenticatedUser,
    session_id: str,
    message: str,
    tool_context: Any,
) -> dict[str, Any]:
  """Executes one scripted offline demo turn (badged ``mode="offline_demo"``)."""
  low = message.lower()
  tool_calls: list[str] = []

  with rt.tracer.start_span(
      "agent.book_studio_coordinator",
      {"agent.model": rt.config.resolve_model("coordinator"), "user.id": user.user_id},
  ):
    # Route 0: Check production progress / job status -> return progress smart card
    if any(
        phrase in low
        for phrase in (
            "progress",
            "job status",
            "what is ready",
            "what's ready",
            "in progress",
            "how far along",
            "is my book done",
            "is it done",
            "status of my",
        )
    ):
      res = rt.production_tools.check_production_job_status(
          job_id="", tool_context=tool_context
      )
      tool_calls.append("check_production_job_status")
      card = (res.get("data") or {}).get("progress_card")
      return {
          "agent_name": "book_studio_coordinator",
          "model_name": rt.config.resolve_model("coordinator"),
          "mode": "offline_demo",
          "reply": res.get("message") or "No active production jobs found.",
          "tool_calls": tool_calls,
          "confirmation": None,
          "progress_card": card,
          "tokens": None,
      }

    # Route A: Recall / Where did we leave off / My books
    if any(
        phrase in low
        for phrase in (
            "where did we leave off",
            "left off",
            "what books",
            "my library",
            "my books",
            "remember",
            "history",
            "resume",
        )
    ):
      recalled = rt.brainstorm_tools.recall_user_history_and_books(
          topic_query=message, tool_context=tool_context
      )
      tool_calls.append("recall_user_history_and_books")
      snap = recalled["data"]
      books = snap.get("books", [])
      mems = snap.get("long_term_memories", [])
      lines = [f"Here is what I recalled for **{user.display_name}** (Offline Demo Mode):"]
      if books:
        lines.append("\n**Books in your library:**")
        for b in books[:6]:
          lines.append(
              f"- **{b['title']}** (`{b['doc_type']}`, status: {b['status']}, "
              f"{b['ready_chapters']}/{b['chapter_count']} chapters ready)"
          )
      else:
        lines.append("\nYou haven't created any books yet.")
      if mems:
        lines.append("\n**Long-term memory highlights:**")
        for m in mems[:5]:
          lines.append(f"- {m.get('fact', '')}")
      return {
          "agent_name": "book_studio_coordinator",
          "model_name": rt.config.resolve_model("coordinator"),
          "mode": "offline_demo",
          "reply": "\n".join(lines),
          "tool_calls": tool_calls,
          "confirmation": None,
          "active_book": books[0] if books else None,
          "tokens": None,
      }

    # Route B: Delete book (Production Agent + HITL confirmation gate)
    if any(w in low for w in ("delete book", "remove book", "delete my book", "delete the book")):
      with rt.tracer.start_span(
          "agent.production_pipeline_agent",
          {"agent.model": rt.config.resolve_model("production_pro"), "user.id": user.user_id},
      ):
        books = rt.book_store.list_books(user.user_id)
        if not books:
          return {
              "agent_name": "production_pipeline_agent",
              "model_name": rt.config.resolve_model("production_pro"),
              "mode": "offline_demo",
              "reply": "You don't have any books in your library to delete.",
              "tool_calls": ["list_user_generated_books"],
              "confirmation": None,
              "tokens": None,
          }
        target = _match_book_in_text(books, low) or books[0]
        res = rt.production_tools.delete_book_from_library(
            book_id=target["book_id"], human_confirmed=False, tool_context=tool_context
        )
        tool_calls.append("delete_book_from_library")
        return {
            "agent_name": "production_pipeline_agent",
            "model_name": rt.config.resolve_model("production_pro"),
            "mode": "offline_demo",
            "reply": (
                f"**Human-in-the-Loop Confirmation Required:** {res['message']} "
                "Click **Approve** below to confirm permanent deletion, or **Reject** to keep it."
            ),
            "tool_calls": tool_calls,
            "confirmation": res["data"],
            "tokens": None,
        }

    # Route C: Generate / Produce book & audiobook (Production Agent + Cost Estimate + HITL)
    if any(
        w in low
        for w in (
            "produce",
            "generate the book",
            "generate audiobook",
            "start production",
            "build the book",
            "synthesize",
            "record audio",
            "draft chapters",
        )
    ):
      with rt.tracer.start_span(
          "agent.production_pipeline_agent",
          {"agent.model": rt.config.resolve_model("production_pro"), "user.id": user.user_id},
      ):
        books = rt.book_store.list_books(user.user_id)
        if not books:
          return {
              "agent_name": "production_pipeline_agent",
              "model_name": rt.config.resolve_model("production_pro"),
              "mode": "offline_demo",
              "reply": (
                  "No outlined book exists yet. Tell me what you'd like to write about "
                  "and who your readers are so we can brainstorm the outline first."
              ),
              "tool_calls": ["list_user_generated_books"],
              "confirmation": None,
              "tokens": None,
          }
        target = _match_book_in_text(books, low) or books[0]
        est = rt.production_tools.estimate_book_production_cost(
            book_id=target["book_id"],
            generate_images=target.get("image_mode", "auto"),
            generate_audio=bool(target.get("generate_audio", True)),
            tool_context=tool_context,
        )
        tool_calls.append("estimate_book_production_cost")
        res = rt.production_tools.start_book_and_audiobook_production(
            book_id=target["book_id"],
            generate_text=bool(target.get("generate_text", True)),
            generate_images=target.get("image_mode", "auto"),
            generate_audio=bool(target.get("generate_audio", True)),
            voice_name=target.get("voice_name", DEFAULT_VOICE_NAME),
            narration_style=target.get("narration_style", "auto"),
            human_confirmed=False,
            tool_context=tool_context,
        )
        tool_calls.append("start_book_and_audiobook_production")
        est_data = est.get("data", {})
        return {
            "agent_name": "production_pipeline_agent",
            "model_name": rt.config.resolve_model("production_pro"),
            "mode": "offline_demo",
            "reply": (
                f"Handing off to the Production Pipeline Agent ({rt.config.resolve_model('production_pro')}).\n\n"
                f"**Estimated Scope for '{target['title']}':** "
                f"{est_data.get('chapters', 0)} chapters, ~{est_data.get('estimated_words', 0):,} words, "
                f"~{est_data.get('estimated_images', 0)} illustration(s), ~{est_data.get('estimated_audio_minutes', 0)} min audio.\n\n"
                "Offline Demo Mode: browser speech synthesis will read the generated chapter scripts aloud.\n\n"
                "**Human-in-the-Loop Confirmation Required:** Click **Approve & Run** below to proceed."
            ),
            "tool_calls": tool_calls,
            "confirmation": res["data"],
            "active_book": target,
            "tokens": None,
        }

    # Route D: Brainstorm / Create (multi-turn offline demo isolated per topic segment)
    prior_turns = rt.session_store.get_session_turns(user.user_id, session_id)
    active_segment: list[dict[str, Any]] = []
    for t in reversed(prior_turns):
      if t.get("role") == "assistant" and "Here is your tailored blueprint" in str(t.get("content", "")):
        break
      active_segment.append(t)
    active_segment.reverse()
    seg_user_msgs = [str(t.get("content", "")) for t in active_segment if t.get("role") == "user"]
    open_brainstorm = any(
        "Before I lock in the thesis" in str(t.get("content", ""))
        for t in active_segment
        if t.get("role") == "assistant"
    )

    is_explicit_full_brief = bool(
        re.search(r"\bfor\s+[a-zA-Z]", low)
        and (
            re.search(r"\d+[-\s]+chapters?", low)
            or "brainstorm a" in low
            or "create a blueprint" in low
            or "lock" in low
        )
    )
    starts_new_book = bool(
        re.search(
            r"(?i)\b(write|create|build|brainstorm|new)\b.*\b(book|notebook|white\s*paper|guide|story)\b",
            low,
        )
    ) or any(
        phrase in low
        for phrase in ("brainstorm", "book about", "book on", "white paper", "whitepaper")
    )
    user_says_go = any(
        w in low
        for w in ("create blueprint", "looks good", "go ahead", "make the outline", "generate outline", "build it")
    )

    if open_brainstorm or starts_new_book or user_says_go:
      with rt.tracer.start_span(
          "agent.brainstorm_architect_agent",
          {"agent.model": rt.config.resolve_model("brainstorm_pro"), "user.id": user.user_id},
      ):
        first_topic_msg = seg_user_msgs[0] if seg_user_msgs else message
        m_topic = re.search(
            r"(?i)(?:about|on|titled)\s+[\"']?([^\"'\n.,]+)", first_topic_msg
        )
        raw_topic = m_topic.group(1).strip(" .") if m_topic else first_topic_msg[:72]
        raw_topic = re.sub(r"(?i)\s+for\s+.*$", "", raw_topic).strip()
        clean_title = raw_topic.title() if len(raw_topic) <= 64 else f"{raw_topic[:60].title()}..."

        seg_combined = " ".join(seg_user_msgs) if seg_user_msgs else message
        seg_low = seg_combined.lower()
        followup_low = " ".join(seg_user_msgs[1:]).lower()
        has_audience = bool(
            re.search(
                r"(?i)\b(for\s+[a-z]|people who|beginners?|intermediate|advanced|developers?|engineers?|architects?|executives?|consultants?|folks|leaders?|students?|teams?)\b",
                seg_low,
            )
        )
        has_scope = bool(
            re.search(
                r"(\d+[-\s]+(chapters?|pages?)|white\s*paper|technical guide|brief|short|deep dive)",
                followup_low if len(seg_user_msgs) > 1 else seg_low,
            )
        )
        ready_to_create = is_explicit_full_brief or user_says_go or (
            open_brainstorm and has_audience and has_scope and len(seg_user_msgs) >= 2
        )

        if not ready_to_create:
          missing_qs = []
          if not has_audience:
            missing_qs.append("**Intended Audience:** Who is this for and how familiar are they with the topic?")
          if not has_scope or len(seg_user_msgs) == 1:
            missing_qs.append("**Scope & Length:** Roughly how many chapters (or pages), and should it be a book, white paper, or technical guide?")
          if not any(s in seg_low for s in ("tone", "style", "conversational", "documentary", "storyteller", "academic", "easy to understand", "audiobook", "audio")):
            missing_qs.append("**Tone & Outputs:** Do you want manuscript text, an audiobook, or both — and what tone/reading style fits best?")
          q_list = "\n".join(f"{i+1}. {q}" for i, q in enumerate(missing_qs))
          return {
              "agent_name": "brainstorm_architect_agent",
              "model_name": rt.config.resolve_model("brainstorm_pro"),
              "mode": "offline_demo",
              "reply": (
                  f"Got it — we're shaping **{clean_title}** together (Offline Demo Mode).\n\n"
                  f"Before I lock in the thesis and chapter outline, could you clarify:\n\n{q_list}\n\n"
                  "Deploy with `google-adk` on Cloud Run for full ADK multi-agent orchestration."
              ),
              "tool_calls": tool_calls,
              "confirmation": None,
              "tokens": None,
          }

        doc_type = (
            "white_paper"
            if "white paper" in seg_low or "whitepaper" in seg_low
            else "technical_guide"
            if "guide" in seg_low
            else "story"
            if "story" in seg_low
            else "book"
        )
        m_ch = re.search(r"(\d+)[-\s]+chapters?", seg_low)
        m_pg = re.search(r"(\d+)[-\s]+pages?", seg_low)
        if m_ch:
          ch_count = max(1, min(12, int(m_ch.group(1))))
        elif m_pg:
          ch_count = max(3, min(10, round(int(m_pg.group(1)) / 6)))
        else:
          ch_count = 4
        m_aud = re.search(r"(?i)\bfor\s+([a-zA-Z0-9 ,\-]{3,90})", message)
        audience = (
            m_aud.group(1).strip(" .,")
            if m_aud
            else next(
                (m.strip() for m in seg_user_msgs[1:] if len(m.strip()) >= 5),
                "Curious practitioners and engineering leaders",
            )[:120]
        )
        style_preset = next(
            (s for s in ("documentary", "conversational", "executive_brief", "storyteller", "academic") if s in seg_low),
            "auto",
        )
        created = rt.brainstorm_tools.create_book_concept_blueprint(
            title=clean_title,
            topic_description=seg_combined[:1200],
            target_audience=audience,
            doc_type=doc_type,
            chapter_count=ch_count,
            narration_style=style_preset,
            tool_context=tool_context,
        )
        tool_calls.append("create_book_concept_blueprint")
        if created["status"] != "success":
          return {
              "agent_name": "brainstorm_architect_agent",
              "model_name": rt.config.resolve_model("brainstorm_pro"),
              "mode": "offline_demo",
              "reply": f"{created['message']} {created.get('recovery_guidance', '')}",
              "tool_calls": tool_calls,
              "confirmation": None,
              "tokens": None,
          }
        book = created["data"]["book"]
        ch_lines = "\n".join(
            f"{c['order']}. **{c['title']}** — {c['summary']}"
            for c in book["chapters"]
        )
        return {
            "agent_name": "brainstorm_architect_agent",
            "model_name": rt.config.resolve_model("brainstorm_pro"),
            "mode": "offline_demo",
            "reply": (
                f"Here is your tailored blueprint from the Brainstorm Architect Agent ({rt.config.resolve_model('brainstorm_pro')}):\n\n"
                f"### {book['title']}\n"
                f"- **Format:** {book['doc_type']} ({len(book['chapters'])} chapters)\n"
                f"- **Audience:** {book['target_audience']}\n"
                f"- **Narration Style:** {book['narration_style']}\n"
                f"- **Thesis:** {book['thesis']}\n\n"
                f"### Proposed Chapter Outline\n{ch_lines}\n\n"
                "Say **\"start production\"** when you're ready to review the cost estimate and trigger HITL confirmation."
            ),
            "tool_calls": tool_calls,
            "confirmation": None,
            "active_book": book,
            "tokens": None,
        }

    return {
        "agent_name": "book_studio_coordinator",
        "model_name": rt.config.resolve_model("coordinator"),
        "mode": "offline_demo",
        "reply": (
            "I'm running in **Offline Demo Mode** (no live ADK/Vertex AI connection). Try saying:\n"
            "- \"I want to write a book about distributed tracing\"\n"
            "- \"Where did we leave off and what books have I generated?\"\n"
            "- \"Start production for my latest book\" (triggers Human-in-the-Loop approval)"
        ),
        "tool_calls": tool_calls,
        "confirmation": None,
        "tokens": None,
    }
