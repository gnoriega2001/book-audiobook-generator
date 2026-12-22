"""Strategic Model Routing clients for Vertex AI Gemini, Nano Banana 3, and TTS.

Routes each workload to the appropriate model tier:
- Planning / Blueprints / Chapter Drafting -> ``gemini-4-neon``
- Fast Routing / Compaction / Narration Adaptation / Critic -> ``gemini-helium``
- Illustrations -> ``gemini-nano-banana-3``
- Audiobook Narration -> ``gemini-3.8-flash-tts`` (with Cloud TTS fallback mapping)

Model-contract guarantees:
- For ``gemini-4-neon`` (and ``3.5-flash-lite``), omits unsupported ``temperature``,
  ``top_p``, and ``top_k`` fields, sets explicit ``thinkingConfig.thinkingLevel``
  (``LOW`` for routing/utility, ``MEDIUM`` for drafting), and uses configurable
  ``maxOutputTokens``, ``location``, and ``api_version``.
- In ``APP_ENV=gcp`` (or when live credentials are supplied), image/TTS failures
  raise explicit errors instead of returning silent placeholder media.
- Streams TTS PCM chunks to temporary files and transcodes WAV to CBR MP3
  (128 kbps, 24 kHz, mono) via ``ffmpeg`` when available.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request
import wave

from book_studio_agent.config import DEFAULT_VOICE_NAME, StudioConfig
from book_studio_agent.observability.logging_setup import StructuredTelemetryLogger
from book_studio_agent.observability.tracing import DistributedTracer
from book_studio_agent.schemas import (
    CLOUD_TTS_TO_GEMINI_VOICE,
    GEMINI_TO_CLOUD_TTS_VOICE,
    normalize_voice_name,
)


def _vertex_url(
    project_id: str,
    model_id: str,
    *,
    location: str,
    api_version: str = "v1",
) -> str:
  host = (
      "aiplatform.googleapis.com"
      if location == "global"
      else f"{location}-aiplatform.googleapis.com"
  )
  return (
      f"https://{host}/{api_version}/projects/{project_id}/locations/{location}"
      f"/publishers/google/models/{model_id}:generateContent"
  )


def _supports_sampling_params(model_name: str) -> bool:
  low = model_name.lower()
  return "neon" not in low and "3.5-flash-lite" not in low


def build_text_generation_config(
    config: StudioConfig,
    *,
    model_name: str,
    role: str,
    thinking_level_override: str = "",
) -> dict[str, Any]:
  """Builds model-aware generationConfig without dead params or thinking starvation."""
  gen_cfg: dict[str, Any] = {
      "maxOutputTokens": config.gemini_max_output_tokens,
  }
  if "neon" in model_name.lower():
    level = thinking_level_override.strip().upper() or (
        config.gemini_thinking_level_drafting
        if role in ("brainstorm_pro", "production_pro")
        else config.gemini_thinking_level_routing
    )
    gen_cfg["thinkingConfig"] = {"thinkingLevel": level}
  elif _supports_sampling_params(model_name):
    gen_cfg["temperature"] = 0.3
  return gen_cfg


def _post_vertex_json(
    url: str,
    token: str,
    project_id: str,
    body: dict[str, Any],
    timeout: int = 120,
) -> dict[str, Any]:
  payload = json.dumps(body).encode("utf-8")
  headers = {
      "Content-Type": "application/json",
      "Authorization": f"Bearer {token}",
      "X-Goog-User-Project": project_id,
  }
  req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
  try:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
      raw = resp.read().decode("utf-8")
      return json.loads(raw) if raw else {}
  except urllib.error.HTTPError as exc:
    detail = ""
    try:
      detail = exc.read().decode("utf-8")[:300]
    except Exception:
      pass
    raise RuntimeError(f"Vertex AI HTTP {exc.code}: {detail}") from exc


def _extract_wav_pcm(raw_audio: bytes) -> tuple[bytes, int, int, int]:
  """Strips a WAV RIFF header to return raw PCM plus (sample_rate, channels, sampwidth)."""
  if len(raw_audio) >= 44 and raw_audio[:4] == b"RIFF" and raw_audio[8:12] == b"WAVE":
    try:
      with wave.open(io.BytesIO(raw_audio), "rb") as wf:
        return (
            wf.readframes(wf.getnframes()),
            wf.getframerate(),
            wf.getnchannels(),
            wf.getsampwidth(),
        )
    except Exception:
      return raw_audio[44:], 24000, 1, 2
  return raw_audio, 24000, 1, 2


def _wrap_pcm_as_wav(
    pcm: bytes, sample_rate: int = 24000, channels: int = 1, sampwidth: int = 2
) -> bytes:
  buf = io.BytesIO()
  with wave.open(buf, "wb") as wf:
    wf.setnchannels(channels)
    wf.setsampwidth(sampwidth)
    wf.setframerate(sample_rate)
    wf.writeframes(pcm)
  return buf.getvalue()


def transcode_wav_file_to_mp3(wav_path: Path, mp3_path: Path, bitrate: str = "128k") -> bool:
  """Transcodes a WAV file to CBR MP3 (24 kHz, mono) via ffmpeg if installed."""
  ffmpeg = shutil.which("ffmpeg")
  if not ffmpeg:
    return False
  proc = subprocess.run(
      [
          ffmpeg,
          "-y",
          "-i",
          str(wav_path),
          "-ar",
          "24000",
          "-ac",
          "1",
          "-b:a",
          bitrate,
          str(mp3_path),
      ],
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      timeout=180,
      check=False,
  )
  return proc.returncode == 0 and mp3_path.is_file() and mp3_path.stat().st_size > 0


def _chunk_text_for_tts(text: str, max_chars: int = 1800) -> list[str]:
  cleaned = re.sub(r"\s+", " ", (text or "").strip())
  if not cleaned:
    return []
  if len(cleaned) <= max_chars:
    return [cleaned]
  sentences = re.split(r"(?<=[.!?])\s+", cleaned)
  chunks: list[str] = []
  cur = ""
  for sent in sentences:
    if len(sent) > max_chars:
      if cur:
        chunks.append(cur)
        cur = ""
      for i in range(0, len(sent), max_chars):
        chunks.append(sent[i : i + max_chars])
    elif len(cur) + len(sent) + 1 <= max_chars:
      cur = f"{cur} {sent}".strip()
    else:
      chunks.append(cur)
      cur = sent
  if cur:
    chunks.append(cur)
  return chunks


def _generate_placeholder_wav(duration_sec: float = 0.6) -> bytes:
  """Minimal valid silent WAV placeholder strictly for offline demo preview."""
  sample_rate = 16000
  n_frames = int(sample_rate * max(0.2, duration_sec))
  pcm = bytes(n_frames * 2)
  return _wrap_pcm_as_wav(pcm, sample_rate=sample_rate, channels=1, sampwidth=2)


def _generate_placeholder_svg(title: str, caption: str, style_guide: str) -> bytes:
  safe_title = re.sub(r"[<>&\"']", "", title)[:64]
  safe_cap = re.sub(r"[<>&\"']", "", caption)[:90]
  safe_style = re.sub(r"[<>&\"']", "", style_guide)[:80]
  svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="960" height="540" viewBox="0 0 960 540">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#e8f0fe"/>
      <stop offset="100%" stop-color="#f8f9fa"/>
    </linearGradient>
  </defs>
  <rect width="960" height="540" rx="18" fill="url(#bg)" stroke="#dadce0" stroke-width="2"/>
  <rect x="64" y="80" width="832" height="320" rx="14" fill="#ffffff" stroke="#d2e3fc" stroke-width="2"/>
  <circle cx="220" cy="240" r="68" fill="#1a73e8" opacity="0.15"/>
  <circle cx="480" cy="240" r="68" fill="#137333" opacity="0.15"/>
  <circle cx="740" cy="240" r="68" fill="#e37400" opacity="0.15"/>
  <line x1="288" y1="240" x2="412" y2="240" stroke="#1a73e8" stroke-width="3"/>
  <line x1="548" y1="240" x2="672" y2="240" stroke="#137333" stroke-width="3"/>
  <text x="480" y="130" text-anchor="middle" font-family="sans-serif" font-size="22" font-weight="700" fill="#202124">{safe_title}</text>
  <text x="480" y="445" text-anchor="middle" font-family="sans-serif" font-size="16" fill="#3c4043">{safe_cap}</text>
  <text x="480" y="480" text-anchor="middle" font-family="sans-serif" font-size="12" fill="#5f6368">Offline Diagram Preview · Style: {safe_style}</text>
</svg>"""
  return svg.encode("utf-8")


class VertexMediaClients:
  """Unified media & LLM facade with Strategic Model Routing and telemetry."""

  def __init__(
      self,
      config: StudioConfig,
      logger: StructuredTelemetryLogger,
      tracer: DistributedTracer,
  ) -> None:
    self._config = config
    self._logger = logger
    self._tracer = tracer
    self._genai_client: Any = None
    self._tts_client: Any = None
    self._init_clients()

  def _init_clients(self) -> None:
    if self._config.offline_demo:
      return
    api_key = self._config.get_optional_api_key()
    has_vertex_adc = bool(self._config.gcp_project_id)
    if self._config.app_env != "gcp" and not api_key and not has_vertex_adc:
      return
    try:
      from google import genai  # type: ignore[import-not-found]

      if has_vertex_adc:
        self._genai_client = genai.Client(
            vertexai=True,
            project=self._config.gcp_project_id,
            location=self._config.effective_gemini_location,
        )
      elif api_key:
        self._genai_client = genai.Client(api_key=api_key)
    except Exception:
      self._genai_client = None

    if self._config.app_env == "gcp" or has_vertex_adc:
      try:
        from google.cloud import texttospeech  # type: ignore[import-not-found]

        self._tts_client = texttospeech.TextToSpeechClient()
      except Exception:
        self._tts_client = None

  def _is_strict_live(
      self, *, gcp_project_id: str = "", gcp_access_token: str = ""
  ) -> bool:
    return bool(
        self._config.app_env == "gcp"
        or (gcp_project_id and gcp_access_token)
        or self._genai_client is not None
    )

  def has_live_vertex(
      self, *, gcp_project_id: str = "", gcp_access_token: str = ""
  ) -> bool:
    if self._config.app_env == "gcp":
      return self._genai_client is not None
    return bool(
        (gcp_project_id and gcp_access_token) or self._genai_client is not None
    )

  def generate_text(
      self,
      *,
      role: str,
      prompt: str,
      system_instruction: str = "",
      user_id: str = "",
      session_id: str = "",
      fallback_text: str = "",
      gcp_project_id: str = "",
      gcp_access_token: str = "",
      contents: list[dict[str, Any]] | None = None,
      thinking_level_override: str = "",
  ) -> dict[str, Any]:
    """Routes text generation to Neon or Helium and captures token/latency telemetry."""
    model_name = self._config.resolve_model(role)
    strict_live = self._is_strict_live(
        gcp_project_id=gcp_project_id, gcp_access_token=gcp_access_token
    )
    t0 = time.perf_counter()
    with self._tracer.start_span(
        f"llm.generate_text:{role}",
        {"llm.model": model_name, "llm.role": role, "user.id": user_id},
    ) as span_meta:
      trace_id = span_meta["trace_id"]
      span_id = span_meta["span_id"]
      text = ""
      tokens: dict[str, int] | None = None
      mode = "offline_demo"
      last_err: Exception | None = None
      gen_cfg = build_text_generation_config(
          self._config,
          model_name=model_name,
          role=role,
          thinking_level_override=thinking_level_override,
      )
      req_contents = (
          contents if contents else [{"role": "user", "parts": [{"text": prompt}]}]
      )

      # Path 1: Google GenAI SDK (Cloud Run Workload Identity / ADC — primary path on GCP)
      if self._genai_client is not None:
        try:
          from google.genai import types  # type: ignore[import-not-found]

          sdk_cfg_kwargs: dict[str, Any] = {
              "system_instruction": system_instruction or None,
              "max_output_tokens": gen_cfg["maxOutputTokens"],
          }
          if "temperature" in gen_cfg:
            sdk_cfg_kwargs["temperature"] = gen_cfg["temperature"]
          if "thinkingConfig" in gen_cfg and hasattr(types, "ThinkingConfig"):
            sdk_cfg_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=gen_cfg["thinkingConfig"]["thinkingLevel"]
            )
          resp = self._genai_client.models.generate_content(
              model=model_name,
              contents=req_contents if contents else prompt,
              config=types.GenerateContentConfig(**sdk_cfg_kwargs),
          )
          text = str(getattr(resp, "text", "") or "").strip()
          usage = getattr(resp, "usage_metadata", None)
          if usage is not None:
            p_tok = getattr(usage, "prompt_token_count", None)
            c_tok = getattr(usage, "candidates_token_count", None)
            t_tok = getattr(usage, "total_token_count", None)
            if p_tok is not None or c_tok is not None:
              tokens = {
                  "prompt_tokens": int(p_tok or 0),
                  "completion_tokens": int(c_tok or 0),
                  "total_tokens": int(t_tok or ((p_tok or 0) + (c_tok or 0))),
              }
          if text:
            mode = "vertex_sdk"
        except Exception as exc:
          last_err = exc
          self._logger.log(
              "WARNING",
              "llm_fallback",
              f"Vertex AI SDK call failed for role '{role}' ({model_name}).",
              trace_id=trace_id,
              span_id=span_id,
              user_id=user_id,
              session_id=session_id,
              model_name=model_name,
              metadata={"error_class": type(exc).__name__},
          )

      # Path 2: Local dev-only BYO project/token Vertex AI REST call (disabled in APP_ENV=gcp)
      if (
          not text
          and self._config.app_env != "gcp"
          and gcp_project_id
          and gcp_access_token
      ):
        try:
          url = _vertex_url(
              gcp_project_id,
              model_name,
              location=self._config.effective_gemini_location,
              api_version=self._config.gemini_api_version,
          )
          body: dict[str, Any] = {
              "contents": req_contents,
              "generationConfig": gen_cfg,
          }
          if system_instruction:
            body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
          resp = _post_vertex_json(
              url, gcp_access_token, gcp_project_id, body, timeout=120
          )
          cands = resp.get("candidates", [])
          if cands:
            parts = cands[0].get("content", {}).get("parts", [])
            text_parts = [
                p["text"]
                for p in parts
                if isinstance(p, dict) and p.get("text") and not p.get("thought")
            ]
            text = (text_parts[-1] if text_parts else "").strip()
          usage = resp.get("usageMetadata") or {}
          if (
              usage.get("promptTokenCount") is not None
              or usage.get("candidatesTokenCount") is not None
          ):
            p_tok = int(usage.get("promptTokenCount") or 0)
            c_tok = int(usage.get("candidatesTokenCount") or 0)
            tokens = {
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "total_tokens": int(usage.get("totalTokenCount") or (p_tok + c_tok)),
            }
          if text:
            mode = "vertex_rest_local"
        except Exception as exc:
          last_err = exc
          self._logger.log(
              "WARNING",
              "llm_fallback",
              f"Local Vertex AI REST call failed for role '{role}' ({model_name}).",
              trace_id=trace_id,
              span_id=span_id,
              user_id=user_id,
              session_id=session_id,
              model_name=model_name,
              metadata={"error_class": type(exc).__name__},
          )

      if not text:
        if strict_live:
          raise RuntimeError(
              f"Live model generation returned empty text for role '{role}' ({model_name})."
          ) from last_err
        text = fallback_text or f"Generated content for role {role}."

      latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
      self._logger.log(
          "INFO",
          "llm_call",
          f"Completed routed LLM call ({role} -> {model_name}, mode={mode}) in {latency_ms:.1f} ms.",
          trace_id=trace_id,
          span_id=span_id,
          user_id=user_id,
          session_id=session_id,
          model_name=model_name,
          latency_ms=latency_ms,
          tokens=tokens,
          metadata={"role": role, "mode": mode, "output_chars": len(text)},
      )
      return {
          "text": text,
          "model": model_name,
          "mode": mode,
          "latency_ms": latency_ms,
          "tokens": tokens,
      }

  def generate_illustration(
      self,
      *,
      title: str,
      prompt: str,
      style_guide: str,
      user_id: str = "",
      gcp_project_id: str = "",
      gcp_access_token: str = "",
  ) -> tuple[bytes, str, str]:
    """Generates an illustration via Vertex AI Nano Banana 3 (explicit error in live mode)."""
    model_name = self._config.resolve_model("image_gen")
    strict_live = self._is_strict_live(
        gcp_project_id=gcp_project_id, gcp_access_token=gcp_access_token
    )
    last_err: Exception | None = None
    with self._tracer.start_span(
        "media.generate_illustration",
        {"media.model": model_name, "user.id": user_id},
    ) as span_meta:
      if self._genai_client is not None:
        try:
          from google.genai import types  # type: ignore[import-not-found]

          resp = self._genai_client.models.generate_content(
              model=model_name,
              contents=f"{prompt}. Visual style: {style_guide}",
              config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
          )
          for cand in getattr(resp, "candidates", []) or []:
            content = getattr(cand, "content", None)
            for part in getattr(content, "parts", []) or []:
              inline = getattr(part, "inline_data", None)
              if inline and getattr(inline, "data", None):
                mime = str(getattr(inline, "mime_type", None) or "image/png")
                ext = "png" if "png" in mime else "jpg"
                return bytes(inline.data), mime, ext
        except Exception as exc:
          last_err = exc
          self._logger.log(
              "WARNING",
              "image_gen_fallback",
              f"Image generation SDK call failed for {model_name}.",
              trace_id=span_meta["trace_id"],
              span_id=span_meta["span_id"],
              user_id=user_id,
              model_name=model_name,
              metadata={"error_class": type(exc).__name__},
          )

      if self._config.app_env != "gcp" and gcp_project_id and gcp_access_token:
        try:
          url = _vertex_url(
              gcp_project_id,
              model_name,
              location=self._config.effective_gemini_location,
              api_version=self._config.gemini_api_version,
          )
          body = {
              "contents": [{
                  "role": "user",
                  "parts": [{"text": f"{prompt}. Visual style: {style_guide}"}],
              }],
              "generationConfig": {"responseModalities": ["IMAGE"]},
          }
          resp = _post_vertex_json(
              url, gcp_access_token, gcp_project_id, body, timeout=120
          )
          for cand in resp.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
              inline = part.get("inlineData") or part.get("inline_data")
              if inline and inline.get("data"):
                mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png")
                ext = "png" if "png" in mime else "jpg"
                return base64.b64decode(inline["data"]), mime, ext
        except Exception as exc:
          last_err = exc
          self._logger.log(
              "WARNING",
              "image_gen_fallback",
              f"Local image generation REST call failed for {model_name}.",
              trace_id=span_meta["trace_id"],
              span_id=span_meta["span_id"],
              user_id=user_id,
              model_name=model_name,
              metadata={"error_class": type(exc).__name__},
          )

      if strict_live:
        raise RuntimeError(
            f"Illustration generation failed for '{title}' ({model_name})."
        ) from last_err
      return _generate_placeholder_svg(title, prompt, style_guide), "image/svg+xml", "svg"

  def synthesize_audio_to_file(
      self,
      *,
      spoken_text: str,
      voice_name: str,
      narration_style: str,
      dest_dir: Path,
      stem: str,
      user_id: str = "",
      gcp_project_id: str = "",
      gcp_access_token: str = "",
  ) -> tuple[Path, str, str, float, str]:
    """Synthesizes audio directly to disk (CBR MP3 via ffmpeg when available).

    Streams PCM chunks to temp files to avoid holding full-chapter WAV buffers
    in container RAM. Raises in live mode rather than emitting silent audio.
    """
    t0 = time.perf_counter()
    dest_dir.mkdir(parents=True, exist_ok=True)
    tts_model = self._config.resolve_model("tts_engine")
    strict_live = self._is_strict_live(
        gcp_project_id=gcp_project_id, gcp_access_token=gcp_access_token
    )
    style_map = {
        "auto": "Natural, warm, clear audiobook narrator pacing.",
        "documentary": "Authoritative, calm documentary narrator with crisp diction.",
        "conversational": "Friendly, engaging conversational narrator.",
        "executive_brief": "Crisp, confident executive briefing tone.",
        "storyteller": "Expressive storyteller with engaging pacing and pauses.",
        "academic": "Measured, articulate university lecturer tone.",
    }
    style_prompt = style_map.get(narration_style, narration_style or style_map["auto"])
    canonical_voice = normalize_voice_name(voice_name)
    gemini_voice = CLOUD_TTS_TO_GEMINI_VOICE.get(canonical_voice, canonical_voice or DEFAULT_VOICE_NAME)
    cloud_tts_voice = GEMINI_TO_CLOUD_TTS_VOICE.get(gemini_voice, "en-US-Journey-F")
    last_err: Exception | None = None

    with self._tracer.start_span(
        "media.synthesize_audio",
        {
            "tts.model": tts_model,
            "tts.voice": gemini_voice,
            "tts.style": narration_style,
            "user.id": user_id,
        },
    ) as span_meta:
      chunks = _chunk_text_for_tts(spoken_text, max_chars=1800)

      # Path 1a: Google GenAI SDK Gemini 3.8 Flash TTS (primary on Cloud Run ADC; preserves narration_style)
      if self._genai_client is not None and tts_model.startswith("gemini-") and chunks:
        try:
          from google.genai import types  # type: ignore[import-not-found]

          wav_path = dest_dir / f"{stem}.wav"
          total_pcm_bytes = 0
          sr, ch, sw = 24000, 1, 2
          writer: wave.Wave_write | None = None
          try:
            for chunk in chunks:
              part_dict: dict[str, Any] = {"text": chunk}
              if style_prompt and style_prompt.strip():
                part_dict["speech_metadata"] = {"style": style_prompt.strip()}
              tts_cfg = types.GenerateContentConfig(
                  response_modalities=["AUDIO"],
                  speech_config=types.SpeechConfig(
                      voice_config=types.VoiceConfig(
                          prebuilt_voice_config=types.PrebuiltVoiceConfig(
                              voice_name=gemini_voice
                          )
                      )
                  ),
              )
              try:
                resp = self._genai_client.models.generate_content(
                    model=tts_model,
                    contents=[{"role": "user", "parts": [part_dict]}],
                    config=tts_cfg,
                )
              except Exception as style_exc:
                err_low = str(style_exc).lower()
                if "speech_metadata" in part_dict and (
                    isinstance(style_exc, (TypeError, ValueError))
                    or "speechmetadata" in err_low
                    or "speech_metadata" in err_low
                ):
                  # Never concatenate style_prompt into text (Gemini TTS reads text strictly verbatim).
                  resp = self._genai_client.models.generate_content(
                      model=tts_model,
                      contents=[{"role": "user", "parts": [{"text": chunk}]}],
                      config=tts_cfg,
                  )
                else:
                  raise
              audio_bytes: bytes | None = None
              for cand in getattr(resp, "candidates", []) or []:
                content = getattr(cand, "content", None)
                for part in getattr(content, "parts", []) or []:
                  inline = getattr(part, "inline_data", None)
                  if inline and getattr(inline, "data", None):
                    audio_bytes = bytes(inline.data)
                    break
                if audio_bytes:
                  break
              if audio_bytes:
                pcm, c_sr, c_ch, c_sw = _extract_wav_pcm(audio_bytes)
                if writer is None:
                  sr, ch, sw = c_sr, c_ch, c_sw
                  writer = wave.open(str(wav_path), "wb")
                  writer.setnchannels(ch)
                  writer.setsampwidth(sw)
                  writer.setframerate(sr)
                writer.writeframes(pcm)
                total_pcm_bytes += len(pcm)
          finally:
            if writer is not None:
              writer.close()

          if total_pcm_bytes > 0:
            dur = round(total_pcm_bytes / max(1, sr * ch * sw), 1)
            mp3_path = dest_dir / f"{stem}.mp3"
            if transcode_wav_file_to_mp3(wav_path, mp3_path):
              wav_path.unlink(missing_ok=True)
              out_path, mime, ext = mp3_path, "audio/mpeg", "mp3"
            else:
              out_path, mime, ext = wav_path, "audio/wav", "wav"
            self._logger.log(
                "INFO",
                "tts_synthesized",
                f"Synthesized {tts_model} SDK {ext.upper()} ({out_path.stat().st_size} bytes, {dur}s).",
                trace_id=span_meta["trace_id"],
                span_id=span_meta["span_id"],
                user_id=user_id,
                model_name=tts_model,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
            return out_path, mime, ext, dur, "vertex_tts"
        except Exception as exc:
          last_err = exc
          self._logger.log(
              "WARNING",
              "tts_fallback",
              f"Vertex AI TTS SDK call failed for {tts_model}.",
              trace_id=span_meta["trace_id"],
              span_id=span_meta["span_id"],
              user_id=user_id,
              model_name=tts_model,
              metadata={"error_class": type(exc).__name__},
          )

      # Path 1b: Local dev-only Vertex AI REST Gemini 3.8 Flash TTS streamed to temp WAV -> MP3
      if (
          self._config.app_env != "gcp"
          and gcp_project_id
          and gcp_access_token
          and tts_model.startswith("gemini-")
          and chunks
      ):
        try:
          url = _vertex_url(
              gcp_project_id,
              tts_model,
              location=self._config.effective_gemini_location,
              api_version=self._config.gemini_api_version,
          )
          wav_path = dest_dir / f"{stem}.wav"
          total_pcm_bytes = 0
          sr, ch, sw = 24000, 1, 2
          writer: wave.Wave_write | None = None
          try:
            for chunk in chunks:
              body = {
                  "contents": [{
                      "role": "user",
                      "parts": [{
                          "text": chunk,
                          "speechMetadata": {"style": style_prompt},
                      }],
                  }],
                  "generationConfig": {
                      "responseModalities": ["AUDIO"],
                      "speechConfig": {"voiceConfig": {"voice": gemini_voice}},
                  },
              }
              resp = _post_vertex_json(url, gcp_access_token, gcp_project_id, body, timeout=180)
              audio_b64 = ""
              for cand in resp.get("candidates", []):
                for part in cand.get("content", {}).get("parts", []):
                  inline = part.get("inlineData") or part.get("inline_data")
                  if inline and inline.get("data"):
                    audio_b64 = inline["data"]
                    break
                if audio_b64:
                  break
              if audio_b64:
                raw = base64.b64decode(audio_b64)
                pcm, c_sr, c_ch, c_sw = _extract_wav_pcm(raw)
                if writer is None:
                  sr, ch, sw = c_sr, c_ch, c_sw
                  writer = wave.open(str(wav_path), "wb")
                  writer.setnchannels(ch)
                  writer.setsampwidth(sw)
                  writer.setframerate(sr)
                writer.writeframes(pcm)
                total_pcm_bytes += len(pcm)
          finally:
            if writer is not None:
              writer.close()

          if total_pcm_bytes > 0:
            dur = round(total_pcm_bytes / max(1, sr * ch * sw), 1)
            mp3_path = dest_dir / f"{stem}.mp3"
            if transcode_wav_file_to_mp3(wav_path, mp3_path):
              wav_path.unlink(missing_ok=True)
              out_path, mime, ext = mp3_path, "audio/mpeg", "mp3"
            else:
              out_path, mime, ext = wav_path, "audio/wav", "wav"
            self._logger.log(
                "INFO",
                "tts_synthesized",
                f"Synthesized {tts_model} {ext.upper()} ({out_path.stat().st_size} bytes, {dur}s).",
                trace_id=span_meta["trace_id"],
                span_id=span_meta["span_id"],
                user_id=user_id,
                model_name=tts_model,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
            return out_path, mime, ext, dur, "vertex_tts"
        except Exception as exc:
          last_err = exc
          self._logger.log(
              "WARNING",
              "tts_fallback",
              f"Vertex AI TTS failed for {tts_model}.",
              trace_id=span_meta["trace_id"],
              span_id=span_meta["span_id"],
              user_id=user_id,
              model_name=tts_model,
              metadata={"error_class": type(exc).__name__},
          )

      # Path 2: Google Cloud Text-to-Speech SDK (Cloud Run ADC) — chunked, no silent truncation
      if self._tts_client is not None and chunks:
        try:
          from google.cloud import texttospeech  # type: ignore[import-not-found]

          mp3_path = dest_dir / f"{stem}.mp3"
          voice = texttospeech.VoiceSelectionParams(
              language_code="en-US", name=cloud_tts_voice
          )
          audio_cfg = texttospeech.AudioConfig(
              audio_encoding=texttospeech.AudioEncoding.MP3
          )
          with mp3_path.open("wb") as out_fh:
            for chunk in chunks:
              resp = self._tts_client.synthesize_speech(
                  input=texttospeech.SynthesisInput(text=chunk),
                  voice=voice,
                  audio_config=audio_cfg,
              )
              out_fh.write(bytes(resp.audio_content))
          est_sec = round(max(1.0, len(spoken_text.split()) / 2.5), 1)
          self._logger.log(
              "INFO",
              "tts_synthesized",
              f"Synthesized Cloud TTS MP3 ({mp3_path.stat().st_size} bytes).",
              trace_id=span_meta["trace_id"],
              span_id=span_meta["span_id"],
              user_id=user_id,
              model_name="cloud-tts",
              latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
          )
          return mp3_path, "audio/mpeg", "mp3", est_sec, "cloud_tts"
        except Exception as exc:
          last_err = exc
          self._logger.log(
              "WARNING",
              "tts_fallback",
              "Cloud TTS synthesis failed.",
              trace_id=span_meta["trace_id"],
              span_id=span_meta["span_id"],
              user_id=user_id,
              metadata={"error_class": type(exc).__name__},
          )

      if strict_live:
        raise RuntimeError(
            f"Audio synthesis failed ({tts_model} / cloud-tts)."
        ) from last_err

      # Path 3: Offline demo preview only (silent WAV artifact; UI uses Browser Speech API).
      wav_path = dest_dir / f"{stem}.wav"
      wav_path.write_bytes(_generate_placeholder_wav())
      est_sec = round(max(1.0, len(spoken_text.split()) / 2.5), 1)
      self._logger.log(
          "WARNING",
          "tts_offline_preview",
          "Offline demo mode: saved silent placeholder WAV for Browser Speech preview.",
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          model_name=tts_model,
      )
      return wav_path, "audio/wav", "wav", est_sec, "offline_demo"

  def _synthesize_single_chunk_pcm(
      self,
      *,
      chunk_text: str,
      style_prompt: str,
      gemini_voice: str,
      cloud_tts_voice: str,
      tts_model: str,
      gcp_project_id: str = "",
      gcp_access_token: str = "",
  ) -> tuple[bytes | None, int, int, int, str]:
    """Synthesizes one TTS chunk to PCM (or returns None if unavailable)."""
    if self._genai_client is not None and tts_model.startswith("gemini-"):
      from google.genai import types  # type: ignore[import-not-found]

      part_dict: dict[str, Any] = {"text": chunk_text}
      if style_prompt and style_prompt.strip():
        part_dict["speech_metadata"] = {"style": style_prompt.strip()}
      tts_cfg = types.GenerateContentConfig(
          response_modalities=["AUDIO"],
          speech_config=types.SpeechConfig(
              voice_config=types.VoiceConfig(
                  prebuilt_voice_config=types.PrebuiltVoiceConfig(
                      voice_name=gemini_voice
                  )
              )
          ),
      )
      try:
        resp = self._genai_client.models.generate_content(
            model=tts_model,
            contents=[{"role": "user", "parts": [part_dict]}],
            config=tts_cfg,
        )
      except Exception as style_exc:
        err_low = str(style_exc).lower()
        if "speech_metadata" in part_dict and (
            isinstance(style_exc, (TypeError, ValueError))
            or "speechmetadata" in err_low
            or "speech_metadata" in err_low
        ):
          # Never concatenate style_prompt into text (Gemini TTS reads text strictly verbatim).
          resp = self._genai_client.models.generate_content(
              model=tts_model,
              contents=[{"role": "user", "parts": [{"text": chunk_text}]}],
              config=tts_cfg,
          )
        else:
          raise
      for cand in getattr(resp, "candidates", []) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", []) or []:
          inline = getattr(part, "inline_data", None)
          if inline and getattr(inline, "data", None):
            pcm, sr, ch, sw = _extract_wav_pcm(bytes(inline.data))
            return pcm, sr, ch, sw, "vertex_tts"

    if (
        self._config.app_env != "gcp"
        and gcp_project_id
        and gcp_access_token
        and tts_model.startswith("gemini-")
    ):
      url = _vertex_url(
          gcp_project_id,
          tts_model,
          location=self._config.effective_gemini_location,
          api_version=self._config.gemini_api_version,
      )
      body = {
          "contents": [{
              "role": "user",
              "parts": [{
                  "text": chunk_text,
                  "speechMetadata": {"style": style_prompt},
              }],
          }],
          "generationConfig": {
              "responseModalities": ["AUDIO"],
              "speechConfig": {"voiceConfig": {"voice": gemini_voice}},
          },
      }
      resp = _post_vertex_json(url, gcp_access_token, gcp_project_id, body, timeout=180)
      for cand in resp.get("candidates", []):
        for part in cand.get("content", {}).get("parts", []):
          inline = part.get("inlineData") or part.get("inline_data")
          if inline and inline.get("data"):
            pcm, sr, ch, sw = _extract_wav_pcm(base64.b64decode(inline["data"]))
            return pcm, sr, ch, sw, "vertex_tts"

    if self._tts_client is not None:
      from google.cloud import texttospeech  # type: ignore[import-not-found]

      voice = texttospeech.VoiceSelectionParams(
          language_code="en-US", name=cloud_tts_voice
      )
      audio_cfg = texttospeech.AudioConfig(
          audio_encoding=texttospeech.AudioEncoding.LINEAR16,
          sample_rate_hertz=24000,
      )
      resp = self._tts_client.synthesize_speech(
          input=texttospeech.SynthesisInput(text=chunk_text),
          voice=voice,
          audio_config=audio_cfg,
      )
      pcm, sr, ch, sw = _extract_wav_pcm(bytes(resp.audio_content))
      return pcm, sr, ch, sw, "cloud_tts"

    return None, 24000, 1, 2, "offline_demo"

  def synthesize_tts_manifest_to_file(
      self,
      *,
      manifest: dict[str, Any],
      dest_dir: Path,
      stem: str,
      batch_size: int = 3,
      user_id: str = "",
      gcp_project_id: str = "",
      gcp_access_token: str = "",
      on_chunk_progress: Any = None,
  ) -> tuple[Path, str, str, float, str, dict[str, Any]]:
    """Synthesizes a structured TTS JSON manifest in bounded batches and stitches one audio file.

    Inserts smooth inter-section silence (``pause_after_ms``) between chunks,
    stitches PCM into a single temp WAV file, and transcodes to CBR MP3 via
    ``ffmpeg`` (falling back to stitched WAV if ``ffmpeg`` is unavailable).
    """
    t0 = time.perf_counter()
    dest_dir.mkdir(parents=True, exist_ok=True)
    tts_model = self._config.resolve_model("tts_engine")
    strict_live = self._is_strict_live(
        gcp_project_id=gcp_project_id, gcp_access_token=gcp_access_token
    )
    chunks = [dict(c) for c in manifest.get("chunks", []) if str(c.get("text", "")).strip()]
    style_prompt = str(manifest.get("style_prompt") or "Natural, warm, clear audiobook narrator pacing.")
    canonical_voice = normalize_voice_name(str(manifest.get("voice_name") or DEFAULT_VOICE_NAME))
    gemini_voice = CLOUD_TTS_TO_GEMINI_VOICE.get(canonical_voice, canonical_voice or DEFAULT_VOICE_NAME)
    cloud_tts_voice = GEMINI_TO_CLOUD_TTS_VOICE.get(gemini_voice, "en-US-Journey-F")
    updated_manifest = dict(manifest)
    updated_manifest["chunks"] = chunks

    if not chunks:
      wav_path = dest_dir / f"{stem}.wav"
      wav_path.write_bytes(_generate_placeholder_wav(0.4))
      return wav_path, "audio/wav", "wav", 0.4, "offline_demo", updated_manifest

    with self._tracer.start_span(
        "media.synthesize_tts_manifest",
        {
            "tts.model": tts_model,
            "tts.voice": gemini_voice,
            "tts.chunks": len(chunks),
            "tts.batch_size": max(1, batch_size),
            "user.id": user_id,
        },
    ) as span_meta:
      wav_path = dest_dir / f"{stem}.wav"
      total_pcm_bytes = 0
      sr, ch, sw = 24000, 1, 2
      audio_mode = "offline_demo"
      writer: wave.Wave_write | None = None
      last_err: Exception | None = None
      step = max(1, int(batch_size))

      try:
        for batch_start in range(0, len(chunks), step):
          batch = chunks[batch_start : batch_start + step]
          for item in batch:
            pcm: bytes | None = None
            try:
              pcm, c_sr, c_ch, c_sw, mode = self._synthesize_single_chunk_pcm(
                  chunk_text=str(item["text"]),
                  style_prompt=style_prompt,
                  gemini_voice=gemini_voice,
                  cloud_tts_voice=cloud_tts_voice,
                  tts_model=tts_model,
                  gcp_project_id=gcp_project_id,
                  gcp_access_token=gcp_access_token,
              )
              if pcm:
                audio_mode = mode
            except Exception as exc:
              last_err = exc
              self._logger.log(
                  "WARNING",
                  "tts_chunk_retry_or_fallback",
                  f"TTS chunk {item.get('chunk_index')} failed ({type(exc).__name__}).",
                  trace_id=span_meta["trace_id"],
                  span_id=span_meta["span_id"],
                  user_id=user_id,
                  model_name=tts_model,
                  metadata={"chunk_index": item.get("chunk_index"), "error_class": type(exc).__name__},
              )
              if strict_live:
                raise RuntimeError(
                    f"TTS synthesis failed on chunk {item.get('chunk_index')} ({type(exc).__name__})."
                ) from exc

            if pcm is None:
              if strict_live:
                raise RuntimeError(
                    f"TTS synthesis returned empty audio on chunk {item.get('chunk_index')}."
                ) from last_err
              # Offline demo: proportional short silent PCM chunk so stitching is still exercised end-to-end.
              c_sr, c_ch, c_sw = 16000, 1, 2
              pcm = bytes(int(c_sr * 0.25) * c_ch * c_sw)

            if writer is None:
              sr, ch, sw = c_sr, c_ch, c_sw
              writer = wave.open(str(wav_path), "wb")
              writer.setnchannels(ch)
              writer.setsampwidth(sw)
              writer.setframerate(sr)

            writer.writeframes(pcm)
            total_pcm_bytes += len(pcm)

            pause_ms = int(item.get("pause_after_ms") or 160)
            if pause_ms > 0:
              silence_frames = int(sr * (pause_ms / 1000.0))
              silence = bytes(silence_frames * ch * sw)
              writer.writeframes(silence)
              total_pcm_bytes += len(silence)

            item["status"] = "DONE"
            if callable(on_chunk_progress):
              done_count = sum(1 for c in chunks if c.get("status") == "DONE")
              on_chunk_progress(done_count, len(chunks), int(item.get("chunk_index", 0)))
      finally:
        if writer is not None:
          writer.close()

      actual_dur = round(total_pcm_bytes / max(1, sr * ch * sw), 1)
      if audio_mode == "offline_demo":
        total_words = sum(len(str(c.get("text", "")).split()) for c in chunks)
        dur = round(max(actual_dur, total_words / 2.5), 1)
      else:
        dur = actual_dur

      mp3_path = dest_dir / f"{stem}.mp3"
      if audio_mode != "offline_demo" and transcode_wav_file_to_mp3(wav_path, mp3_path):
        wav_path.unlink(missing_ok=True)
        out_path, mime, ext = mp3_path, "audio/mpeg", "mp3"
      else:
        out_path, mime, ext = wav_path, "audio/wav", "wav"

      updated_manifest["status"] = "COMPLETED"
      updated_manifest["audio_mode"] = audio_mode
      updated_manifest["duration_sec"] = dur
      self._logger.log(
          "INFO" if audio_mode != "offline_demo" else "WARNING",
          "tts_synthesized" if audio_mode != "offline_demo" else "tts_offline_preview",
          (
              f"Stitched {len(chunks)} TTS chunk(s) into {ext.upper()} "
              f"({out_path.stat().st_size} bytes, {dur}s, mode={audio_mode})."
          ),
          trace_id=span_meta["trace_id"],
          span_id=span_meta["span_id"],
          user_id=user_id,
          model_name=tts_model,
          latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
          metadata={"chunks_stitched": len(chunks), "batch_size": step, "audio_mode": audio_mode},
      )
      return out_path, mime, ext, dur, audio_mode, updated_manifest

  def synthesize_audio(
      self,
      *,
      spoken_text: str,
      voice_name: str,
      narration_style: str,
      user_id: str = "",
      gcp_project_id: str = "",
      gcp_access_token: str = "",
  ) -> tuple[bytes, str, str, float, str]:
    """Convenience wrapper returning bytes while keeping temp-file transcoding."""
    with tempfile.TemporaryDirectory(prefix="book_tts_") as tmp:
      out_path, mime, ext, dur, mode = self.synthesize_audio_to_file(
          spoken_text=spoken_text,
          voice_name=voice_name,
          narration_style=narration_style,
          dest_dir=Path(tmp),
          stem="chapter",
          user_id=user_id,
          gcp_project_id=gcp_project_id,
          gcp_access_token=gcp_access_token,
      )
      return out_path.read_bytes(), mime, ext, dur, mode


def clean_narration_text(markdown_prose: str) -> str:
  """Deterministic speech-safety sanitizer run after narration adaptation."""
  text = re.sub(r"https?://\S+", "", markdown_prose)
  text = re.sub(r"[#*_`>|]+", " ", text)
  text = re.sub(r"\s+", " ", text).strip()
  return text


def evaluate_chapter_quality(
    *,
    chapter_title: str,
    prose: str,
    spoken_script: str,
    audience: str,
) -> dict[str, Any]:
  """Deterministic quality floor verifying chapter length and speech hygiene."""
  issues: list[str] = []
  if len(prose.split()) < 40:
    issues.append("Chapter draft is shorter than the minimum 40-word quality floor.")
  if any(sym in spoken_script for sym in ("```", "http://", "https://", "###", "**")):
    issues.append("Spoken narration script still contains raw Markdown or URLs.")
  score = max(0.0, round(1.0 - 0.35 * len(issues), 2))
  return {
      "chapter_title": chapter_title,
      "audience": audience,
      "passed": len(issues) == 0,
      "score": score,
      "issues": issues,
  }
