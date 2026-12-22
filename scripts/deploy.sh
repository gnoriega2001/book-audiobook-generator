#!/usr/bin/env bash
# Deployment script pinning immutable image tags (run from Cloud Shell or authenticated workstation).
# Never hardcodes credentials, API keys, or project IDs.

set -euo pipefail

PROJECT_ID="${1:-${GOOGLE_CLOUD_PROJECT:-}}"
REGION="${2:-us-central1}"
SERVICE_NAME="book-audiobook-adk-studio"
IMAGE_TAG="${3:-$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)}"
IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${SERVICE_NAME}/app:${IMAGE_TAG}"

if [[ -z "${PROJECT_ID}" ]]; then
  echo "Usage: ./scripts/deploy.sh <GCP_PROJECT_ID> [REGION] [IMAGE_TAG]"
  exit 1
fi

echo "==> 1. Running local security scan, unit tests, and evals..."
python3 -m unittest discover -s tests -v
python3 evals/run_evals.py

echo "==> 2. Building & pushing immutable image (${IMAGE_TAG}) via Cloud Build..."
gcloud services enable artifactregistry.googleapis.com cloudbuild.googleapis.com --project="${PROJECT_ID}"
gcloud artifacts repositories describe "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" --location="${REGION}" >/dev/null 2>&1 || \
gcloud artifacts repositories create "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" --location="${REGION}" --repository-format=docker \
  --description="Container images for Book & Audiobook ADK Studio"

gcloud builds submit --project="${PROJECT_ID}" --config=cloudbuild.yaml \
  --substitutions="_REGION=${REGION},_SERVICE_NAME=${SERVICE_NAME},_IMAGE_TAG=${IMAGE_TAG}"

echo "==> 3. Applying full Terraform stack (single pass, no -target loops)..."
cd terraform
terraform init
TF_VAR_ARGS=()
if [[ -f "terraform.tfvars" ]]; then
  TF_VAR_ARGS+=(-var-file=terraform.tfvars)
else
  echo "WARNING: terraform/terraform.tfvars not found; using Terraform variable defaults."
  echo "         Configure iap_jwt_audience, operator_emails, and alert_notification_email before production use."
fi
if ! terraform state show google_artifact_registry_repository.studio_repo >/dev/null 2>&1; then
  terraform import \
    "${TF_VAR_ARGS[@]}" \
    -var="project_id=${PROJECT_ID}" \
    -var="region=${REGION}" \
    -var="container_image=${IMAGE_URI}" \
    google_artifact_registry_repository.studio_repo \
    "projects/${PROJECT_ID}/locations/${REGION}/repositories/${SERVICE_NAME}"
fi
terraform apply \
  "${TF_VAR_ARGS[@]}" \
  -var="project_id=${PROJECT_ID}" \
  -var="region=${REGION}" \
  -var="container_image=${IMAGE_URI}"

CLOUD_RUN_URL="$(terraform output -raw cloud_run_url)"
CHAPTER_WORKER_URL="$(terraform output -raw chapter_worker_url)"
CHAPTER_TASKS_QUEUE="$(terraform output -raw chapter_tasks_queue)"
cd ..

echo "==> 4. Deployment complete."
echo "    Web service URL:    ${CLOUD_RUN_URL}"
echo "    Worker service URL: ${CHAPTER_WORKER_URL}"
echo "    Cloud Tasks queue:  ${CHAPTER_TASKS_QUEUE}"
echo "If ingress is restricted to Internal + Cloud LB (IAP), verify via your Load Balancer URL."
