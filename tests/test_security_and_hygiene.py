"""Automated security, secret-leak, and public-repo hygiene scanner tests."""

from __future__ import annotations

from pathlib import Path
import re
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent

# High-confidence secret and internal-leak patterns that must NEVER exist in this public repo.
FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GCP API Key", re.compile(r"AIza[0-9A-Za-z\-_]{30,}")),
    ("OAuth Access Token", re.compile(r"ya29\.[0-9A-Za-z\-_]{20,}")),
    ("Private Key Material", re.compile(r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----")),
    ("GitHub Token", re.compile(r"gh[po]_[A-Za-z0-9]{25,}")),
    ("Internal Corp URL", re.compile(r"corp\.google\.com|uberproxy|corp\s+run|google3/|srcfs", re.I)),
    ("Internal Prototype Leakage", re.compile(r"bnoriega|corpagent-|c\.googlers\.com", re.I)),
]

TEXT_EXTENSIONS = {
    ".py", ".js", ".html", ".css", ".tf", ".md", ".yaml", ".yml", ".json", ".toml", ".sh", ".example"
}


class TestSecurityAndPublicHygiene(unittest.TestCase):

  def test_no_secrets_or_internal_references_anywhere_in_repo(self) -> None:
    violations: list[str] = []
    for path in REPO_ROOT.rglob("*"):
      if not path.is_file():
        continue
      if (
          ".git" in path.parts
          or "__pycache__" in path.parts
          or ".venv" in path.parts
          or "venv" in path.parts
          or ".terraform" in path.parts
          or any(part.endswith(".egg-info") for part in path.parts)
      ):
        continue
      if path.name in ("test_security_and_hygiene.py", "terraform.tfvars", ".env"):
        continue
      if path.suffix not in TEXT_EXTENSIONS and path.name not in ("Dockerfile", ".gitignore"):
        continue
      content = path.read_text(encoding="utf-8", errors="ignore")
      for label, pattern in FORBIDDEN_PATTERNS:
        if pattern.search(content):
          violations.append(f"{label} detected in {path.relative_to(REPO_ROOT)}")
    self.assertEqual(violations, [], f"Security/hygiene violations found: {violations}")

  def test_gitignore_blocks_sensitive_files(self) -> None:
    gi_path = REPO_ROOT / ".gitignore"
    if not gi_path.exists():
      self.skipTest(".gitignore omitted from Cloud Build upload archive")
    gi = gi_path.read_text(encoding="utf-8")
    for required in (".env", "*.tfvars", "*.tfstate", "*.key", "*credentials*.json"):
      self.assertIn(required, gi, f".gitignore must ignore {required}")

  def test_no_bare_print_in_runtime_packages(self) -> None:
    bare_prints: list[str] = []
    for pkg in ("book_studio_agent", "backend"):
      for path in (REPO_ROOT / pkg).rglob("*.py"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
          if re.match(r"^\s*print\s*\(", line):
            bare_prints.append(f"{path.relative_to(REPO_ROOT)}:{lineno}")
    self.assertEqual(
        bare_prints,
        [],
        f"Use StructuredTelemetryLogger instead of bare print(): {bare_prints}",
    )


if __name__ == "__main__":
  unittest.main()
