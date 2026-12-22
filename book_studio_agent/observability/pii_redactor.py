"""Active PII and secret redaction for logging and long-term memory pipelines.

Supports batched Google Cloud DLP (Sensitive Data Protection API) when explicitly
enabled on GCP, with a deterministic regex engine (including Luhn validation for
payment-card numbers) running as defense-in-depth on every path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Callable


@dataclass(frozen=True)
class RedactionResult:
  text: str
  redacted_count: int = 0
  finding_types: list[str] = field(default_factory=list)


def _passes_luhn(digits_only: str) -> bool:
  if not digits_only.isdigit() or not (13 <= len(digits_only) <= 19):
    return False
  total = 0
  rev = digits_only[::-1]
  for idx, ch in enumerate(rev):
    num = ord(ch) - 48
    if idx % 2 == 1:
      num *= 2
      if num > 9:
        num -= 9
    total += num
  return total % 10 == 0


_CREDIT_CARD_CANDIDATE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")

_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        "GCP_API_KEY",
        re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        "OAUTH_BEARER_TOKEN",
        re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9\._\-]{16,}"),
        r"\1[REDACTED_TOKEN]",
    ),
    (
        "GENERIC_API_KEY",
        re.compile(r"\b(?:sk|ya29|ghp|gho|xoxb|xoxp)[-_A-Za-z0-9\.]{12,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "US_SSN",
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
        "[REDACTED_SSN]",
    ),
    (
        "EMAIL_ADDRESS",
        re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    (
        "PHONE_NUMBER",
        re.compile(r"(?<!\w)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\w)"),
        "[REDACTED_PHONE]",
    ),
]


class PiiRedactor:
  """Scrubs PII and credentials before text reaches logs, traces, or memory."""

  def __init__(
      self,
      *,
      enable_cloud_dlp: bool = False,
      gcp_project_id: str = "",
      on_dlp_error: Callable[[str], None] | None = None,
  ) -> None:
    self._enable_cloud_dlp = enable_cloud_dlp and bool(gcp_project_id)
    self._gcp_project_id = gcp_project_id
    self._on_dlp_error = on_dlp_error
    self._dlp_error_count = 0
    self._in_dlp_error = False
    self.init_errors: list[str] = []
    self._dlp_client: Any = None
    if self._enable_cloud_dlp:
      try:
        from google.cloud import dlp_v2  # type: ignore[import-not-found]

        self._dlp_client = dlp_v2.DlpServiceClient()
      except Exception as exc:
        err_cls = type(exc).__name__
        self.init_errors.append(err_cls)
        self._record_dlp_error(err_cls)
        self._dlp_client = None

  @property
  def dlp_error_count(self) -> int:
    return self._dlp_error_count

  def _record_dlp_error(self, error_class: str) -> None:
    self._dlp_error_count += 1
    if self._in_dlp_error or self._on_dlp_error is None:
      return
    self._in_dlp_error = True
    try:
      self._on_dlp_error(error_class)
    except Exception:
      pass
    finally:
      self._in_dlp_error = False

  def _scrub_regex(self, text: str) -> tuple[str, int, list[str]]:
    current = text
    count = 0
    found_types: list[str] = []

    for label, pattern, replacement in _PATTERNS:
      updated, n = pattern.subn(replacement, current)
      if n > 0:
        current = updated
        count += n
        if label not in found_types:
          found_types.append(label)

    # Luhn-validated payment-card check avoids masking numeric IDs/timestamps.
    cc_hits = 0

    def _replace_cc(match: re.Match[str]) -> str:
      nonlocal cc_hits
      raw = match.group(0)
      digits = re.sub(r"\D", "", raw)
      if _passes_luhn(digits):
        cc_hits += 1
        return "[REDACTED_CREDIT_CARD]"
      return raw

    current = _CREDIT_CARD_CANDIDATE.sub(_replace_cc, current)
    if cc_hits > 0:
      count += cc_hits
      found_types.append("CREDIT_CARD")
    return current, count, found_types

  def _dlp_deidentify_batch(self, texts: list[str]) -> list[str] | None:
    """De-identifies multiple strings in a single Cloud DLP table RPC (no N+1)."""
    if self._dlp_client is None or not self._gcp_project_id or not texts:
      return None
    try:
      parent = f"projects/{self._gcp_project_id}/locations/global"
      response = self._dlp_client.deidentify_content(
          request={
              "parent": parent,
              "inspect_config": {
                  "info_types": [
                      {"name": "EMAIL_ADDRESS"},
                      {"name": "PHONE_NUMBER"},
                      {"name": "US_SOCIAL_SECURITY_NUMBER"},
                      {"name": "CREDIT_CARD_NUMBER"},
                      {"name": "GCP_API_KEY"},
                  ]
              },
              "deidentify_config": {
                  "info_type_transformations": {
                      "transformations": [
                          {
                              "primitive_transformation": {
                                  "replace_with_info_type_config": {}
                              }
                          }
                      ]
                  }
              },
              "item": {
                  "table": {
                      "headers": [{"name": "text"}],
                      "rows": [
                          {"values": [{"string_value": t}]} for t in texts
                      ],
                  }
              },
          }
      )
      rows = response.item.table.rows if response.item and response.item.table else []
      if len(rows) != len(texts):
        return None
      return [r.values[0].string_value for r in rows]
    except Exception as exc:
      self._record_dlp_error(type(exc).__name__)
      return None

  def redact_text(self, text: str) -> RedactionResult:
    if not text:
      return RedactionResult(text="", redacted_count=0, finding_types=[])

    current = str(text)
    count = 0
    found_types: list[str] = []

    if self._dlp_client is not None:
      batched = self._dlp_deidentify_batch([current])
      if batched and batched[0] != current:
        current = batched[0]
        count += 1
        found_types.append("CLOUD_DLP_DEIDENTIFIED")

    current, rx_count, rx_types = self._scrub_regex(current)
    count += rx_count
    for t in rx_types:
      if t not in found_types:
        found_types.append(t)

    return RedactionResult(
        text=current, redacted_count=count, finding_types=found_types
    )

  def redact_object(self, value: Any, *, use_dlp: bool = True) -> tuple[Any, int, list[str]]:
    """Recursively redacts objects with at most ONE batched Cloud DLP RPC."""
    leaves: list[str] = []
    total = 0
    types: list[str] = []

    def _collect(node: Any) -> Any:
      nonlocal total
      if isinstance(node, str):
        idx = len(leaves)
        leaves.append(node)
        return ("__LEAF__", idx)
      if isinstance(node, list):
        return [_collect(item) for item in node]
      if isinstance(node, dict):
        out_dict: dict[str, Any] = {}
        for k, v in node.items():
          key_lower = str(k).lower()
          if any(
              sensitive in key_lower
              for sensitive in (
                  "api_key",
                  "password",
                  "secret",
                  "access_token",
                  "authorization",
              )
          ):
            if v:
              out_dict[k] = "[REDACTED_CREDENTIAL]"
              total += 1
              if "SENSITIVE_KEY_FIELD" not in types:
                types.append("SENSITIVE_KEY_FIELD")
            else:
              out_dict[k] = ""
          else:
            out_dict[k] = _collect(v)
        return out_dict
      return node

    placeholder_tree = _collect(value)
    processed = list(leaves)
    if leaves and use_dlp and self._dlp_client is not None:
      dlp_out = self._dlp_deidentify_batch(leaves)
      if dlp_out is not None:
        for i, (orig, updated) in enumerate(zip(leaves, dlp_out)):
          if updated != orig:
            processed[i] = updated
            total += 1
            if "CLOUD_DLP_DEIDENTIFIED" not in types:
              types.append("CLOUD_DLP_DEIDENTIFIED")

    for i, text in enumerate(processed):
      scrubbed, cnt, rx_types = self._scrub_regex(text)
      processed[i] = scrubbed
      total += cnt
      for t in rx_types:
        if t not in types:
          types.append(t)

    def _restore(node: Any) -> Any:
      if isinstance(node, tuple) and len(node) == 2 and node[0] == "__LEAF__":
        return processed[node[1]]
      if isinstance(node, list):
        return [_restore(item) for item in node]
      if isinstance(node, dict):
        return {k: _restore(v) for k, v in node.items()}
      return node

    return _restore(placeholder_tree), total, types
