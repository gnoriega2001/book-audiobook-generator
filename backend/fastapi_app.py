"""Production FastAPI application deployed on Google Cloud Run."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from backend.service import BookStudioService, ForbiddenError


FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


def create_fastapi_app(service: BookStudioService | None = None) -> FastAPI:
  svc = service or BookStudioService()

  @asynccontextmanager
  async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    yield
    svc.rt.tracer.shutdown()

  api = FastAPI(title="Book & Audiobook ADK Studio", version="1.1.0", lifespan=lifespan)

  def _handle_err(exc: Exception) -> HTTPException:
    if isinstance(exc, ForbiddenError):
      return HTTPException(status_code=403, detail="Operator permission required.")
    if isinstance(exc, PermissionError):
      return HTTPException(status_code=401, detail="Authentication required.")
    if isinstance(exc, (KeyError, FileNotFoundError)):
      return HTTPException(status_code=404, detail="Requested resource not found.")
    if isinstance(exc, ValueError):
      return HTTPException(status_code=400, detail="Invalid request parameters.")
    svc.rt.logger.log("ERROR", "http_unhandled_error", f"Unhandled error ({type(exc).__name__}).")
    return HTTPException(status_code=500, detail="Internal server error.")

  @api.get("/healthz")
  async def healthz() -> dict[str, str]:
    return {"status": "ok", "env": svc.rt.config.app_env}

  @api.get("/api/bootstrap")
  async def bootstrap(request: Request) -> dict[str, Any]:
    try:
      return svc.get_bootstrap_info(request.headers)
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.post("/api/chat")
  async def chat(request: Request) -> dict[str, Any]:
    try:
      return await svc.chat_turn_async(request.headers, await request.json())
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.get("/api/sessions/{session_id}")
  async def session_history(session_id: str, request: Request) -> dict[str, Any]:
    try:
      return svc.get_session_history(request.headers, session_id)
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.post("/api/confirmations/{confirmation_id}")
  async def resolve_confirmation(confirmation_id: str, request: Request) -> dict[str, Any]:
    try:
      return svc.resolve_confirmation(request.headers, confirmation_id, await request.json())
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.get("/api/books")
  async def list_books(request: Request) -> dict[str, Any]:
    try:
      return svc.list_books(request.headers)
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.post("/api/books")
  async def create_book(request: Request) -> dict[str, Any]:
    try:
      return svc.create_book_direct(request.headers, await request.json())
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.get("/api/books/{book_id}")
  async def get_book(book_id: str, request: Request) -> dict[str, Any]:
    try:
      return svc.get_book(request.headers, book_id)
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.post("/api/books/{book_id}/produce")
  async def produce_book(book_id: str, request: Request) -> dict[str, Any]:
    try:
      body = await request.json() if await request.body() else {}
      return svc.request_production_direct(request.headers, book_id, body)
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.put("/api/books/{book_id}/playback")
  async def save_playback(book_id: str, request: Request) -> dict[str, Any]:
    try:
      return svc.save_playback(request.headers, book_id, await request.json())
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.get("/api/books/{book_id}/export/{fmt}")
  async def export_book(book_id: str, fmt: str, request: Request) -> Response:
    hdrs = dict(request.headers)
    if svc.rt.config.app_env != "gcp":
      q_user = request.query_params.get("user", "").strip()
      if q_user and "x-studio-user" not in {k.lower() for k in hdrs}:
        hdrs["x-studio-user"] = q_user
    try:
      data, mime, filename = svc.export_book(hdrs, book_id, fmt)
    except Exception as exc:
      raise _handle_err(exc) from exc
    return Response(
        content=data,
        status_code=200,
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(len(data)),
        },
    )

  @api.get("/api/books/{book_id}/chapters/{chapter_id}/{kind}")
  async def stream_artifact(
      book_id: str, chapter_id: str, kind: str, request: Request
  ) -> Response:
    if kind not in ("audio", "image"):
      raise HTTPException(status_code=400, detail="Unsupported artifact kind.")
    hdrs = dict(request.headers)
    # Query ?user= fallback is strictly disabled in APP_ENV=gcp.
    if svc.rt.config.app_env != "gcp":
      q_user = request.query_params.get("user", "").strip()
      if q_user and "x-studio-user" not in {k.lower() for k in hdrs}:
        hdrs["x-studio-user"] = q_user
    try:
      signed_url = svc.get_chapter_signed_url(hdrs, book_id, chapter_id, kind)
      if signed_url:
        return RedirectResponse(url=signed_url, status_code=307)
      chunk, mime, start, end, total, is_partial = svc.get_chapter_artifact(
          hdrs, book_id, chapter_id, kind, request.headers.get("range", "")
      )
    except ValueError as exc:
      raise HTTPException(status_code=416, detail="Requested range not satisfiable.") from exc
    except Exception as exc:
      raise _handle_err(exc) from exc
    if is_partial and total == 0:
      raise HTTPException(status_code=416, detail="Requested range not satisfiable.")
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(len(chunk))}
    # Never return a truncated 200 OK when the proxy caps an open-ended artifact response.
    if is_partial or (total > 0 and len(chunk) < total):
      headers["Content-Range"] = f"bytes {start}-{end}/{total}"
      return Response(content=chunk, status_code=206, media_type=mime, headers=headers)
    return Response(content=chunk, status_code=200, media_type=mime, headers=headers)

  if svc.rt.config.app_env != "gcp" or svc.rt.config.service_role == "worker":
    @api.post("/internal/tasks/chapter")
    async def worker_chapter_task(request: Request) -> dict[str, Any]:
      try:
        return svc.execute_task_chapter(request.headers, await request.json())
      except Exception as exc:
        raise _handle_err(exc) from exc

  @api.get("/api/jobs")
  async def list_jobs(request: Request) -> dict[str, Any]:
    try:
      return svc.list_jobs(request.headers)
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.get("/api/jobs/{job_id}")
  async def get_job(job_id: str, request: Request) -> dict[str, Any]:
    try:
      return svc.get_job(request.headers, job_id)
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.get("/api/observability")
  async def observability(
      request: Request,
      severity: str = "",
      event_type: str = "",
      trace_id: str = "",
  ) -> dict[str, Any]:
    try:
      return svc.get_observability_dashboard(
          request.headers, severity=severity, event_type=event_type, trace_id=trace_id
      )
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.post("/api/observability/alerts/{alert_id}/ack")
  async def ack_alert(alert_id: str, request: Request) -> dict[str, Any]:
    try:
      return svc.acknowledge_alert(request.headers, alert_id)
    except Exception as exc:
      raise _handle_err(exc) from exc

  @api.post("/api/observability/drill")
  async def drill(request: Request) -> dict[str, Any]:
    try:
      body = await request.json() if await request.body() else {}
      return svc.trigger_observability_test(request.headers, body)
    except Exception as exc:
      raise _handle_err(exc) from exc

  if FRONTEND_DIR.is_dir():
    api.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")

  return api


app = create_fastapi_app()
