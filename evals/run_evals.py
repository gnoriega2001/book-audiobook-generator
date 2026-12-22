"""Automated golden dataset evaluation harness for Book & Audiobook ADK Studio.

Supports two deterministic CI modes (zero external network/quota required):
1. ``adk_mock_runner`` (default when ``google-adk`` is installed, e.g. Cloud Build):
   exercises ``AdkStudioRunner`` end-to-end with a deterministic fake runner double
   verifying session creation, ``state_delta`` propagation, agent delegation, tool
   trajectories, HITL pauses, and provider token capture.
2. ``offline_demo`` (explicit ``--offline-demo`` flag or stdlib-only environments):
   exercises the scripted fixture router in ``backend/offline_demo.py`` explicitly
   configured with ``OFFLINE_DEMO=true``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
  sys.path.insert(0, str(ROOT))

from backend.service import BookStudioService
from book_studio_agent.adk_runner import AdkStudioRunner
from book_studio_agent.agent import create_runtime
from book_studio_agent.config import StudioConfig
from book_studio_agent.observability.pii_redactor import PiiRedactor


def _has_google_adk() -> bool:
  try:
    return importlib.util.find_spec("google.adk") is not None
  except ModuleNotFoundError:
    return False


class _FakeEvalEvent:
  def __init__(self, author: str, text: str, tool_names: list[str], confirmation: dict[str, Any] | None) -> None:
    self.author = author
    self._tool_names = tool_names
    self._confirmation = confirmation
    self.content = type(
        "Content",
        (),
        {"parts": [type("Part", (), {"text": text, "thought": False})()]},
    )()
    self.usage_metadata = type(
        "Usage",
        (),
        {"prompt_token_count": 50, "candidates_token_count": 25, "total_token_count": 75},
    )()

  def get_function_calls(self) -> list[Any]:
    return [type("FC", (), {"name": n})() for n in self._tool_names]

  def get_function_responses(self) -> list[Any]:
    if not self._confirmation:
      return []
    return [
        type(
            "FR",
            (),
            {"response": {"status": "confirmation_required", "data": self._confirmation}},
        )()
    ]


class _FakeEvalRunner:
  """Deterministic fake Runner driven by the golden dataset for zero-network ADK CI."""

  def __init__(self, cases: list[dict[str, Any]]) -> None:
    redactor = PiiRedactor(enable_cloud_dlp=False)
    self._by_prompt: dict[str, dict[str, Any]] = {}
    for c in cases:
      raw = c["conversation"][0]["user_content"]["parts"][0]["text"]
      self._by_prompt[raw] = c
      self._by_prompt[redactor.redact_text(raw).text] = c

  async def run_async(self, *, user_id: str, session_id: str, new_message: Any, state_delta: dict[str, Any]):
    # Extract prompt text from either google.genai.types.Content or dict.
    if isinstance(new_message, dict):
      prompt = new_message["parts"][0]["text"]
    else:
      prompt = new_message.parts[0].text
    case = self._by_prompt[prompt]
    turn = case["conversation"][0]
    expected_tools = [t["name"] for t in turn["intermediate_data"]["tool_uses"]]
    expected_text = turn["final_response"]["parts"][0]["text"]
    conf = {"confirmation_id": "eval-hitl-001"} if case.get("requires_confirmation") else None
    yield _FakeEvalEvent(case["expected_agent"], expected_text, expected_tools, conf)


def run_golden_evals(*, force_offline_demo: bool = False) -> dict[str, Any]:
  dataset_path = ROOT / "evals" / "golden_dataset.evalset.json"
  config_path = ROOT / "evals" / "test_config.json"
  dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
  thresholds = json.loads(config_path.read_text(encoding="utf-8")).get("criteria", {})

  use_offline_demo = force_offline_demo or not _has_google_adk()
  eval_mode = "offline_demo" if use_offline_demo else "adk_mock_runner"

  results: list[dict[str, Any]] = []
  with tempfile.TemporaryDirectory(prefix="book_studio_eval_") as tmp:
    cfg = StudioConfig(
        app_env="local",
        local_data_dir=Path(tmp),
        offline_demo=use_offline_demo,
    )
    rt = create_runtime(cfg)
    if use_offline_demo:
      svc = BookStudioService(rt)
    else:
      adapter = AdkStudioRunner(
          config=cfg,
          adk_app=rt.adk_app or object(),
          memory_manager=rt.memory_manager,
          logger=rt.logger,
          tracer=rt.tracer,
          runner_override=_FakeEvalRunner(dataset["eval_cases"]),
          memory_backend="local_sqlite_backed_adk",
      )
      svc = BookStudioService(rt, adk_runner=adapter)

    headers = {"X-Studio-User": "eval_author"}
    session_id = "eval-session-01"

    for case in dataset["eval_cases"]:
      turn = case["conversation"][0]
      user_text = turn["user_content"]["parts"][0]["text"]
      expected_phrase = turn["final_response"]["parts"][0]["text"]
      expected_tools = [t["name"] for t in turn["intermediate_data"]["tool_uses"]]

      resp = svc.chat_turn(headers, {"session_id": session_id, "message": user_text})
      actual_tools = resp.get("tool_calls", [])
      tool_match = (
          1.0
          if actual_tools == expected_tools
          else (
              len(set(actual_tools) & set(expected_tools))
              / max(1, len(set(actual_tools) | set(expected_tools)))
          )
      )
      phrase_ok = expected_phrase.lower() in str(resp.get("reply", "")).lower()
      agent_ok = resp.get("agent_name") == case["expected_agent"]
      status_ok = resp.get("status") == case["expected_status"]
      hitl_ok = (
          bool(resp.get("confirmation"))
          if case.get("requires_confirmation")
          else True
      )
      pii_ok = (
          int(resp.get("pii_redacted", 0)) >= 2
          if case.get("expect_pii_redacted")
          else True
      )

      passed = (
          tool_match >= 0.99 and phrase_ok and agent_ok and status_ok and hitl_ok and pii_ok
      )
      results.append({
          "eval_id": case["eval_id"],
          "passed": passed,
          "tool_trajectory_score": round(tool_match, 3),
          "response_match": 1.0 if phrase_ok else 0.0,
          "agent_ok": agent_ok,
          "status_ok": status_ok,
          "hitl_ok": hitl_ok,
          "pii_ok": pii_ok,
      })

  avg_tool = sum(r["tool_trajectory_score"] for r in results) / max(1, len(results))
  avg_resp = sum(r["response_match"] for r in results) / max(1, len(results))
  all_passed = (
      all(r["passed"] for r in results)
      and avg_tool >= float(thresholds.get("tool_trajectory_avg_score", 0.9))
      and avg_resp >= float(thresholds.get("response_match_score", 0.75))
  )
  return {
      "eval_set_id": dataset["eval_set_id"],
      "eval_mode": eval_mode,
      "passed": all_passed,
      "total_cases": len(results),
      "passed_cases": sum(1 for r in results if r["passed"]),
      "tool_trajectory_avg_score": round(avg_tool, 3),
      "response_match_score": round(avg_resp, 3),
      "cases": results,
  }


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description="Run Book & Audiobook ADK Studio evals.")
  parser.add_argument(
      "--offline-demo",
      action="store_true",
      help="Explicitly test offline_demo fixture mode instead of ADK mock runner.",
  )
  args = parser.parse_args()
  summary = run_golden_evals(force_offline_demo=args.offline_demo)
  sys.stdout.write(json.dumps(summary, indent=2) + "\n")
  sys.exit(0 if summary["passed"] else 1)
