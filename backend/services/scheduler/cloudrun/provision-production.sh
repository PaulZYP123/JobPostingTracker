#!/usr/bin/env bash
# Provision production least-privilege service accounts, Secret Manager bindings,
# and Cloud Tasks queues for Cloud Scheduler & Cloud Run workers. Secret versions are added separately.
set -euo pipefail
: "${PROJECT:?}" "${REGION:?}"
[[ "$PROJECT" == jobalerts-vm-7429 && "$REGION" == us-central1 ]] || exit 1
gc() { gcloud --project="$PROJECT" --quiet "$@"; }
identity() { echo "v6-prod-$1@$PROJECT.iam.gserviceaccount.com"; }

for role in dispatcher crawl-http crawl-browser notification \
            sched-invoker crawl-invoker browser-invoker notify-invoker; do
  gc iam service-accounts describe "$(identity "$role")" >/dev/null ||
    { gc iam service-accounts create "v6-prod-$role" || { sleep 65; gc iam service-accounts create "v6-prod-$role"; }; }
done

for role in dispatcher crawl-http crawl-browser notification; do
  gc projects add-iam-policy-binding "$PROJECT" \
    --member="serviceAccount:$(identity "$role")" \
    --role=roles/cloudsql.client --condition=None >/dev/null
done

secret() {
  local name="v6-prod-$1"
  shift
  gc secrets describe "$name" >/dev/null || gc secrets create "$name" --replication-policy=automatic
  for role in "$@"; do
    gc secrets add-iam-policy-binding "$name" \
      --member="serviceAccount:$(identity "$role")" \
      --role=roles/secretmanager.secretAccessor >/dev/null
  done
}

secret worker-db dispatcher crawl-http crawl-browser notification
secret openai crawl-http crawl-browser
for field in host port user password from; do
  secret "smtp-$field" notification
done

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

CRAWL_QUEUE="v6-prod-crawl"
BROWSER_QUEUE="v6-prod-crawl-browser"
NOTIFY_QUEUE="v6-prod-notification"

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
