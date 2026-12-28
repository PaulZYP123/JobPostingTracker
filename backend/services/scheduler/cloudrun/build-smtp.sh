#!/usr/bin/env bash
# Keep the VM digest matching and template version during the scheduling migration.
set -euo pipefail
cd "$(dirname "$0")"
: "${PROJECT:?}" "${REGION:?}" "${HTTP_IMAGE:?}" "${VERSION:?}"
[[ "$HTTP_IMAGE" =~ ^us-central1-docker.pkg.dev/jobalerts-vm-7429/v6-staging/scheduler-workers@sha256:[0-9a-f]{64}$ ]]
ctx=$(mktemp -d)
trap 'rm -rf "$ctx"' EXIT
git show b329c83:backend/services/notification/service.py >"$ctx/service.py"
cat >"$ctx/Dockerfile" <<EOF
FROM $HTTP_IMAGE
COPY service.py /srv/services/notification/service.py
RUN K_SERVICE=build-check DB_ENGINE=postgres SCHEMA_MANAGED=1 SERVICE_ROLE=notification python -c "from unittest.mock import patch; p=patch('google.cloud.tasks_v2.CloudTasksClient'); p.start(); import services.scheduler.app"
EOF
image="$REGION-docker.pkg.dev/$PROJECT/v6-prod/notification:$VERSION"
gcloud builds submit "$ctx" --project="$PROJECT" --region="$REGION" --tag="$image"
gcloud artifacts docker images describe "$image" --project="$PROJECT" --format='value(image_summary.fully_qualified_digest)'
