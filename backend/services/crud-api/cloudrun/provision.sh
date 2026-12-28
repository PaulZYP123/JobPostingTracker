#!/usr/bin/env bash
# Create only the named staging resources and bindings. Secret versions are supplied separately.
set -euo pipefail
: "${PROJECT:?}" "${REGION:?}"
gc() { gcloud --project="$PROJECT" --quiet "$@"; }
identity() { echo "v6-stg-$1@$PROJECT.iam.gserviceaccount.com"; }
gc artifacts repositories describe v6-staging --location="$REGION" >/dev/null ||
  gc artifacts repositories create v6-staging --location="$REGION" --repository-format=docker --immutable-tags
gc api-gateway apis describe v6-staging >/dev/null || gc api-gateway apis create v6-staging
for role in migrate api consumer discovery sweep scheduler gateway queue; do
  gc iam service-accounts describe "$(identity "$role")" >/dev/null ||
    gc iam service-accounts create "v6-stg-$role"
done
for role in migrate api consumer discovery sweep; do
  gc projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$(identity "$role")" \
    --role=roles/cloudsql.client --condition=None >/dev/null
done
secret() {
  local name="v6-staging-$1"
  shift
  gc secrets describe "$name" >/dev/null || gc secrets create "$name" --replication-policy=automatic
  for role in "$@"; do
    gc secrets add-iam-policy-binding "$name" --member="serviceAccount:$(identity "$role")" \
      --role=roles/secretmanager.secretAccessor >/dev/null
  done
}
secret migrate-db migrate
secret db api consumer discovery sweep
secret redis api consumer
secret django api
secret unsubscribe api
secret gemini discovery
queue=v6-staging-discovery
gc tasks queues describe "$queue" --location="$REGION" >/dev/null ||
  gc tasks queues create "$queue" --location="$REGION" --max-concurrent-dispatches=2 --max-attempts=10
for role in consumer sweep; do
  gc tasks queues add-iam-policy-binding "$queue" --location="$REGION" \
    --member="serviceAccount:$(identity "$role")" --role=roles/cloudtasks.enqueuer >/dev/null
  gc iam service-accounts add-iam-policy-binding "$(identity queue)" \
    --member="serviceAccount:$(identity "$role")" --role=roles/iam.serviceAccountUser >/dev/null
done
