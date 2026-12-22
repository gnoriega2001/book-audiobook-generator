"""Zero-dependency local HTTP preview server (binds to 127.0.0.1 by default)."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import urllib.parse

from backend.service import BookStudioService, ForbiddenError


FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


def make_handler(svc: BookStudioService):
  class StudioHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
      return None

    def _send_json(self, status: int, data: object) -> None:
      body = json.dumps(data, default=str).encode("utf-8")
      self.send_response(status)
      self.send_header("Content-Type", "application/json; charset=utf-8")
      self.send_header("Content-Length", str(len(body)))
      self.end_headers()
      self.wfile.write(body)

    def _read_json(self) -> dict:
      length = int(self.headers.get("Content-Length", "0") or "0")
      if length <= 0:
        return {}
      if length > 2 * 1024 * 1024:
        raise ValueError("Request body exceeds maximum size.")
      raw = self.rfile.read(length).decode("utf-8")
      return json.loads(raw) if raw.strip() else {}

    def _dispatch(self, method: str) -> None:
      parsed = urllib.parse.urlparse(self.path)
      path = parsed.path
      qs = urllib.parse.parse_qs(parsed.query)
      try:
        if path == "/healthz" and method == "GET":
          self._send_json(200, {"status": "ok", "env": svc.rt.config.app_env})
          return
        if path == "/api/bootstrap" and method == "GET":
          self._send_json(200, svc.get_bootstrap_info(self.headers))
          return
        if path == "/api/chat" and method == "POST":
          self._send_json(200, svc.chat_turn(self.headers, self._read_json()))
          return
        if path == "/api/books" and method == "GET":
          self._send_json(200, svc.list_books(self.headers))
          return
        if path == "/api/jobs" and method == "GET":
          self._send_json(200, svc.list_jobs(self.headers))
          return
        if path == "/api/books" and method == "POST":
          self._send_json(200, svc.create_book_direct(self.headers, self._read_json()))
          return
        if path == "/api/observability" and method == "GET":
          self._send_json(
              200,
              svc.get_observability_dashboard(
                  self.headers,
                  severity=qs.get("severity", [""])[0],
                  event_type=qs.get("event_type", [""])[0],
                  trace_id=qs.get("trace_id", [""])[0],
              ),
          )
          return
        if path == "/api/observability/drill" and method == "POST":
          self._send_json(
              200, svc.trigger_observability_test(self.headers, self._read_json())
          )
          return

        m = re.fullmatch(r"/api/sessions/([^/]+)", path)
        if m and method == "GET":
          self._send_json(200, svc.get_session_history(self.headers, m.group(1)))
          return

        m = re.fullmatch(r"/api/confirmations/([^/]+)", path)
        if m and method == "POST":
          self._send_json(
              200, svc.resolve_confirmation(self.headers, m.group(1), self._read_json())
          )
          return

        m = re.fullmatch(r"/api/books/([^/]+)", path)
        if m and method == "GET":
          self._send_json(200, svc.get_book(self.headers, m.group(1)))
          return

        m = re.fullmatch(r"/api/books/([^/]+)/produce", path)
        if m and method == "POST":
          self._send_json(
              200,
              svc.request_production_direct(self.headers, m.group(1), self._read_json()),
          )
          return

        m = re.fullmatch(r"/api/books/([^/]+)/playback", path)
        if m and method == "PUT":
          self._send_json(
              200, svc.save_playback(self.headers, m.group(1), self._read_json())
          )
          return

        m = re.fullmatch(r"/api/books/([^/]+)/export/([^/]+)", path)
        if m and method == "GET":
          hdrs = dict(self.headers)
          if svc.rt.config.app_env != "gcp":
            if "user" in qs and qs["user"][0] and "X-Studio-User" not in hdrs:
              hdrs["X-Studio-User"] = qs["user"][0]
          data, mime, filename = svc.export_book(hdrs, m.group(1), m.group(2))
          self.send_response(200)
          self.send_header("Content-Type", mime)
          self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
          self.send_header("Content-Length", str(len(data)))
          self.end_headers()
          self.wfile.write(data)
          return

        m = re.fullmatch(r"/api/books/([^/]+)/chapters/([^/]+)/(audio|image)", path)
        if m and method == "GET":
          hdrs = dict(self.headers)
          if svc.rt.config.app_env != "gcp":
            if "user" in qs and qs["user"][0] and "X-Studio-User" not in hdrs:
              hdrs["X-Studio-User"] = qs["user"][0]
          try:
            chunk, mime, start, end, total, is_partial = svc.get_chapter_artifact(
                hdrs,
                m.group(1),
                m.group(2),
                m.group(3),
                self.headers.get("Range", ""),
            )
          except ValueError:
            self._send_json(416, {"error": "Requested range not satisfiable."})
            return
          send_partial = is_partial or (total > 0 and len(chunk) < total)
          self.send_response(206 if send_partial else 200)
          self.send_header("Content-Type", mime)
          self.send_header("Accept-Ranges", "bytes")
          self.send_header("Content-Length", str(len(chunk)))
          if send_partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
          self.end_headers()
          self.wfile.write(chunk)
          return

        m = re.fullmatch(r"/api/jobs/([^/]+)", path)
        if m and method == "GET":
          self._send_json(200, svc.get_job(self.headers, m.group(1)))
          return

        m = re.fullmatch(r"/api/observability/alerts/([^/]+)/ack", path)
        if m and method == "POST":
          self._send_json(200, svc.acknowledge_alert(self.headers, m.group(1)))
          return

        if method == "GET" and not path.startswith("/api/"):
          rel = "index.html" if path in ("/", "") else path.lstrip("/")
          target = (FRONTEND_DIR / rel).resolve()
          if FRONTEND_DIR.resolve() in target.parents and target.is_file():
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self._send_json(404, {"error": "Not found."})
      except ForbiddenError:
        self._send_json(403, {"error": "Operator permission required."})
      except PermissionError:
        self._send_json(401, {"error": "Authentication required."})
      except (KeyError, FileNotFoundError):
        self._send_json(404, {"error": "Requested resource not found."})
      except ValueError:
        self._send_json(400, {"error": "Invalid request parameters."})
      except Exception as exc:
        svc.rt.logger.log("ERROR", "http_unhandled_error", f"Unhandled error ({type(exc).__name__}).")
        self._send_json(500, {"error": "Internal server error."})

    def do_GET(self) -> None:
      self._dispatch("GET")

    def do_POST(self) -> None:
      self._dispatch("POST")

    def do_PUT(self) -> None:
      self._dispatch("PUT")

    def do_DELETE(self) -> None:
      self._dispatch("DELETE")

  return StudioHandler


def main() -> None:
  parser = argparse.ArgumentParser(description="Book & Audiobook ADK Studio Local Server")
  parser.add_argument("--host", default="127.0.0.1")
  parser.add_argument("--port", type=int, default=8081)
  args = parser.parse_args()

  svc = BookStudioService()
  server = ThreadingHTTPServer((args.host, args.port), make_handler(svc))
  svc.rt.logger.log(
      "INFO",
      "server_started",
      f"Book & Audiobook ADK Studio listening on http://{args.host}:{args.port}",
  )
  server.serve_forever()


if __name__ == "__main__":
  main()
