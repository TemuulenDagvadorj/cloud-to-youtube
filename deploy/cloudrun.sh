#!/usr/bin/env bash
# Deploys to Cloud Run with Cloud Scheduler driving the worker. Safe to run again to update.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${PROJECT_ID:?Set PROJECT_ID}"
REGION="${REGION:-us-central1}"
SERVICE="${SERVICE:-cloud-to-youtube}"
export CLOUDSDK_CORE_PROJECT="$PROJECT_ID"

NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
URL="https://${SERVICE}-${NUMBER}.${REGION}.run.app"
ACCOUNT="${SERVICE}@${PROJECT_ID}.iam.gserviceaccount.com"

echo "Add this redirect URI to your OAuth client before connecting accounts:"
echo "  ${URL}/oauth/callback"

gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com cloudscheduler.googleapis.com \
  drive.googleapis.com photospicker.googleapis.com youtube.googleapis.com

gcloud iam service-accounts describe "$ACCOUNT" >/dev/null 2>&1 ||
  gcloud iam service-accounts create "$SERVICE" --display-name="Cloud to YouTube"

# save_secret NAME [generated value]: asks for the value unless one is given. Existing secrets are kept.
save_secret() {
  local id="${SERVICE}-$1" value="${2:-}"
  if ! gcloud secrets versions describe latest --secret="$id" >/dev/null 2>&1; then
    while [ -z "$value" ]; do read -rsp "$1: " value; echo; done
    gcloud secrets describe "$id" >/dev/null 2>&1 || gcloud secrets create "$id" --replication-policy=automatic
    printf %s "$value" | gcloud secrets versions add "$id" --data-file=-
  fi
  gcloud secrets add-iam-policy-binding "$id" --member="serviceAccount:${ACCOUNT}" \
    --role=roles/secretmanager.secretAccessor >/dev/null
}
for name in GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET ADMIN_PASSWORD DATABASE_URL; do save_secret "$name"; done
save_secret SECRET_KEY "$(openssl rand -hex 32)"
save_secret TICK_TOKEN "$(openssl rand -hex 32)"

SECRETS=""
for name in GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET ADMIN_PASSWORD DATABASE_URL SECRET_KEY TICK_TOKEN; do
  SECRETS+="${SECRETS:+,}${name}=${SERVICE}-${name}:latest"
done

# Public because the panel has its own password. One instance keeps the concurrency setting honest.
gcloud run deploy "$SERVICE" --source . --region "$REGION" --service-account "$ACCOUNT" --allow-unauthenticated \
  --max-instances 1 --cpu 1 --memory 512Mi --timeout 1800 \
  --set-env-vars "BASE_URL=${URL},RUN_MODE=tick,TICK_SECONDS=1500" --set-secrets "$SECRETS"

TOKEN=$(gcloud secrets versions access latest --secret="${SERVICE}-TICK_TOKEN")
JOB=(--location "$REGION" --schedule "*/5 * * * *" --uri "${URL}/tasks/tick" --http-method POST --attempt-deadline 1800s)
if gcloud scheduler jobs describe "$SERVICE" --location "$REGION" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "$SERVICE" "${JOB[@]}" --update-headers "Authorization=Bearer ${TOKEN}"
else
  gcloud scheduler jobs create http "$SERVICE" "${JOB[@]}" --headers "Authorization=Bearer ${TOKEN}"
fi
echo "Ready: ${URL}"
