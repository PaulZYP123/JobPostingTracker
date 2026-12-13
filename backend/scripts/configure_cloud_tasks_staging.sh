#!/usr/bin/env bash
# Apply V5 staging Cloud Tasks dispatch rates, concurrency, retry backoff,
# and Cloud Logging sampling to the crawl and notification queues.
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:-jobalerts-vm-7429}"
LOCATION="${CLOUD_TASKS_LOCATION:-us-central1}"
CRAWL_QUEUE="${CLOUD_TASKS_CRAWL_QUEUE:-jobalerts-crawl-queue}"
NOTIFY_QUEUE="${CLOUD_TASKS_NOTIFICATION_QUEUE:-jobalerts-notification-queue}"

echo "Configuring staging Cloud Tasks queue: ${CRAWL_QUEUE} (${PROJECT_ID}/${LOCATION})"
gcloud tasks queues update "${CRAWL_QUEUE}" \
  --project="${PROJECT_ID}" \
  --location="${LOCATION}" \
  --max-dispatches-per-second=1.0 \
  --max-concurrent-dispatches=2 \
  --max-attempts=4 \
  --min-backoff=10s \
  --max-backoff=120s \
  --max-doublings=3 \
  --max-retry-duration=600s \
  --log-sampling-ratio=1.0 \
  --quiet

echo "Configuring staging Cloud Tasks queue: ${NOTIFY_QUEUE} (${PROJECT_ID}/${LOCATION})"
gcloud tasks queues update "${NOTIFY_QUEUE}" \
  --project="${PROJECT_ID}" \
  --location="${LOCATION}" \
  --max-dispatches-per-second=2.0 \
  --max-concurrent-dispatches=3 \
  --max-attempts=4 \
  --min-backoff=10s \
  --max-backoff=120s \
  --max-doublings=3 \
  --max-retry-duration=600s \
  --log-sampling-ratio=1.0 \
  --quiet

echo "Verifying live queue configurations:"
gcloud tasks queues describe "${CRAWL_QUEUE}" --project="${PROJECT_ID}" --location="${LOCATION}" --format=json --quiet
gcloud tasks queues describe "${NOTIFY_QUEUE}" --project="${PROJECT_ID}" --location="${LOCATION}" --format=json --quiet
