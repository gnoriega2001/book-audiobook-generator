#!/usr/bin/env bash
# Starts Book & Audiobook ADK Studio locally on 127.0.0.1 (uses uvicorn + FastAPI
# if installed, otherwise falls back to the zero-dependency Python stdlib server).

set -euo pipefail

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8081}"
export LOCAL_DATA_DIR="${LOCAL_DATA_DIR:-/tmp/book_studio_adk_data}"
export PYTHONDONTWRITEBYTECODE=1

if python3 -c "import fastapi, uvicorn" 2>/dev/null; then
  echo "Starting FastAPI + ADK Studio via uvicorn on http://${HOST}:${PORT}"
  exec uvicorn backend.fastapi_app:app --host "${HOST}" --port "${PORT}"
else
  echo "Starting zero-dependency local Studio server on http://${HOST}:${PORT}"
  exec python3 -m backend.local_server --host "${HOST}" --port "${PORT}"
fi
