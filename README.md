# Book & Audiobook ADK Studio

A conversational multi-agent web application built with **Google Agent Development Kit (ADK)**, **Vertex AI**, **Cloud Firestore**, **Google Cloud Storage (GCS)**, **OpenTelemetry**, and **Terraform**.

Logged-in authors can brainstorm books, white papers, and technical guides conversationally, pick up exactly where their previous session left off via long-term memory, approve high-stakes production steps via **Human-in-the-Loop (HITL)** confirmation hooks, listen to generated audiobooks in the browser with resume-position tracking, and inspect live structured JSON logs, distributed traces, PII redaction events, and operational alerts in a dedicated **Observability, Traces & Alerts** tab.

---

## Architecture Overview

```mermaid
flowchart TB
  subgraph Client["Web Studio SPA (4 Tabs)"]
    T1["1. Conversational Studio<br/>(ADK Chat + Memory Sidebar + HITL Cards)"]
    T2["2. Guided Pipeline<br/>(Stage Blueprints & Production)"]
    T3["3. My Library & Player<br/>(Range Audio + Illustrations + Critic)"]
    T4["4. Observability, Traces & Alerts<br/>(Structured Logs + OTel Waterfall + Alerts)"]
  end

  subgraph CloudRun["Cloud Run v2 (FastAPI + Google ADK App)"]
    Auth["User Identity<br/>(Cloud IAP / Dev Switcher)"]
    Plugin["BookStudioGovernancePlugin (ADK BasePlugin)<br/>Guardrails · PII Redaction · Intent vs Outcome · OTel"]
    Compaction["ADK EventsCompactionConfig<br/>+ Sliding-Window Summarizer"]
    Coord["Root Coordinator Agent<br/>(gemini-helium)"]
    Brain["Brainstorm Architect Agent<br/>(gemini-4-neon)"]
    Prod["Production Pipeline Agent<br/>(gemini-4-neon + HITL Gates)"]
    Critic["Quality Critic Sub-Agent<br/>(gemini-helium)"]
  end

  subgraph GCP["Google Cloud Platform (Provisioned via Terraform)"]
    FS["Cloud Firestore<br/>(Sessions, Long-Term Memory, Books, Jobs, HITL)"]
    GCS["Google Cloud Storage<br/>(Manuscripts, Illustrations, MP3 Audio Clips)"]
    VAI["Vertex AI & Cloud TTS<br/>(Gemini 4 Neon, Helium, Nano Banana 3, Cloud TTS, Memory Bank)"]
    SM["Cloud Tasks Queue<br/>(Per-Chapter Async Worker)"]
    DLP["Cloud DLP<br/>(Optional Batched PII Scrubbing)"]
    OBS["Cloud Logging + Cloud Trace + Cloud Monitoring<br/>(Log-Based Metrics, Alert Policies & Dashboard)"]
  end

  Client --> Auth --> Plugin
  Plugin --> Compaction --> Coord
  Coord --> Brain
  Coord --> Prod --> Critic
  Brain --> FS
  Prod --> FS
  Prod --> GCS
  Brain --> VAI
  Prod --> VAI
  CloudRun --> SM
  Plugin --> DLP
  Plugin --> OBS
```

---

## AgentOps Implementation Map

Every core AgentOps dimension is implemented directly in code and verified by automated tests:

| Category | Capability | Implementation |
| --- | --- | --- |
| **1. Tool & Interface Design** | Comprehensive Tool Docstrings | `book_studio_agent/tools/brainstorm_tools.py`, `book_studio_agent/tools/production_tools.py` |
| | Descriptive Naming | `recall_user_history_and_books`, `create_book_concept_blueprint`, `refine_chapter_outline`, `estimate_book_production_cost`, `start_book_and_audiobook_production`, `check_production_job_status`, `delete_book_from_library` |
| | Explicit JSON Schemas | Strict Pydantic v2 input/output models (`extra="forbid"`) + stdlib validation fallback in `book_studio_agent/schemas.py` |
| | Guided Error Handling | `error_response()` returns structured `{status, error_code, message, recovery_guidance}` so the LLM self-corrects instead of crashing |
| **2. Context & Memory** | Constitutional System Instructions | Role constitutions in `book_studio_agent/prompts.py` |
| | History Compaction | ADK `EventsCompactionConfig` (`book_studio_agent/agent.py`) + token/turn sliding-window summarizer (`book_studio_agent/plugins/memory_manager.py`) |
| | Persistent Session State | Cloud Firestore (`book_studio_agent/storage/gcp_stores.py`), `VertexAiSessionService` / `VertexAiMemoryBankService` factory, and SQLite local mirror (`local_stores.py`) |
| | Async Memory Operations | Non-blocking `schedule_async_memory_consolidation()` / `consolidate_memory_async()` triggered in ADK `after_agent_callback` |
| **3. Orchestration & Logic** | Multi-Agent ADK Patterns | Coordinator (`coordinator_agent.py`) delegating to `brainstorm_architect_agent` (`brainstorm_agent.py`), `production_pipeline_agent` (`production_agent.py`), and `quality_critic_agent`, plus `SequentialAgent` factory |
| | Strategic Model Routing | `gemini-helium` for routing/compaction/critic/adaptation; `gemini-4-neon` for ideation/drafting; `gemini-nano-banana-3` for illustrations; Cloud TTS for MP3 audio (`book_studio_agent/config.py`) |
| | Guardrails & Policy Plugins | `BookStudioGovernancePlugin(BasePlugin)` (`governance_plugin.py`) blocking prompt injection, secret exfiltration, HITL bypass, and cross-user access + chapter self-eval critic (`evaluate_chapter_quality`) |
| | Human-in-the-Loop Hooks | `ToolContext.request_confirmation(...)` + persisted confirmation state machine + UI Approve/Reject cards gating `start_book_and_audiobook_production` and `delete_book_from_library` |
| **4. Observability & Tracing** | Structured JSON Logging | Cloud Logging–compatible JSON emitter (`observability/logging_setup.py`) — zero bare `print()` calls |
| | Intent vs. Outcome Capture | `before_tool_callback` logs `tool_intent`; `after_tool_callback` logs `tool_outcome` with latency and status |
| | Distributed Tracing | OpenTelemetry (`observability/tracing.py`) with `CloudTraceSpanExporter` on GCP and live UI span waterfall |
| | PII Redaction | Google Cloud DLP + deterministic regex scrubber (`observability/pii_redactor.py`) active on both logs and long-term memory |
| **5. Infrastructure & CI/CD** | Automated Evaluation Suites | Golden dataset `evals/golden_dataset.evalset.json`, `evals/test_config.json`, `evals/run_evals.py`, `tests/`, and `.github/workflows/ci.yml` |
| | Infrastructure as Code | Modular Terraform in `terraform/` (GCS, Firestore + Firebase Rules, Artifact Registry, Cloud Tasks, Cloud Run v2 web + IAM-only worker, IAM, Cloud Logging metrics, Cloud Monitoring alerts & dashboard) |
| | Secure Credential Handling | Workload Identity / ADC (no static API keys or empty Secret Manager containers); zero hardcoded secrets enforced by `tests/test_security_and_hygiene.py` |

---

## Repository Layout

```text
book-audiobook-adk-studio/
├── book_studio_agent/      # Standard ADK package (root_agent, app, sub-agents, tools, plugins, observability, GCP stores)
├── backend/                # Cloud Run FastAPI app + zero-dependency local dev server + user identity resolver
├── frontend/               # 4-tab Web UI (Conversational Studio, Guided Pipeline, Library/Player, Observability & Alerts)
├── terraform/              # GCP IaC (APIs, Artifact Registry, GCS, Firestore, Rules, Cloud Tasks, Web + Worker Cloud Run, Monitoring)
├── evals/                  # Golden EvalSet JSON, thresholds, and executable regression runner
├── tests/                  # Security/secret scanner, PII/observability, tools/HITL, memory/compaction, and E2E tests
├── scripts/                # Local runner (`run_local.sh`) and one-command GCP deployment (`deploy.sh`)
├── Dockerfile              # Non-root production container with ffmpeg + uvicorn
├── cloudbuild.yaml         # Cloud Build CI/CD pipeline
└── .github/workflows/ci.yml# GitHub Actions CI (security scan, unit tests, golden evals, JS check, terraform fmt/validate)
```

---

## Quick Start (Local Development)

### Option A: Zero-Dependency Local Run (Instant Preview)
Runs immediately on Python 3.11+ without needing GCP credentials or external packages:

```bash
chmod +x scripts/run_local.sh
./scripts/run_local.sh
```

Open `http://localhost:8081` in your browser:
1. Switch between users (`demo_author`, `alice_writer`, `bob_architect`) in the top bar to test **per-user session resume and memory isolation**.
2. Chat with the **Book Studio Coordinator** to brainstorm a book, test prompt-injection guardrails, and trigger **Human-in-the-Loop approval** before production.
3. Open **Tab 3 (My Library & Player)** to view illustrations, read chapters, inspect quality critic scores, and play audio with resume-position saving.
4. Open **Tab 4 (Observability, Traces & Alerts)** to inspect structured JSON Intent/Outcome logs, expand OpenTelemetry trace waterfalls, run PII/Guardrail/Latency drills, and acknowledge alerts.

### Option B: Full Google ADK CLI & Vertex AI Local Environment

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
# Edit .env with your own sandbox GOOGLE_CLOUD_PROJECT (never commit .env)
gcloud auth application-default login

# Run interactive ADK developer web UI
adk web .

# Or run the ADK CLI directly
adk run book_studio_agent

# Or run the full FastAPI Studio web app
uvicorn backend.fastapi_app:app --reload --port 8081
```

---

## Testing & Automated Evaluations

```bash
# 1. Run full unit, integration, and security/secret-hygiene test suite
python3 -m unittest discover -s tests -v

# 2. Run golden dataset evaluation suite
python3 evals/run_evals.py

# 3. Validate frontend JavaScript syntax
node --check frontend/app.js

# 4. Run live ADK evaluator (when google-adk + Vertex AI ADC are configured)
adk eval book_studio_agent evals/golden_dataset.evalset.json --config_file_path=evals/test_config.json
```

---

## Deploying to Google Cloud with Terraform

See [terraform/README.md](terraform/README.md) for the full resource and IAM matrix.

From **Google Cloud Shell** or an authenticated workstation with `gcloud` and `terraform` (`>= 1.6`):

```bash
gcloud auth login
gcloud auth application-default login

./scripts/deploy.sh <YOUR_GCP_SANDBOX_PROJECT_ID> us-central1
```

This script:
1. Runs all unit tests, secret-leak hygiene checks, and golden evaluations.
2. Bootstraps required GCP APIs and Artifact Registry via Terraform.
3. Builds and pushes the container via **Cloud Build** (`cloudbuild.yaml`).
4. Applies the full **Terraform** stack (GCS artifacts bucket, Firestore Native DB, deny-all Firebase Rules, Cloud Tasks queue, least-privilege runtime SA, Cloud Run v2 web service + IAM-only worker service, Cloud Logging metrics covering both services, Cloud Monitoring alert policies, and AgentOps Dashboard).
5. Prints web URL, worker URL, and Cloud Tasks queue outputs.

---

## Security & Privacy Practices

- **No Hardcoded Secrets:** `.gitignore` blocks `.env`, `*.tfvars`, `*.tfstate*`, `*.key`, and `*credentials*.json`. On GCP, workloads authenticate via Workload Identity / ADC (dedicated `book-studio-adk-sa`) with verified Cloud IAP JWTs on the web service and OIDC IAM on the Cloud Tasks worker.
- **Automated Secret & Hygiene Gate:** `tests/test_security_and_hygiene.py` runs in CI and fails the build if any API key, OAuth token, private key material, or bare `print()` statement appears in the repository.
- **Defense-in-Depth PII Scrubbing:** `PiiRedactor` scrubs emails, SSNs, phone numbers, credit cards, API keys, and Bearer tokens via Cloud DLP + regex **before** writing logs or consolidating long-term memories.
- **Per-User Isolation:** Every Firestore document, session history, long-term memory fact, and GCS object prefix (`users/{user_id}/books/{book_id}/...`) is strictly partitioned by the authenticated `user_id`.
