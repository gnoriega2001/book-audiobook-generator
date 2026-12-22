"""Identity resolution for Cloud IAP (GCP) and local development.

In ``APP_ENV=gcp``, ``X-Studio-User`` headers and ``?user=`` query parameters
are never trusted to select a user identity. When ``ALLOW_UNAUTHENTICATED_DEMO``
is false (the default), callers must present a cryptographically verified
``X-Goog-IAP-JWT-Assertion`` header.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import re
from typing import Callable, Mapping


@dataclass(frozen=True)
class AuthenticatedUser:
  user_id: str
  display_name: str
  auth_source: str  # "iap" | "local_dev" | "guest_demo"
  is_operator: bool = False


IapVerifier = Callable[[str, str], dict[str, object]]


def hash_user_id(raw: str) -> str:
  """Returns a collision-free, path-safe namespace ID for a raw user identity."""
  normalized = str(raw or "").strip().lower()
  if not normalized:
    normalized = "demo_author"
  # Preserve already-hashed identifiers to keep idempotency across layers.
  if re.fullmatch(r"u_[0-9a-f]{24}", normalized):
    return normalized
  digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
  return f"u_{digest}"


def _display_from_email(raw_email: str) -> str:
  cleaned = raw_email.strip()
  if ":" in cleaned:
    cleaned = cleaned.split(":", 1)[1].strip()
  return cleaned.split("@", 1)[0][:48] or "author"


def _default_iap_verifier(assertion: str, audience: str) -> dict[str, object]:
  """Verifies a Google Cloud IAP JWT assertion using google-auth."""
  if not audience:
    raise PermissionError("IAP_JWT_AUDIENCE must be configured to verify IAP assertions.")
  from google.auth.transport import requests as google_requests  # type: ignore[import-not-found]
  from google.oauth2 import id_token  # type: ignore[import-not-found]

  claims = id_token.verify_token(
      assertion,
      google_requests.Request(),
      audience=audience,
      certs_url="https://www.gstatic.com/iap/verify/public_key",
  )
  return dict(claims)


def _operator_set(explicit: tuple[str, ...] | None) -> set[str]:
  if explicit is not None:
    return {e.strip().lower() for e in explicit if e.strip()}
  raw = os.getenv("OPERATOR_EMAILS", "")
  return {e.strip().lower() for e in raw.split(",") if e.strip()}


def resolve_authenticated_user(
    headers: Mapping[str, str],
    *,
    app_env: str = "local",
    allow_unauthenticated_demo: bool = False,
    iap_jwt_audience: str = "",
    operator_emails: tuple[str, ...] | None = None,
    iap_verifier: IapVerifier | None = None,
) -> AuthenticatedUser:
  """Resolves the authenticated user strictly from verified IAP JWTs on GCP.

  Raises:
    PermissionError: In ``APP_ENV=gcp`` when ``allow_unauthenticated_demo`` is
      false and no valid ``X-Goog-IAP-JWT-Assertion`` header is present.
  """
  norm = {k.lower(): v for k, v in headers.items()}
  operators = _operator_set(operator_emails)

  # 1. Google Cloud IAP cryptographic JWT verification (never trust bare email header).
  iap_jwt = norm.get("x-goog-iap-jwt-assertion", "").strip()
  if iap_jwt:
    verifier = iap_verifier or _default_iap_verifier
    try:
      claims = verifier(iap_jwt, iap_jwt_audience)
    except Exception as exc:
      raise PermissionError(f"Invalid IAP JWT assertion: {exc}") from exc
    email = str(claims.get("email") or claims.get("sub") or "").strip().lower()
    if not email:
      raise PermissionError("Verified IAP JWT assertion did not contain an email or subject.")
    return AuthenticatedUser(
        user_id=hash_user_id(email),
        display_name=_display_from_email(email),
        auth_source="iap",
        is_operator=email in operators,
    )

  # 2. Local development switcher (strictly disabled in APP_ENV=gcp).
  if app_env.strip().lower() != "gcp":
    dev_user = norm.get("x-studio-user", "").strip() or "demo_author"
    return AuthenticatedUser(
        user_id=hash_user_id(dev_user),
        display_name=dev_user[:48],
        auth_source="local_dev",
        is_operator=True,
    )

  # 3. GCP explicit sandbox demo mode: never accept client X-Studio-User impersonation.
  if allow_unauthenticated_demo:
    return AuthenticatedUser(
        user_id=hash_user_id("guest_demo_sandbox"),
        display_name="Guest Demo",
        auth_source="guest_demo",
        is_operator=False,
    )

  raise PermissionError(
      "Authentication required: missing verified X-Goog-IAP-JWT-Assertion header."
  )
