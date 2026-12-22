"""Strict input/output JSON schemas for all ADK agent tools and API boundaries.

Uses Pydantic v2 when installed (Cloud Run / ADK runtime) and provides a
compatible stdlib validation shim so unit tests and the local preview server run
in minimal Python environments without sacrificing schema enforcement.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from book_studio_agent.config import DEFAULT_VOICE_NAME

try:
  from pydantic import BaseModel, ConfigDict, Field, ValidationError  # type: ignore[import-not-found]

  HAS_PYDANTIC = True
except ImportError:
  HAS_PYDANTIC = False

  class ValidationError(ValueError):
    """Fallback schema validation error when Pydantic is not installed."""


ALLOWED_DOC_TYPES = ("book", "white_paper", "technical_guide", "story")
ALLOWED_DETAIL_LEVELS = ("concise", "standard", "deep")
ALLOWED_IMAGE_MODES = ("auto", "yes", "no")
ALLOWED_NARRATION_STYLES = (
    "auto",
    "documentary",
    "conversational",
    "executive_brief",
    "storyteller",
    "academic",
    "custom",
)
# Canonical Gemini 3.8 Flash TTS voices (Cloud TTS mapping applied transparently when needed).
ALLOWED_VOICES = (
    "Kore",
    "Charon",
    "Aoede",
    "Leda",
    "Puck",
    "Fenrir",
    "Zephyr",
    "Despina",
    "Orus",
)

GEMINI_TO_CLOUD_TTS_VOICE: dict[str, str] = {
    "Kore": "en-US-Journey-F",
    "Charon": "en-US-Journey-D",
    "Aoede": "en-US-Journey-O",
    "Leda": "en-US-Studio-O",
    "Puck": "en-US-Studio-Q",
    "Fenrir": "en-US-Journey-D",
    "Zephyr": "en-US-Journey-F",
    "Despina": "en-US-Studio-O",
    "Orus": "en-US-Journey-D",
}

CLOUD_TTS_TO_GEMINI_VOICE: dict[str, str] = {
    "en-US-Journey-F": "Kore",
    "en-US-Journey-D": "Charon",
    "en-US-Journey-O": "Aoede",
    "en-US-Studio-O": "Leda",
    "en-US-Studio-Q": "Puck",
}


def normalize_voice_name(raw_voice: str | None) -> str:
  cleaned = str(raw_voice or "").strip()
  if not cleaned:
    return DEFAULT_VOICE_NAME
  if cleaned in ALLOWED_VOICES:
    return cleaned
  if cleaned in CLOUD_TTS_TO_GEMINI_VOICE:
    return CLOUD_TTS_TO_GEMINI_VOICE[cleaned]
  return DEFAULT_VOICE_NAME


def _validate_non_empty(value: str, field_name: str, max_len: int = 500) -> str:
  cleaned = str(value or "").strip()
  if not cleaned:
    raise ValidationError(f"'{field_name}' must be a non-empty string.")
  if len(cleaned) > max_len:
    raise ValidationError(
        f"'{field_name}' exceeds maximum length of {max_len} characters."
    )
  return cleaned


def _validate_choice(value: str, allowed: tuple[str, ...], field_name: str) -> str:
  cleaned = str(value or "").strip().lower()
  if cleaned not in allowed:
    raise ValidationError(
        f"Invalid '{field_name}'='{value}'. Allowed values: {', '.join(allowed)}."
    )
  return cleaned


if HAS_PYDANTIC:

  class CreateBookConceptInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=2, max_length=200, description="Working title of the book or white paper.")
    topic_description: str = Field(..., min_length=10, max_length=8000, description="Detailed description of subject matter and goals.")
    target_audience: str = Field(..., min_length=3, max_length=2000, description="Intended reader persona and experience level.")
    doc_type: Literal["book", "white_paper", "technical_guide", "story"] = Field(
        default="book", description="Format category of the publication."
    )
    detail_level: Literal["concise", "standard", "deep"] = Field(
        default="standard", description="Chapter length and drafting depth: concise (3 sections), standard (5 sections), or deep (7 sections)."
    )
    chapter_count: int = Field(default=4, ge=1, le=12, description="Target number of chapters (1-12).")
    generate_text: bool = Field(default=True, description="Whether to generate full manuscript text.")
    generate_audio: bool = Field(default=True, description="Whether to synthesize MP3 audiobook chapters.")
    image_mode: Literal["auto", "yes", "no"] = Field(
        default="auto", description="Illustration placement strategy: auto, yes, or no."
    )
    voice_name: str = Field(default=DEFAULT_VOICE_NAME, description="Voice identifier for audiobook narration.")
    narration_style: Literal[
        "auto", "documentary", "conversational", "executive_brief", "storyteller", "academic", "custom"
    ] = Field(default="auto", description="Narration tone preset.")
    custom_style_instructions: str = Field(default="", max_length=400, description="Optional custom narration guidance.")

  class RefineOutlineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    book_id: str = Field(..., min_length=4, max_length=64, description="Target book UUID.")
    chapter_titles: list[str] = Field(..., min_length=1, max_length=12, description="Ordered list of chapter titles.")
    chapter_summaries: list[str] = Field(default_factory=list, description="Optional 1-2 sentence summaries aligned to chapter_titles.")

  class ProductionRequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    book_id: str = Field(..., min_length=4, max_length=64, description="Book UUID to produce.")
    generate_text: bool = Field(default=True, description="Generate full chapter text.")
    generate_images: Literal["auto", "yes", "no"] = Field(default="auto", description="Generate chapter illustrations.")
    generate_audio: bool = Field(default=True, description="Synthesize chapter MP3 audio clips.")
    voice_name: str = Field(default=DEFAULT_VOICE_NAME, description="Narrator voice identifier.")
    narration_style: str = Field(default="auto", description="Narration reading style.")
    detail_level: Literal["concise", "standard", "deep"] = Field(
        default="standard", description="Chapter drafting depth: concise, standard, or deep."
    )
    human_confirmed: bool = Field(default=False, description="Server-controlled flag set only after human approval.")

  class DeleteBookInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    book_id: str = Field(..., min_length=4, max_length=64, description="Book UUID to permanently delete.")
    human_confirmed: bool = Field(default=False, description="Server-controlled flag set only after human approval.")

  class ToolResponseEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["success", "error", "confirmation_required"]
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
    error_code: str = ""
    recovery_guidance: str = ""

else:

  @dataclass
  class CreateBookConceptInput:
    title: str
    topic_description: str
    target_audience: str
    doc_type: str = "book"
    detail_level: str = "standard"
    chapter_count: int = 4
    generate_text: bool = True
    generate_audio: bool = True
    image_mode: str = "auto"
    voice_name: str = DEFAULT_VOICE_NAME
    narration_style: str = "auto"
    custom_style_instructions: str = ""

    def __post_init__(self) -> None:
      self.title = _validate_non_empty(self.title, "title", 200)
      self.topic_description = _validate_non_empty(
          self.topic_description, "topic_description", 8000
      )
      if len(self.topic_description) < 10:
        raise ValidationError(
            "'topic_description' must be at least 10 characters so the agent has sufficient context."
        )
      self.target_audience = _validate_non_empty(
          self.target_audience, "target_audience", 2000
      )
      self.doc_type = _validate_choice(self.doc_type, ALLOWED_DOC_TYPES, "doc_type")
      self.detail_level = _validate_choice(
          self.detail_level, ALLOWED_DETAIL_LEVELS, "detail_level"
      )
      self.image_mode = _validate_choice(
          self.image_mode, ALLOWED_IMAGE_MODES, "image_mode"
      )
      self.narration_style = _validate_choice(
          self.narration_style, ALLOWED_NARRATION_STYLES, "narration_style"
      )
      self.voice_name = normalize_voice_name(self.voice_name)
      self.chapter_count = int(self.chapter_count)
      if not (1 <= self.chapter_count <= 12):
        raise ValidationError("'chapter_count' must be between 1 and 12.")
      if not self.generate_text and not self.generate_audio:
        raise ValidationError(
            "At least one of 'generate_text' or 'generate_audio' must be True."
        )

    def model_dump(self) -> dict[str, Any]:
      return asdict(self)

  @dataclass
  class RefineOutlineInput:
    book_id: str
    chapter_titles: list[str]
    chapter_summaries: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
      self.book_id = _validate_non_empty(self.book_id, "book_id", 64)
      if not self.chapter_titles or len(self.chapter_titles) > 12:
        raise ValidationError("'chapter_titles' must contain between 1 and 12 titles.")
      self.chapter_titles = [
          _validate_non_empty(t, f"chapter_titles[{i}]", 200)
          for i, t in enumerate(self.chapter_titles)
      ]

    def model_dump(self) -> dict[str, Any]:
      return asdict(self)

  @dataclass
  class ProductionRequestInput:
    book_id: str
    generate_text: bool = True
    generate_images: str = "auto"
    generate_audio: bool = True
    voice_name: str = DEFAULT_VOICE_NAME
    narration_style: str = "auto"
    detail_level: str = "standard"
    human_confirmed: bool = False

    def __post_init__(self) -> None:
      self.book_id = _validate_non_empty(self.book_id, "book_id", 64)
      self.generate_images = _validate_choice(
          self.generate_images, ALLOWED_IMAGE_MODES, "generate_images"
      )
      self.narration_style = _validate_choice(
          self.narration_style, ALLOWED_NARRATION_STYLES, "narration_style"
      )
      self.detail_level = _validate_choice(
          self.detail_level, ALLOWED_DETAIL_LEVELS, "detail_level"
      )
      self.voice_name = normalize_voice_name(self.voice_name)

    def model_dump(self) -> dict[str, Any]:
      return asdict(self)

  @dataclass
  class DeleteBookInput:
    book_id: str
    human_confirmed: bool = False

    def __post_init__(self) -> None:
      self.book_id = _validate_non_empty(self.book_id, "book_id", 64)

    def model_dump(self) -> dict[str, Any]:
      return asdict(self)

  @dataclass
  class ToolResponseEnvelope:
    status: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    recovery_guidance: str = ""

    def model_dump(self) -> dict[str, Any]:
      return asdict(self)


def ok_response(message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
  return ToolResponseEnvelope(
      status="success", message=message, data=data or {}
  ).model_dump()


def error_response(
    error_code: str,
    message: str,
    recovery_guidance: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Returns a guided error payload so the LLM can self-correct without crashing."""
  return ToolResponseEnvelope(
      status="error",
      message=message,
      error_code=error_code,
      recovery_guidance=recovery_guidance,
      data=data or {},
  ).model_dump()


def confirmation_required_response(
    message: str,
    confirmation_id: str,
    action_summary: dict[str, Any],
) -> dict[str, Any]:
  """Signals a Human-in-the-Loop pause requiring explicit user approval."""
  return ToolResponseEnvelope(
      status="confirmation_required",
      message=message,
      data={
          "confirmation_id": confirmation_id,
          "action_summary": action_summary,
      },
      recovery_guidance=(
          "Pause and present the cost/impact summary to the user. Do NOT retry "
          "until the user explicitly approves or rejects the confirmation request."
      ),
  ).model_dump()
