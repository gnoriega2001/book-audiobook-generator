"""Long-running Cloud Run v2 Job entrypoint for full-book & audiobook production.

Invoked by Cloud Run Jobs with zero HTTP timeout limits (up to 60+ minutes):
  python -m book_studio_agent.media.job_entrypoint

Reads ``JOB_USER_ID``, ``JOB_BOOK_ID``, ``JOB_ID``, and ``JOB_OPTIONS_JSON``
from environment variables (or CLI flags) and executes the deterministic
section-by-section drafting, TTS JSON chunking, batched audio synthesis, and
stitching pipeline end-to-end.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from book_studio_agent.agent import create_runtime
from book_studio_agent.config import DEFAULT_VOICE_NAME, StudioConfig


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(
      description="Run a long-running Book & Audiobook ADK Studio production job."
  )
  parser.add_argument("--user-id", default=os.getenv("JOB_USER_ID", ""))
  parser.add_argument("--book-id", default=os.getenv("JOB_BOOK_ID", ""))
  parser.add_argument("--job-id", default=os.getenv("JOB_ID", ""))
  parser.add_argument("--options-json", default=os.getenv("JOB_OPTIONS_JSON", "{}"))
  args = parser.parse_args(argv)

  user_id = str(args.user_id or "").strip()
  book_id = str(args.book_id or "").strip()
  job_id = str(args.job_id or "").strip()
  if not (user_id and book_id and job_id):
    sys.stderr.write(
        "Missing required JOB_USER_ID, JOB_BOOK_ID, and JOB_ID parameters.\n"
    )
    return 2

  try:
    opts = json.loads(args.options_json or "{}")
  except json.JSONDecodeError:
    opts = {}

  cfg = StudioConfig.from_env()
  rt = create_runtime(cfg)
  try:
    rt.production_runner.execute_job_end_to_end(
        user_id=user_id,
        job_id=job_id,
        book_id=book_id,
        generate_text=bool(opts.get("generate_text", True)),
        generate_images=str(opts.get("generate_images", "auto")),
        generate_audio=bool(opts.get("generate_audio", True)),
        voice_name=str(opts.get("voice_name", DEFAULT_VOICE_NAME)),
        narration_style=str(opts.get("narration_style", "auto")),
        detail_level=str(opts.get("detail_level", "standard")),
    )
    final_job = rt.book_store.get_job(user_id, job_id) or {}
    return 0 if final_job.get("status") == "COMPLETED" else 1
  finally:
    rt.tracer.shutdown()


if __name__ == "__main__":
  raise SystemExit(main())
