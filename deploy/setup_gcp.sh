#!/usr/bin/env bash
# One-time setup and deploy of the Cyber Digest on Google Cloud (Cloud Run Job + Cloud Scheduler).
#
# Usage (run from anywhere, with gcloud logged in: gcloud auth login):
#   export PROJECT=your-project-id
#   export REGION=asia-south1                      # optional, default asia-south1
#   export GEMINI_API_KEY=... YT_CLIENT_ID=... YT_CLIENT_SECRET=... YT_REFRESH_TOKEN=...
#   export MAIL_USERNAME=you@gmail.com MAIL_PASSWORD=...   # Gmail app password
#   # optional: MAIL_TO, GROQ_API_KEY, NVD_API_KEY, GOOGLE_TTS_API_KEY
#   bash deploy/setup_gcp.sh
#
# Safe to re-run: existing resources are reused, and secrets get a new version.
set -euo pipefail
cd "$(dirname "$0")/.."

: "${PROJECT:?set PROJECT to your GCP project id}"
REGION="${REGION:-asia-south1}"
REPO="cyber"
JOB="cyber-digest"
SCHED="cyber-digest-daily"
BUCKET="${PROJECT}-digest-state"
SA_NAME="digest-runner"
SA="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO}/digest:latest"

for v in GEMINI_API_KEY YT_CLIENT_ID YT_CLIENT_SECRET YT_REFRESH_TOKEN MAIL_USERNAME MAIL_PASSWORD; do
  : "${!v:?missing required environment variable $v}"
done

gcloud config set project "$PROJECT" >/dev/null
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  cloudscheduler.googleapis.com secretmanager.googleapis.com storage.googleapis.com

echo "==> Storage, registry and service account"
gcloud artifacts repositories describe "$REPO" --location "$REGION" >/dev/null 2>&1 || \
  gcloud artifacts repositories create "$REPO" --repository-format=docker --location "$REGION"
gcloud storage buckets describe "gs://$BUCKET" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://$BUCKET" --location "$REGION" --uniform-bucket-level-access
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$SA_NAME" --display-name "Cyber Digest runner"
for role in roles/secretmanager.secretAccessor roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT" --member "serviceAccount:$SA" --role "$role" \
    --condition=None >/dev/null
done
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" --member "serviceAccount:$SA" \
  --role roles/storage.objectAdmin >/dev/null

echo "==> Secrets (from your environment variables)"
SECRET_ARGS=()
for v in GEMINI_API_KEY YT_CLIENT_ID YT_CLIENT_SECRET YT_REFRESH_TOKEN MAIL_USERNAME MAIL_PASSWORD \
         MAIL_TO GROQ_API_KEY NVD_API_KEY GOOGLE_TTS_API_KEY; do
  if [ -n "${!v:-}" ]; then
    printf '%s' "${!v}" | gcloud secrets versions add "$v" --data-file=- >/dev/null 2>&1 || \
      printf '%s' "${!v}" | gcloud secrets create "$v" --data-file=- >/dev/null
    SECRET_ARGS+=("$v=$v:latest")
  fi
done
SECRET_FLAG=$(IFS=,; echo "${SECRET_ARGS[*]}")

echo "==> Building image with Cloud Build"
gcloud builds submit --tag "$IMAGE" .

echo "==> Deploying Cloud Run Job"
gcloud run jobs deploy "$JOB" --image "$IMAGE" --region "$REGION" --service-account "$SA" \
  --cpu 2 --memory 8Gi --task-timeout 60m --max-retries 0 --tasks 1 \
  --set-env-vars "STATE_BUCKET=$BUCKET" --set-secrets "$SECRET_FLAG"
gcloud run jobs add-iam-policy-binding "$JOB" --region "$REGION" \
  --member "serviceAccount:$SA" --role roles/run.invoker >/dev/null

echo "==> Cloud Scheduler: every day 01:30 IST (same as the old GitHub cron)"
URI="https://run.googleapis.com/v2/projects/${PROJECT}/locations/${REGION}/jobs/${JOB}:run"
SCHED_FLAGS=(--location "$REGION" --schedule "30 1 * * *" --time-zone "Asia/Kolkata" --uri "$URI"
             --http-method POST --message-body "{}" --headers "Content-Type=application/json"
             --oauth-service-account-email "$SA")
if gcloud scheduler jobs describe "$SCHED" --location "$REGION" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "$SCHED" "${SCHED_FLAGS[@]}"
else
  gcloud scheduler jobs create http "$SCHED" "${SCHED_FLAGS[@]}"
fi

cat <<MSG

Done. Next steps:
  1. Test without uploading to YouTube:
     gcloud run jobs execute $JOB --region $REGION --args=--dry-run --wait
  2. Read the logs:
     gcloud run jobs executions list --job $JOB --region $REGION
     gcloud logging read 'resource.type=cloud_run_job AND resource.labels.job_name=$JOB' --limit 200 --format='value(textPayload)'
  3. Once a dry run looks good, the daily 01:30 IST schedule does real uploads. Run it now with:
     gcloud run jobs execute $JOB --region $REGION --wait
  4. Disable the GitHub Actions schedule so you don't get two uploads a day.
MSG
