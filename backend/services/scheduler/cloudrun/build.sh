#!/usr/bin/env bash
# Upload only allowlisted runtime files to Cloud Build and publish immutable slim & browser images.
set -euo pipefail
cd "$(dirname "$0")/../../.."
: "${PROJECT:?}" "${REGION:?}" "${VERSION:?}"
[[ "$VERSION" =~ ^[a-z0-9][a-z0-9-]{0,36}$ && "$VERSION" != latest ]]

ctx=$(mktemp -d)
trap 'rm -rf "$ctx"' EXIT

cp services/scheduler/cloudrun/{Dockerfile,Dockerfile.browser,requirements.txt,requirements.browser.txt} "$ctx/"
mkdir -p "$ctx/services/scheduler/cloudrun"
cp services/scheduler/cloudrun/migrate.py "$ctx/services/scheduler/cloudrun/"

for dir in databases databases/{jobs,subscriptions,users} services services/{crawler,notification,scheduler}; do
  mkdir -p "$ctx/$dir"
  find "$dir" -maxdepth 1 -type f \( -name '*.py' -o -name '*.sql' \) -exec cp {} "$ctx/$dir/" \;
done

http_image="$REGION-docker.pkg.dev/$PROJECT/v6-staging/scheduler-workers"
browser_image="$REGION-docker.pkg.dev/$PROJECT/v6-staging/crawl-browser"

gcloud builds submit "$ctx" --project="$PROJECT" --region="$REGION" \
  --config=<(cat <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args: ['build', '-f', 'Dockerfile', '-t', '${http_image}:${VERSION}', '.']
  - name: gcr.io/cloud-builders/docker
    args: ['build', '-f', 'Dockerfile.browser', '-t', '${browser_image}:${VERSION}', '.']
images:
  - '${http_image}:${VERSION}'
  - '${browser_image}:${VERSION}'
EOF
)

http_digest=$(gcloud artifacts docker images describe "${http_image}:${VERSION}" \
  --project="$PROJECT" --format='value(image_summary.fully_qualified_digest)')
browser_digest=$(gcloud artifacts docker images describe "${browser_image}:${VERSION}" \
  --project="$PROJECT" --format='value(image_summary.fully_qualified_digest)')

echo "HTTP_IMAGE=${http_digest}"
echo "BROWSER_IMAGE=${browser_digest}"
