"""Root ADK Coordinator Agent delegating to Brainstormer and Production sub-agents."""

from __future__ import annotations

from typing import Any

from book_studio_agent.config import StudioConfig
from book_studio_agent.prompts import COORDINATOR_CONSTITUTION
from book_studio_agent.tools.brainstorm_tools import BrainstormToolbox


def build_coordinator_agent(
    *,
    config: StudioConfig,
    brainstorm_toolbox: BrainstormToolbox,
    brainstorm_agent: Any,
    production_agent: Any,
    production_toolbox: Any = None,
) -> Any:
  """Constructs the root Coordinator LlmAgent routed to Gemini Flash for fast delegation."""
  from google.adk.agents import LlmAgent  # type: ignore[import-not-found]

  tools = [
      brainstorm_toolbox.recall_user_history_and_books,
      brainstorm_toolbox.list_user_generated_books,
  ]
  if production_toolbox is not None:
    tools.append(production_toolbox.check_production_job_status)

  return LlmAgent(
      name="book_studio_coordinator",
      model=config.resolve_model("coordinator"),
      description=(
          "Root conversational orchestrator that recalls the logged-in user's "
          "history and generated books, reports live production progress, and "
          "routes tasks between the Brainstorm Architect and Production Pipeline sub-agents."
      ),
      instruction=COORDINATOR_CONSTITUTION,
      tools=tools,
      sub_agents=[brainstorm_agent, production_agent],
  )
