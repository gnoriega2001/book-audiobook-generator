"""Production Pipeline & Quality Critic sub-agents built on Google ADK."""

from __future__ import annotations

from typing import Any

from book_studio_agent.config import StudioConfig
from book_studio_agent.prompts import (
    PRODUCTION_PIPELINE_CONSTITUTION,
    SELF_EVAL_CRITIC_CONSTITUTION,
)
from book_studio_agent.tools.production_tools import ProductionToolbox


def build_quality_critic_agent(config: StudioConfig) -> Any:
  """Constructs the lightweight self-evaluation critic agent routed to Gemini Flash."""
  from google.adk.agents import LlmAgent  # type: ignore[import-not-found]

  return LlmAgent(
      name="quality_critic_agent",
      model=config.resolve_model("fast_utility"),
      description=(
          "Performs fast self-evaluation checks on chapter drafts and spoken "
          "narration scripts for policy safety, PII hygiene, and audio readiness."
      ),
      instruction=SELF_EVAL_CRITIC_CONSTITUTION,
  )


def build_production_agent(
    config: StudioConfig, toolbox: ProductionToolbox
) -> Any:
  """Constructs the ADK Production Pipeline LlmAgent with HITL-gated tools."""
  from google.adk.agents import LlmAgent  # type: ignore[import-not-found]

  critic_agent = build_quality_critic_agent(config)
  return LlmAgent(
      name="production_pipeline_agent",
      model=config.resolve_model("production_pro"),
      description=(
          "Estimates cost, requests explicit Human-in-the-Loop approval, runs "
          "chapter drafting, illustration generation, and audiobook synthesis "
          "stored in GCS, checks job status, and manages confirmed book deletion."
      ),
      instruction=PRODUCTION_PIPELINE_CONSTITUTION,
      tools=[
          toolbox.estimate_book_production_cost,
          toolbox.start_book_and_audiobook_production,
          toolbox.check_production_job_status,
          toolbox.delete_book_from_library,
      ],
      sub_agents=[critic_agent],
  )


def build_sequential_workflow_pipeline(
    brainstorm_agent: Any, production_agent: Any
) -> Any:
  """Optional ADK SequentialAgent composing Ideation -> Production in one pipeline."""
  from google.adk.agents import SequentialAgent  # type: ignore[import-not-found]

  return SequentialAgent(
      name="end_to_end_book_workflow",
      description="Sequential ADK pipeline executing Brainstorm Architect followed by Production Pipeline.",
      sub_agents=[brainstorm_agent, production_agent],
  )
