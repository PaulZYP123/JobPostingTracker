#!/usr/bin/env bash
# Send only runtime sources to Cloud Build. Never upload the checkout or .env.
set -euo pipefail
cd "$(dirname "$0")/../../.."
: "${PROJECT:?}" "${REGION:?}" "${VERSION:?}"
[[ "$VERSION" =~ ^[a-z0-9][a-z0-9-]{0,36}$ && "$VERSION" != latest ]]
ctx=$(mktemp -d)
trap 'rm -rf "$ctx"' EXIT
cp services/crud-api/cloudrun/{Dockerfile,requirements.txt} "$ctx/"
mkdir -p "$ctx/services/crud-api/cloudrun"
cp services/crud-api/cloudrun/migrate.py "$ctx/services/crud-api/cloudrun/"
for dir in databases databases/{jobs,subscriptions,users} services services/{agent,crawler,crud-api,notification}; do
  mkdir -p "$ctx/$dir"
  find "$dir" -maxdepth 1 -type f \( -name '*.py' -o -name '*.sql' \) -exec cp {} "$ctx/$dir/" \;
done
image="$REGION-docker.pkg.dev/$PROJECT/${CRUD_REPOSITORY:-v6-staging}/crud"
gcloud builds submit "$ctx" --project="$PROJECT" --region="$REGION" --tag="$image:$VERSION"
gcloud artifacts docker images describe "$image:$VERSION" --project="$PROJECT" --format='value(image_summary.fully_qualified_digest)'
