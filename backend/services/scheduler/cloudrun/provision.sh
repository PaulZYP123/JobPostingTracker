#!/usr/bin/env bash
# Provision staging Artifact Registry, least-privilege service accounts, Secret Manager bindings,
# and Cloud Tasks queues for Cloud Scheduler & Cloud Run workers. Secret versions are added separately.
set -euo pipefail
: "${PROJECT:?}" "${REGION:?}"
gc() { gcloud --project="$PROJECT" --quiet "$@"; }
identity() { echo "v6-stg-$1@$PROJECT.iam.gserviceaccount.com"; }

gc artifacts repositories describe v6-staging --location="$REGION" >/dev/null ||
  gc artifacts repositories create v6-staging --location="$REGION" --repository-format=docker --immutable-tags

for role in worker-migrate dispatcher crawl-http crawl-browser notification \
            sched-invoker crawl-invoker browser-invoker notify-invoker; do
  gc iam service-accounts describe "$(identity "$role")" >/dev/null ||
    gc iam service-accounts create "v6-stg-$role"
done

for role in worker-migrate dispatcher crawl-http crawl-browser notification; do
  gc projects add-iam-policy-binding "$PROJECT" \
    --member="serviceAccount:$(identity "$role")" \
    --role=roles/cloudsql.client --condition=None >/dev/null
done

secret() {
  local name="v6-staging-$1"
  shift
  gc secrets describe "$name" >/dev/null || gc secrets create "$name" --replication-policy=automatic
  for role in "$@"; do
    gc secrets add-iam-policy-binding "$name" \
      --member="serviceAccount:$(identity "$role")" \
      --role=roles/secretmanager.secretAccessor >/dev/null
  done
}

secret worker-migrate-db worker-migrate
secret worker-db dispatcher crawl-http crawl-browser notification
secret redis crawl-http crawl-browser
secret gemini crawl-http crawl-browser
if [[ "${STAGING_EMAIL_PROVIDER:-}" == smtp ]]; then
  for field in host port user password from; do secret "smtp-$field" notification; done
elif [[ "${SKIP_EMAIL:-0}" != 1 ]]; then
  secret resend notification
fi
secret unsubscribe notification

configure_queue() {
  local name="$1" rate="$2" concurrent="$3"
  if gc tasks queues describe "$name" --location="$REGION" >/dev/null 2>&1; then
    gc tasks queues update "$name" --location="$REGION" \
      --max-dispatches-per-second="$rate" \
      --max-concurrent-dispatches="$concurrent" \
      --max-attempts=4 --min-backoff=10s --max-backoff=120s \
      --max-doublings=3 --max-retry-duration=600s --log-sampling-ratio=1.0
  else
    gc tasks queues create "$name" --location="$REGION" \
      --max-dispatches-per-second="$rate" \
      --max-concurrent-dispatches="$concurrent" \
      --max-attempts=4 --min-backoff=10s --max-backoff=120s \
      --max-doublings=3 --max-retry-duration=600s --log-sampling-ratio=1.0
  fi
}

CRAWL_QUEUE="${CLOUD_TASKS_CRAWL_QUEUE:-v6-staging-crawl}"
BROWSER_QUEUE="${CLOUD_TASKS_CRAWL_BROWSER_QUEUE:-v6-staging-crawl-browser}"
NOTIFY_QUEUE="${CLOUD_TASKS_NOTIFICATION_QUEUE:-v6-staging-notification}"

configure_queue "$CRAWL_QUEUE" 1.0 2
configure_queue "$BROWSER_QUEUE" 0.5 1
configure_queue "$NOTIFY_QUEUE" 2.0 2

grant_enqueue() {
  local queue="$1" invoker="$2"
  shift 2
  for caller in "$@"; do
    gc tasks queues add-iam-policy-binding "$queue" --location="$REGION" \
      --member="serviceAccount:$(identity "$caller")" \
      --role=roles/cloudtasks.enqueuer >/dev/null
    gc iam service-accounts add-iam-policy-binding "$(identity "$invoker")" \
      --member="serviceAccount:$(identity "$caller")" \
      --role=roles/iam.serviceAccountUser >/dev/null
  done
}

grant_enqueue "$CRAWL_QUEUE" crawl-invoker dispatcher crawl-http crawl-browser
grant_enqueue "$BROWSER_QUEUE" browser-invoker dispatcher crawl-http crawl-browser
grant_enqueue "$NOTIFY_QUEUE" notify-invoker dispatcher
