# Terraform Infrastructure for Book & Audiobook ADK Studio

This Terraform configuration provisions the Google Cloud Platform stack for Book & Audiobook ADK Studio using Workload Identity / Application Default Credentials (no static API keys or empty Secret Manager containers).

## Provisioned GCP Resources

| File | Resources | Purpose |
| --- | --- | --- |
| `versions.tf` | Providers `google`, `google-beta` (`~> 6.0`) | Terraform >= 1.6 provider pinning (includes commented GCS backend template) |
| `main.tf` | Project APIs, Artifact Registry, GCS Bucket, Firestore Native DB, Firebase Rules (deny-all client access), Cloud Tasks Queue, Runtime SA & IAM, Cloud Build IAM | User-scoped storage, per-chapter async queue, and least-privilege IAM |
| `cloud_run.tf` | Cloud Run v2 Web Service + IAM-only Chapter Worker Service + Invoker IAM | Serves FastAPI + ADK Runner behind optional Internal LB/IAP ingress and runs Cloud Tasks chapter workers privately |
| `observability.tf` | 5 Cloud Logging log-based metrics, 4 Cloud Monitoring Alert Policies, Notification Channel, AgentOps Dashboard | Alerts on tool errors, runtime/LLM/TTS/DLP errors, non-synthetic guardrail blocks, and interactive P95 latency SLA |
| `outputs.tf` | Web URL, Worker URL, GCS bucket, Firestore DB, Cloud Tasks queue, SA email, Dashboard ID | Integration outputs for CI/CD and verification |

## Least-Privilege IAM Matrix

The dedicated runtime service account (`book-studio-adk-sa`) receives:

- `roles/aiplatform.user` — Vertex AI Gemini, Nano Banana 3, TTS, and optional Agent Engine Memory Bank calls
- `roles/cloudtasks.enqueuer` — Enqueue per-chapter tasks into `${service_name}-chapters`
- `roles/datastore.user` — Firestore reads/writes for metadata, session subcollections, memories, jobs, and HITL approvals
- `roles/storage.objectAdmin` — **Scoped exclusively** to the studio's GCS artifacts bucket
- `roles/iam.serviceAccountTokenCreator` (self-scoped) — GCS V4 Signed URL signing via IAM `signBlob`
- `roles/iam.serviceAccountUser` (self-scoped) — Minting Cloud Tasks OIDC tokens targeting the worker service
- `roles/dlp.user` — Optional batched Cloud DLP inspection (`enable_cloud_dlp = false` by default)
- `roles/cloudtrace.agent`, `roles/logging.logWriter`, `roles/monitoring.metricWriter` — Distributed tracing, structured logs, and metrics

## Deployment Steps

1. Authenticate in Cloud Shell or your local workstation:
   ```bash
   gcloud auth login
   gcloud auth application-default login
   ```
2. Copy and edit `terraform.tfvars` (never commit it):
   ```bash
   cp terraform/terraform.tfvars.example terraform/terraform.tfvars
   ```
   Configure `iap_jwt_audience`, `operator_emails`, and `alert_notification_email` before production use. Note: Terraform does not create the External ALB / Cloud IAP backend service; provision that separately when `enable_iap_lb_ingress = true`.
3. Run the deploy script from the repository root:
   ```bash
   ./scripts/deploy.sh <YOUR_GCP_SANDBOX_PROJECT_ID> us-central1
   ```
4. Tear down sandbox resources when finished:
   ```bash
   cd terraform && terraform destroy -var-file=terraform.tfvars
   ```
