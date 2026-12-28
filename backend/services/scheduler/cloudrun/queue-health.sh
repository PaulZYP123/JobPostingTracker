#!/usr/bin/env bash
# Metadata only. This role cannot list or read individual task payloads.
set -euo pipefail
: "${PROJECT:?}" "${REGION:?}"
case "${DEPLOY_TARGET:-staging}" in
 production) service=v6-prod; prefix=v6-prod ;;
 staging) service=v6-stg; prefix=v6-staging ;;
 *) exit 1 ;;
esac
gc() { gcloud --project="$PROJECT" --quiet "$@"; }
role=v6QueueMetadata
gc iam roles describe "$role" >/dev/null 2>&1 ||
  gc iam roles create "$role" --title="V6 queue metadata" --permissions=cloudtasks.queues.get --stage=GA
[[ "$(gc iam roles describe "$role" --format='value(includedPermissions)')" == cloudtasks.queues.get ]]
for queue in crawl crawl-browser notification; do
  for runtime in dispatcher crawl-http crawl-browser notification; do
    gc tasks queues add-iam-policy-binding "$prefix-$queue" --location="$REGION" \
      --member="serviceAccount:$service-$runtime@$PROJECT.iam.gserviceaccount.com" \
      --role="projects/$PROJECT/roles/$role" >/dev/null
  done
done
