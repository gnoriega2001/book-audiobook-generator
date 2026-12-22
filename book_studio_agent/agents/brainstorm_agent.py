"""Brainstorm Architect sub-agent built on Google ADK LlmAgent (Gemini Pro tier)."""

from __future__ import annotations

from typing import Any

from book_studio_agent.config import StudioConfig
from book_studio_agent.prompts import BRAINSTORM_ARCHITECT_CONSTITUTION
from book_studio_agent.tools.brainstorm_tools import BrainstormToolbox


def build_brainstorm_agent(
    config: StudioConfig, toolbox: BrainstormToolbox
) -> Any:
  """Constructs the ADK Brainstorm Architect LlmAgent routed to Gemini Pro."""
  from google.adk.agents import LlmAgent  # type: ignore[import-not-found]

  return LlmAgent(
      name="brainstorm_architect_agent",
      model=config.resolve_model("brainstorm_pro"),
      description=(
          "Helps users ideate books, white papers, and technical guides, recall "
          "prior projects, define thesis and audience, and refine chapter outlines."
      ),
      instruction=BRAINSTORM_ARCHITECT_CONSTITUTION,
      tools=[
          toolbox.recall_user_history_and_books,
          toolbox.list_user_generated_books,
          toolbox.create_book_concept_blueprint,
          toolbox.refine_chapter_outline,
      ],
  )
