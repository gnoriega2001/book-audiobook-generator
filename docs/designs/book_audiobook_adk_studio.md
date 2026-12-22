# Book & Audiobook ADK Studio — Design & Remediation Doc

**Status:** Remediated Draft (Pre-Stage 8 Review)
**Repository:** `book-audiobook-adk-studio` (public standalone repository)
**Author:** Platform Engineering
**Last Updated:** 2026-12-21
**Reviewers:** Zoom Out (`egm-zoom-out`), Comprehension (`egm-comprehension`), Design Critic (`egm-design`), Structural (`egm-structural`), Style (`egm-style`)

## Overview

Book & Audiobook ADK Studio is a multi-agent web application built on Google Agent Development Kit (ADK) and Google Cloud Platform (GCP). Authenticated authors can brainstorm books, white papers, and technical guides across multiple turns, recall prior conversations and generated books from long-term memory, approve cost-incurring generation or destructive deletion via Human-in-the-Loop (HITL) gates, read manuscripts, play back chapter audio, and inspect logs, traces, and alerts in the Observability tab (Tab 4).

This document separates the **as-built baseline** (9,480 lines across `backend/`, `book_studio_agent/`, `docs/`, `evals/`, `frontend/`, `scripts/`, `terraform/`, and `tests/`) from the **target architecture** applied during remediation.

### Assessment Criteria (Self-Contained)

This repository targets five engineering pillars rather than linking an external rubric:

| Pillar | Verification Target |
| --- | --- |
| Multi-Agent Orchestration | Single ADK `Runner` executing Coordinator -> Brainstormer / Production (+ nested Quality Critic) |
| Context & Long-Term Memory | Persistent per-user sessions, sliding-window compaction, PII-scrubbed background memory extraction |
| Safety & HITL Governance | Verified identity, server-side single-use HITL confirmation consumption, prompt-injection checks, secret/PII redaction |
| Observability & Alerting | Structured JSON logs (`tool_intent` vs. `tool_outcome`), OpenTelemetry traces, Cloud Monitoring metrics and alerts |
| Infrastructure & Evaluation | Single-pass Terraform IaC, immutable container tags, deterministic CI tests, and ADK evaluation scripts |

## As-Built Baseline (Prior to Remediation)

Before this remediation, three disconnected execution paths coexisted:

1. `book_studio_agent/agent.py` constructed an ADK `App` (`book_studio_coordinator` -> `brainstorm_architect_agent`, `production_pipeline_agent` with nested `quality_critic_agent`), `EventsCompactionConfig`, and `BookStudioGovernancePlugin`, but `backend/service.py` never invoked it through ADK `Runner`.
2. Live requests bypassed `adk_app` via a custom single-prompt Vertex REST loop (`book_studio_agent/agent_loop.py`) that concatenated prompts onto `gemini-4-neon`, dropped `usageMetadata` tokens when `max_tool_rounds` exhausted, sent ignored `temperature` values, left `maxOutputTokens=4096` without `thinkingConfig.thinkingLevel`, and hardcoded `location="global"`.
3. Offline previews and `evals/run_evals.py` executed a ~349-line regex router embedded inside the 873-line `backend/service.py`.

Additional baseline defects discovered during review:

- **Auth & HITL bypasses:** `backend/auth.py` trusted unverified `X-Goog-Authenticated-User-Email`, `X-Studio-User`, and `?user=` in `APP_ENV=gcp`; `POST /api/books/{book_id}/produce` accepted client-supplied `human_confirmed=True`; `_sanitize_user_id` collapsed distinct characters to `_` (hash collision risk).
- **Durability & Firestore 1 MiB limit:** Production ran in-process inside a `ThreadPoolExecutor`, stored full prose and spoken scripts inline in `books/{book_id}`, stored all turns in one session document with non-transactional updates, and wrote `book` and `job` completion separately.
- **Cross-user telemetry & DLP amplification:** `get_observability_dashboard()` ignored caller identity and returned all users' telemetry; `enable_cloud_dlp=true` invoked synchronous per-leaf Cloud DLP RPCs; `CREDIT_CARD` regex lacked Luhn validation; synthetic drills paged alert policies; `agent_latency_ms` mixed whole-book builds with interactive turns.
- **Terraform & CI gaps:** Unused empty Secret Manager secret triggered two failed cold-start RPCs; `cloudbuild.yaml` ran bare `python:3.12-slim` without installing dependencies and pushed mutable `:latest` tags; Cloud Run lacked `cloudtasks.googleapis.com`, `firebaserules.googleapis.com`, and `INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER`; `backend/local_server.py` bound `0.0.0.0`.
- **Silent media degradation & voice drift:** Live TTS/image errors fell back silently to placeholder WAV/SVG assets; default voices diverged between `en-US-Journey-F` and `Kore`; audio assembly buffered full WAV payloads in RAM.

## Goals

- Unify live orchestration on **one** execution engine: Google ADK `Runner` executing `adk_app` (retiring `book_studio_agent/agent_loop.py` and isolating scripted fixtures in `backend/offline_demo.py`).
- Enforce verified Identity-Aware Proxy (IAP) JSON Web Token (JWT) authentication and Cloud Run Workload Identity (Application Default Credentials, ADC) in `APP_ENV=gcp`, eliminating spoofable headers and browser-supplied bearer tokens in production.
- Store books, chapter prose, spoken scripts, illustrations, and MP3 audio inside Google Cloud Storage (GCS) under each user's collision-free hashed profile namespace (`users/<u_sha256>/books/<book_id>/...`), keeping Firestore documents compact (<20 KB).
- Execute book generation via idempotent **per-chapter Cloud Tasks** with atomic leases, GCS-streamed temp-file transcoding (`ffmpeg` CBR MP3 at 128 kbps, 24 kHz, mono), and atomic book/job completion.
- Scope Observability (Tab 4) strictly to the authenticated user unless the caller is in `OPERATOR_EMAILS`, batch Cloud DLP calls (opt-in, Luhn-checked regex always active), and filter synthetic drills out of paging alerts.
- Maintain a public repository free of hardcoded secrets, credentials, and internal corporate infrastructure references (enforced by `tests/test_security_and_hygiene.py`).

## Non-Goals

- Integrating internal corporate hosting, reverse proxies, or non-public APIs and models.
- Building a PDF-to-audiobook upload/OCR pipeline in v1 (deferred until size limits, GCS staging, and indirect prompt-injection defenses are designed separately).
- Building a rich-text collaborative document editor.
- Supporting anonymous multi-tenant billing or subscription payments.
- Supporting multi-region active-active failover or migrating legacy WAV objects to MP3 retroactively.

## Critical User Journeys (CUJs)

### CUJ 1: Returning Author Resumes via Multi-Turn Conversation (Tab 1: Conversational Studio)
- **Happy path:** An authenticated author loads the app and receives a summary of prior books, preferences, and pending HITL items from Firestore / Vertex AI Agent Engine Memory Bank. They discuss audience, format, tone, and chapter scope over 3+ turns without premature blueprint creation or cross-topic bleed.
- **Failure path:** If the ADK runtime encounters an upstream Vertex AI error, the UI surfaces a sanitized error containing the `trace_id` (no raw stack traces or secret payloads) and logs `vertex_agent_loop_error`.

### CUJ 2: HITL-Gated Per-Chapter Production & Deletion (Tab 1 & Tab 2: Guided Pipeline)
- **Happy path:** After reviewing the outline, narration style, voice (default `Kore`), and image mode (`auto` = odd chapters illustrated after drafting, `yes` = all chapters, `no` = none), the author requests production. The server forces `human_confirmed=False` on model-initiated calls and direct `POST /api/books/{book_id}/produce` calls, returning a `PENDING` `confirmation_id`. Approval atomically transitions `PENDING -> APPROVED` once and enqueues per-chapter Cloud Tasks.
- **Failure path:** Replay clicks see `Already APPROVED`. If one chapter fails after bounded retries, it transitions to `FAILED` while healthy chapters finish and the book records `PARTIAL_FAILED`. Book deletion follows the same single-use HITL gate and cascades across Firestore (`books`, `jobs`, `confirmations`, `playback_cursors`) plus GCS live and noncurrent object versions.

### CUJ 3: Media Playback (Tab 3: My Library & Player) & Observability (Tab 4)
- **Happy path:** Authors read hydrated chapter manuscripts, stream chapter MP3 audio via GCS V4 Signed URLs (HTTP `307` redirect) or local Byte-Range `206 Partial Content`, and persist bounded playback cursors (`offset_sec` 0..86400, `playback_rate` 0.5..3.0). Non-operators in Tab 4 see only their own logs, traces, and alerts; operators (`OPERATOR_EMAILS`) inspect fleet telemetry, acknowledge alerts, and trigger `synthetic=true` drills.
- **Failure path:** Malformed or out-of-bounds `Range` headers return HTTP `416`. Unauthenticated requests in `APP_ENV=gcp` (with `ALLOW_UNAUTHENTICATED_DEMO=false`) return HTTP `401`.

## Target Architecture

```mermaid
flowchart LR
  User[Browser UI<br/>4 Tabs] -->|HTTPS + IAP JWT| ALB[External ALB + Cloud IAP]
  ALB -->|Internal LB Ingress| Run[Cloud Run Service<br/>FastAPI + ADK Runner]
  Run -->|Workload Identity / ADC| Vertex[Vertex AI<br/>gemini-helium / gemini-4-neon<br/>nano-banana-3 / 3.8-flash-tts]
  Run -->|Sessions / Jobs / HITL| FS[(Firestore Native<br/>Subcollections + Tx)]
  Run -->|Optional Memory Bank| AE[Vertex AI Agent Engine]
  Run -->|Enqueue OIDC Tasks| CT[Cloud Tasks Queue<br/>Per-Chapter Worker]
  CT -->|OIDC POST /internal/tasks/chapter| Worker[Cloud Run Worker Service<br/>IAM-only, no allUsers]
  Worker -->|Write Prose/Images/MP3| GCS[(Cloud Storage<br/>users/u_sha256/books/id/...)]
  Run -->|Tx / Sessions / HITL| FS
  Worker -->|Atomic Chapter Tx| FS
  User -->|307 V4 Signed URL<br/>206 Byte-Range| GCS
  Run -->|Structured JSON + OTel| Obs[Cloud Logging / Trace / Monitoring]
```

### 1. Single Orchestration Path (`book_studio_agent/adk_runner.py`)
- `google-adk` `Runner` executing `adk_app` is the single live orchestration runtime.
- `book_studio_agent/agent_loop.py` is deleted.
- Agent topology (`book_studio_agent/agent.py`):
  - `book_studio_coordinator` (`StudioConfig.model_routes["coordinator"]`, default `gemini-helium`): recalls history/books and routes requests.
  - `brainstorm_architect_agent` (`brainstorm_pro`, default `gemini-4-neon`): ideation, thesis, and outline refinement (`create_book_concept_blueprint`, `refine_chapter_outline`).
  - `production_pipeline_agent` (`production_pro`, default `gemini-4-neon`): cost estimation, HITL-gated production, job status, and deletion; nests `quality_critic_agent` (`fast_utility`, default `gemini-helium`).
- `BookStudioGovernancePlugin` checks all user turns for prompt injection, scrubs PII, strips/forces `human_confirmed=False` on model-initiated HITL tools (`start_book_and_audiobook_production`, `delete_book_from_library`), clears `_tool_start_times` in `on_tool_error_callback`, and triggers async memory consolidation with strong `asyncio.Task` references.
- Zero-install stdlib preview lives solely in `backend/offline_demo.py`, badged `mode="offline_demo"`, and is forbidden when `APP_ENV=gcp`.

### 2. Identity, Auth & Media Boundary (`backend/auth.py`, `backend/fastapi_app.py`)
- `hash_user_id()` computes `u_<sha256(normalized_email)[:24]>` (collision-free across punctuation differences like `+` vs `_`).
- Cloud Run sets `ingress = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"` when `enable_iap_lb_ingress = true` (default).
- `APP_ENV=gcp` verifies `X-Goog-IAP-JWT-Assertion` against `IAP_JWT_AUDIENCE`, ignores `X-Studio-User` and `?user=` unconditionally, and uses Cloud Run Workload Identity (ADC) for Vertex AI (no browser bearer token relay).
- Media downloads return HTTP `307` to short-lived GCS V4 Signed URLs (`SIGNED_URL_TTL_SEC`, default 900s) signed via Workload Identity IAM `signBlob` (`service_account_email` + refreshed `access_token`, backed by self-scoped `roles/iam.serviceAccountTokenCreator`). Signing failures log `signed_url_fallback` and fall back to bounded Range streaming (<=4 MiB chunks, always returning HTTP `206` with `Content-Range` when `len(chunk) < total`, never truncated `200 OK`).

### 3. Per-Chapter Storage & Durable Worker State Machine
- **GCS layout** (mirrored by `LocalFsArtifactStore` locally):
  - `users/<u_sha256>/books/<book_id>/chapters/{idx:02d}_{slug}.md` (chapter prose)
  - `users/<u_sha256>/books/<book_id>/chapters/{idx:02d}_{slug}.txt` (spoken narration script)
  - `users/<u_sha256>/books/<book_id>/images/{idx:02d}_{slug}.{png|jpg|svg}`
  - `users/<u_sha256>/books/<book_id>/audio/{idx:02d}_{slug}.{mp3|wav}`
  - `users/<u_sha256>/books/<book_id>/manuscripts/{book_slug}.md`
- **Firestore layout:**
  - `users/{u_sha256}/books/{book_id}`: metadata, URIs, and 240-char `prose_preview` (no inline full prose/scripts).
  - `users/{u_sha256}/jobs/{job_id}`: aggregate counters and status (`QUEUED`, `RUNNING`, `COMPLETED`, `FAILED`).
  - `users/{u_sha256}/confirmations/{confirmation_id}`: `status` (`PENDING`, `APPROVED`, `REJECTED`), consumed via Firestore transaction.
  - `users/{u_sha256}/sessions/{session_id}/turns/{turn_id}`: turn subcollection (avoids single-doc lost updates and 1 MiB cap).
  - `users/{u_sha256}/memories/{fact_id}` and `playback_cursors/{book_id}`.
- **Chapter state machine:** `PENDING -> LEASED (300s TTL) -> DRAFTED -> ILLUSTRATED -> DONE` (or `FAILED` on final attempt). All chapter lease claims, stage updates, and completion checks run inside Firestore transactions (`mutate_book_atomic` / `mutate_job_atomic`). Cloud Tasks invokes a **dedicated IAM-only Cloud Run worker service** (`${service_name}-worker`, `ingress = "INGRESS_TRAFFIC_ALL"`, no `allUsers`, `roles/run.invoker` granted exclusively to the runtime SA) at `POST /internal/tasks/chapter` via OIDC token (`CLOUD_RUN_SERVICE_URL` injected from the worker resource URI). Dispatch failures raise loudly instead of hanging in `QUEUED`. Non-final retry attempts (`X-CloudTasks-TaskRetryCount + 1 < 4`) release the lease and preserve completed `prose_uri`/`spoken_script_uri` checkpoints instead of re-paying LLM drafting or failing the job prematurely. Duplicate active jobs return the existing job.
- **Audio packaging:** Vertex TTS PCM chunks stream to temp disk files, transcode via `ffmpeg` to CBR MP3 (`24 kHz`, mono, `128 kbps`), upload via `put_artifact_from_file()`, and delete temp files immediately.

### 4. Model Routing & `gemini-4-neon` Contract (`book_studio_agent/media/vertex_clients.py`)
- `gemini-4-neon` requests omit `temperature`/`top_p`/`top_k`, set `thinkingConfig.thinkingLevel` (`LOW` for routing, `MEDIUM` for drafting), raise `maxOutputTokens` to `8192` (configurable via `GEMINI_MAX_OUTPUT_TOKENS`), and respect `GEMINI_API_LOCATION` / `GOOGLE_CLOUD_LOCATION` and `GEMINI_API_VERSION`.
- Multi-turn `contents` are forwarded on both SDK and local REST paths.
- Canonical voice default is `Kore` across schemas, tools, runner, and frontend, with two-way mapping to Cloud TTS voices (`en-US-Journey-*` / `en-US-Studio-*`) and chunked synthesis (no `[:4500]` truncation).

### 5. Runtime Flag & Mode Truth Table

| `APP_ENV` | `ALLOW_UNAUTHENTICATED_DEMO` | `OFFLINE_DEMO` | `google-adk` | `VERTEX_AGENT_ENGINE_ID` | Execution Mode | Auth Behavior |
| --- | --- | --- | --- | --- | --- | --- |
| `gcp` | `false` (default) | `true` | any | any | **Rejected at startup** | `ValueError` |
| `gcp` | `false` (default) | `false` | installed | set | `adk_runner` (`vertex_memory_bank`) | Verified IAP JWT required (`401` otherwise) |
| `gcp` | `false` (default) | `false` | installed | empty | `adk_runner` (`firestore_backed_adk`) | Verified IAP JWT required (`401` otherwise) |
| `gcp` | `true` | `false` | installed | any | `adk_runner` | Fixed `guest_demo_sandbox` (no header spoofing) |
| `local` | any | `false` | installed | any | `adk_runner` (`local_sqlite_backed_adk`) | `X-Studio-User` dev switcher (`127.0.0.1` bind) |
| `local` | any | `true` or absent | missing | any | `offline_demo` (UI-badged scripted) | `X-Studio-User` dev switcher (`127.0.0.1` bind) |

### 6. Observability, Redaction & Terraform
- **PII redaction (`pii_redactor.py`):** Luhn-validated `CREDIT_CARD` regex plus key/token/email/phone/SSN patterns always run. Cloud Data Loss Prevention (DLP) (`enable_cloud_dlp = false` by default) batches message and metadata into one table Remote Procedure Call (RPC) per log record via `redact_object()`; `agent.py` wires `on_dlp_error` with `bypass_dlp=True` and a re-entrancy guard to emit `event_type="dlp_error"` (flushing init-time errors after logger construction).
- **Tracing & Alerting:** `DistributedTracer` keeps an instance-local `TracerProvider` (no global overwrite) and flushes via FastAPI `lifespan` on shutdown. `AlertingEngine` maintains per-user counters and per-user rolling tool-outcome windows, excludes `metadata.synthetic = true` from latency stats and paging alerts, expires latency samples after 15 minutes, tracks `chat_turn` and `tool_outcome` latency matching Cloud Monitoring, and tracks `vertex_agent_loop_error`, `production_failed`, `llm_fallback`, `tts_fallback`, and `dlp_error`.
- **Terraform (`terraform/`):** Enables `cloudtasks.googleapis.com` and `firebaserules.googleapis.com`; deploys deny-all client Firestore rules; removes the unused empty Secret Manager secret (and `google-cloud-secret-manager` from `pyproject.toml`); adds `google-cloud-tasks`, `google-auth[requests]`, and `google-adk[gcp]>=1.31.0`; deploys both the web service (`SERVICE_ROLE=web`, `web_max_instance_count=1` interim default) and Identity and Access Management (IAM)-only `chapter_worker` service (`SERVICE_ROLE=worker`); uses `NOT jsonPayload.metadata.synthetic=true` across both services on all 5 Cloud Logging metrics; deletes noncurrent GCS object versions after 7 days; pins immutable image tags (`$BUILD_ID` / git SHA). Single-field Firestore queries use automatic indexes (no speculative composite indexes).

## Alternatives Considered

| Decision | Option Evaluated | Trade-Offs | Choice |
| --- | --- | --- | --- |
| Orchestration | Dual `adk_app` + `agent_loop.py` | Duplicates prompt logic, bypasses ADK plugins, risks parity drift | **Rejected** |
| Orchestration | Single ADK `Runner` + isolated `offline_demo.py` | Aligns evals/prod on one `App` graph while keeping zero-install preview clearly labeled | **Accepted** |
| Auth (GCP) | Browser-pasted Bearer token + custom media cookies | Collides with Cloud Run IAM `Authorization`, creates token-relay risk | **Rejected** |
| Auth (GCP) | Verified IAP JWT + ALB ingress + Workload Identity + V4 Signed URLs | Zero user token handling, cryptographic perimeter, native Range streaming | **Accepted** |
| Async Worker | Cloud Pub/Sub Worker | Extra push subscription/DLQ wiring, no native per-task HTTP rate limit | **Rejected** |
| Async Worker | Cloud Run Jobs (1-hour container) | Good only if a single chapter exceeds 10 min; slower cold start, heavier lease reaper | **Rejected** (fallback option) |
| Async Worker | Per-chapter Cloud Tasks (OIDC HTTP) | Native retries, backoff, rate limits, checkpoints, reuses Cloud Run timeout | **Accepted** |
| Memory | Custom regex manager only | Duplicates ADK session/memory abstractions | **Rejected** |
| Memory | ADK `VertexAi*Service` (optional) + Firestore subcollections | Persists across restarts without requiring Agent Engine up front | **Accepted** |
| Audio Output | Concatenated WAV in RAM | High memory usage (OOM risk on `2Gi`), larger downloads | **Rejected** |
| Audio Output | Temp-file streamed `ffmpeg` CBR MP3 (128 kbps, 24 kHz mono) | Small RAM footprint, fast seekable Range playback | **Accepted** |

## Risks & Mitigations

| Risk | Trigger / Ceiling | Blast Radius | Mitigation |
| --- | --- | --- | --- |
| ADK `InMemorySessionService` state loss when `VERTEX_AGENT_ENGINE_ID` unset | Cloud Run scale-to-zero or >1 replica | In-turn ADK event memory resets | `MemoryAndCompactionManager` mirrors turns/memories in Firestore subcollections; provision `VERTEX_AGENT_ENGINE_ID` or implement a full Firestore `BaseSessionService` ABC for multi-instance production |
| Firestore 1 MiB document size limit | Long sessions or 12-chapter prose | Write crashes after paid LLM/TTS calls | Chapter prose/scripts live in GCS (`prose_uri`/`spoken_script_uri`); turns live in `sessions/{id}/turns` subcollection |
| `gemini-4-neon` thinking-token starvation / regional 403/404 | Default `HIGH` thinking at 4096 tokens | Truncated chapters or 404 in unsupported regions | Explicit `thinkingConfig.thinkingLevel`, `maxOutputTokens=8192`, configurable `GEMINI_API_LOCATION` |
| Cloud DLP latency/cost spike | High chat volume with `enable_cloud_dlp=true` | Added latency/quota burn | Opt-in flag (`false` default); batched single-RPC table de-identification + Luhn-checked local regex always active |
| Single-instance in-memory observability tab | `max_instance_count=5` on Cloud Run | Tab 4 shows 1 instance's ring buffers | Cloud Logging, Cloud Trace, and Cloud Monitoring are authoritative in `APP_ENV=gcp` |
| Unauthenticated / cross-user exposure | Direct `.run.app` access or bad operator RBAC | Spoofed identity or leaked titles | `INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER`, verified IAP JWT, hashed `user_id`, user-scoped Tab 4 |
| Cost runaway / duplicate clicks | Repeated `POST /produce` or oversized chats | Excess Vertex AI / TTS spend | `find_active_job_for_book` idempotency guard, single-use `PENDING` confirmation transaction, `max_chat_message_chars=8000` |
| Unset `alert_notification_email` | `notification_channels=[]` | Alerts fire without paging | Document in `terraform/README.md`; set email channel in `terraform.tfvars` |

## Non-Functional Requirements

- **Security:** Zero hardcoded secrets or internal references; verified IAP JWT in `APP_ENV=gcp`; single-use transactional HITL confirmations; collision-free hashed `user_id` namespaces; sanitized HTTP 500/chat error messages; `127.0.0.1` default bind locally.
- **Reliability:** Per-chapter Cloud Tasks survive web container restarts and scale-to-zero (`max_attempts=4`); local SQLite startup sweep marks orphaned `RUNNING`/`QUEUED` rows `FAILED`; malformed Range headers return HTTP `416`; atomic job+book completion writes.
- **Performance & Scale:** Target interactive HTTP latency `<15 s` P95 (excluding batch chapter tasks, which have a `300s` per-chapter Cloud Run timeout); proxy Range chunks capped at 4 MiB; temp-file audio transcoding keeps container RSS under `2Gi`.
- **Observability:** Structured JSON logs carry `trace_id`, `span_id`, `user_id`, `agent_name`, `model_name`, `mode` (`adk_runner`|`offline_demo`), `memory_backend`, `tool_intent`/`tool_outcome`, provider-reported `usageMetadata` tokens (`null` when unavailable, never `0`), and `latency_ms`. `BatchSpanProcessor` flushes during FastAPI shutdown.
- **Model Routing:** Configured centrally in `StudioConfig.model_routes` (`coordinator`/`fast_utility` -> `gemini-helium`, `brainstorm_pro`/`production_pro` -> `gemini-4-neon`, `image_gen` -> `gemini-nano-banana-3`, `tts_engine` -> `gemini-3.8-flash-tts`).

## Implementation Status & Remaining Plan

### Phase 1: Security, Storage & Model Contract Fixes (Applied)
1. Hardened `backend/auth.py` with IAP JWT verification, truncated 96-bit SHA-256 `user_id` hashing (eliminating punctuation-collapse collisions), an `is_operator` flag, lowercased `app_env` normalization, and removal of unverified header/query fallbacks (`X-Goog-Authenticated-User-Email`, `X-Studio-User`, `?user=`) in `APP_ENV=gcp`.
2. Updated `book_studio_agent/config.py` and `book_studio_agent/schemas.py` with runtime flag validation (empty `IAP_JWT_AUDIENCE` warns at startup in `BookStudioService`), `SERVICE_ROLE` (`web`, `worker`, `all`), `Kore` canonical voice default, two-way Cloud Text-to-Speech (TTS) voice mapping, and `gemini-4-neon` thinking-level, location, and max-output-token settings.
3. Hardened `book_studio_agent/storage/{interfaces,gcp_stores,local_stores}.py` with turn subcollections, Firestore `FieldFilter` queries, transactional confirmation claiming, transactional `mutate_book_atomic`/`mutate_job_atomic` helpers, cascade deletes (including noncurrent GCS object versions), `put_artifact_from_file()`, `get_text_artifact()`, GCS v4 signed URLs via Workload Identity IAM `signBlob`, and 0-byte / out-of-range HTTP `416` bounds validation.

### Phase 2: Single ADK Orchestration & Per-Chapter Worker (Applied)
4. Deleted `book_studio_agent/agent_loop.py` and added `book_studio_agent/adk_runner.py` to run `adk_app` via ADK `Runner`, injecting `{temp:resume_summary}` (referenced in `COORDINATOR_CONSTITUTION`) and `temp:last_user_message` state and logging `usageMetadata` tokens in a `finally` block.
5. Extracted `backend/offline_demo.py` from `backend/service.py`; updated `BookStudioService` with non-blocking `chat_turn_async()` for FastAPI, ignored client `human_confirmed` on `POST /api/books/{book_id}/produce`, chat-payload and playback-cursor bounds, lazy chapter prose/script hydration, user-scoped Tab 4 Observability, and worker-only OIDC-verified `execute_task_chapter()` for `POST /internal/tasks/chapter`.
6. Updated `book_studio_agent/media/vertex_clients.py` (omitting `temperature` on `gemini-4-neon`, explicit `thinkingConfig`, multi-turn Vertex AI Software Development Kit (SDK) `contents`, fail-fast errors on live TTS/image failures with no placeholder fallback, temp-file WAV-to-MP3 transcoding, and chunked Cloud TTS) and `book_studio_agent/media/pipeline_runner.py` (Cloud Tasks dispatch, `generate_text=False` respect, retry-safe chapter leases and checkpoints, and GCS prose/script URIs).
7. Updated `book_studio_agent/plugins/{governance_plugin,memory_manager}.py` (stripping `human_confirmed` on model-initiated tool calls, matched fallback deque keys for `on_tool_error_callback`, prompt-injection checks across all user turns, and retained `asyncio.Task` references), `backend/fastapi_app.py` (async chat, trace flush on `lifespan` shutdown, `SERVICE_ROLE=worker` gating for `POST /internal/tasks/chapter`, HTTP `401`, `403`, `416`, and sanitized `500` responses), `backend/local_server.py` (`127.0.0.1` bind), and `frontend/app.js` (suppressing dev headers when `APP_ENV=gcp` and matching local user selector options by `display_name`).

### Phase 3: Observability, Terraform & Continuous Integration (CI) Hardening (Applied)
8. Updated `book_studio_agent/observability/{pii_redactor,logging_setup,tracing,alerting}.py` (Luhn-checked `CREDIT_CARD` regex, opt-in single batched Cloud DLP table RPC per log record, recursion-safe `on_dlp_error` emitting `dlp_error` with `bypass_dlp=True`, instance-local `TracerProvider` with `shutdown()`, per-user alert counters and rolling error-rate windows, synthetic drill exclusion from latency stats, and a 15-minute expiring P95 window tracking `chat_turn` and `tool_outcome`).
9. Updated `terraform/{main,cloud_run,observability,outputs,variables,versions}.tf`, `terraform/terraform.tfvars.example`, `terraform/README.md`, `pyproject.toml`, `README.md`, `.env.example`, and `evals/README.md` (`google-adk[gcp]>=1.31.0`, `google-cloud-tasks`, `google-auth[requests]`, Cloud Tasks queue, IAM-only `chapter_worker` Cloud Run service populating `CLOUD_RUN_SERVICE_URL`, `SERVICE_ROLE` separation, `web_max_instance_count=1` interim default, `GEMINI_API_LOCATION` vars, enabled `firebaserules.googleapis.com` with deny-all client Firestore rules, removed empty Secret Manager secret and dependency, `NOT jsonPayload.metadata.synthetic=true` across both services on all 5 Cloud Logging metrics, and 7-day lifecycle deletion of noncurrent GCS object versions).
10. Updated `cloudbuild.yaml` (`.[dev]` install and immutable `$BUILD_ID` tags), `evals/run_evals.py` (`adk_mock_runner` mode when `google-adk` is installed and explicit `--offline-demo` flag), `scripts/run_local.sh` (`127.0.0.1` bind), `scripts/deploy.sh` (immutable tags, conditional `-var-file=terraform.tfvars`, fail-fast `terraform import`, prints worker/queue outputs), and `tests/`.

### Phase 4: Follow-Up Implementation & Live GCP Verification (Pending: sandbox project)
11. Before raising `web_max_instance_count > 1` (or relying on ADK cross-request state across scale-to-zero) without `VERTEX_AGENT_ENGINE_ID`, adopt upstream `google.adk.integrations.firestore.FirestoreSessionService` and `FirestoreMemoryService` (bundled in `google-adk>=1.31.0`) rather than building custom adapters, and reconcile their collection layout (`adk-session/...`) with `users/{u_sha256}/sessions/...`.
12. Provision an external Application Load Balancer (ALB) and Cloud IAP backend service (enable `compute.googleapis.com` and `iap.googleapis.com`, grant `roles/run.invoker` to the IAP service agent in `authorized_invokers`), configure a remote GCS state bucket via `terraform init -backend-config=...` (keep project bucket names out of tracked `terraform/versions.tf`), populate `iap_jwt_audience`, `operator_emails`, and `alert_notification_email` in `terraform.tfvars` (two-step apply: create LB/IAP -> write `iap_jwt_audience` -> re-apply), run `terraform validate` and `terraform apply`, and verify:
    - Unauthenticated web requests return HTTP `401`; non-operator alert ack returns HTTP `403`.
    - Direct web `POST /internal/tasks/chapter` returns HTTP `404` (`SERVICE_ROLE=web`).
    - HITL approval enqueues Cloud Tasks onto `chapter_worker`, produces MP3 audio, and redirects `307` to a GCS v4 signed URL (or `206` fallback).
    - Book deletion cascades Firestore docs and GCS live + noncurrent versions.
    - Alerts fire from both web and worker services (and confirm the email notification channel).
    - Update `evals/golden_dataset.evalset.json` expectations from scripted stubs to semantic assertions before gating live `adk eval book_studio_agent evals/golden_dataset.evalset.json --config_file_path=evals/test_config.json`.
13. Update `README.md`, `terraform/README.md`, and `evals/README.md` with the final ALB/IAP commands and live `adk eval` results after sandbox verification, then re-run `python3 -m unittest discover -s tests -v`.
