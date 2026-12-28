#!/usr/bin/env bash
# Private candidate only. Does not change the gateway or any existing schedule.
set -euo pipefail
project=jobalerts-vm-7429
region=us-central1
image=us-central1-docker.pkg.dev/jobalerts-vm-7429/v6-prod/crud@sha256:5480d7eacd0f7cc369bf1e40317b74fba79842da7966e9fe9d73e760c13772d7
queue=v6-prod-discovery
gc() { gcloud --project="$project" --quiet "$@"; }
sa() { echo "v6-prod-$1@$project.iam.gserviceaccount.com"; }
gateway="jobalerts-gateway-sa@$project.iam.gserviceaccount.com"
grant_secret() {
  gc secrets add-iam-policy-binding "v6-prod-$1" --member="serviceAccount:$(sa "$2")" --role=roles/secretmanager.secretAccessor >/dev/null
}
if [[ ${1:-} == grants ]]; then
  for role in api discovery sweep; do
    gc projects add-iam-policy-binding "$project" --member="serviceAccount:$(sa "$role")" --role=roles/cloudsql.client --condition=None >/dev/null
    grant_secret crud-db "$role"
  done
  grant_secret django api
  grant_secret unsubscribe api
  grant_secret openai discovery
  for role in api sweep; do
    gc tasks queues add-iam-policy-binding "$queue" --location="$region" --member="serviceAccount:$(sa "$role")" --role=roles/cloudtasks.enqueuer >/dev/null
    gc iam service-accounts add-iam-policy-binding "$(sa queue)" --member="serviceAccount:$(sa "$role")" --role=roles/iam.serviceAccountUser >/dev/null
  done
  exit
fi
[[ ${1:-} == deploy ]] || { echo 'Expected grants or deploy'; exit 2; }
: "${GOOGLE_OAUTH_CLIENT_ID:?}" "${DJANGO_CSRF_TRUSTED_ORIGINS:?}"
instance="$project:$region:jobalerts-pg"
db="DB_ENGINE=postgres|PGHOST=/cloudsql/$instance|PGUSER=jobalerts|POSTGRES_USERS_DATABASE=jobalerts_users|POSTGRES_SUBSCRIPTIONS_DATABASE=jobalerts_subscriptions|CRUD_SCHEMA_MANAGED=1|CRUD_POOL_SIZE=4"
deploy() {
  local name="v6-prod-$1"
  gc run deploy "$name" --region="$region" --image="$image" --service-account="$(sa "$1")" \
    --set-cloudsql-instances="$instance" --no-allow-unauthenticated --min=0 --max=2 --concurrency="$2" \
    --timeout=250 --set-env-vars="^|^$db|$3" --set-secrets="PGPASSWORD=v6-prod-crud-db:1$4"
  endpoint=$(gc run services describe "$name" --region="$region" --format='value(status.url)')
  [[ "$endpoint" == https://*.run.app ]]
  gc run services update "$name" --region="$region" --update-env-vars="$5=$endpoint"
  gc run services add-iam-policy-binding "$name" --region="$region" --member="serviceAccount:$6" --role=roles/run.invoker >/dev/null
}
worker=APP_MODULE=discovery_worker:application
deploy discovery 1 "$worker|DISCOVERY_INVOKER=$(sa queue)" ",OPENAI_API_KEY=v6-prod-openai:1" DISCOVERY_URL "$(sa queue)"
tasks="DISCOVERY_QUEUE=projects/$project/locations/$region/queues/$queue|DISCOVERY_URL=$endpoint|DISCOVERY_INVOKER=$(sa queue)"
deploy sweep 1 "$worker|$tasks|DISCOVERY_ROLE=sweep|SWEEP_INVOKER=$(sa sched-invoker)" "" SWEEP_URL "$(sa sched-invoker)"
echo "Recovery target: $endpoint/sweep"
deploy api 4 "$tasks|CRUD_DISPATCH=direct|GATEWAY_EXPECTED_SERVICE_ACCOUNT=$gateway|DJANGO_CSRF_TRUSTED_ORIGINS=$DJANGO_CSRF_TRUSTED_ORIGINS|GOOGLE_OAUTH_CLIENT_ID=$GOOGLE_OAUTH_CLIENT_ID" \
  ",DJANGO_SECRET_KEY=v6-prod-django:1,EMAIL_UNSUBSCRIBE_SECRET=v6-prod-unsubscribe:1" GATEWAY_EXPECTED_AUDIENCE "$gateway"
echo "Private API candidate: $endpoint"
