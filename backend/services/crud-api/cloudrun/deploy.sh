#!/usr/bin/env bash
# Staging only. Pre-provisioned identities and isolated databases are required.
set -euo pipefail
cd "$(dirname "$0")"
: "${PROJECT:?}" "${REGION:?}" "${VERSION:?}" "${IMAGE:?}" "${SQL_INSTANCE:?}" "${NETWORK:?}" "${SUBNET:?}" "${ORIGIN:?}" "${GOOGLE_CLIENT_ID:?}"
[[ "$IMAGE" == "$REGION-docker.pkg.dev/$PROJECT/v6-staging/crud@sha256:"* ]]
[[ "$VERSION" =~ ^[a-z0-9][a-z0-9-]{0,36}$ && "$VERSION" != latest ]]
gc() { gcloud --project="$PROJECT" --quiet "$@"; }
identity() { echo "v6-stg-$1@$PROJECT.iam.gserviceaccount.com"; }
queue=v6-staging-discovery
base=(--region="$REGION" --image="$IMAGE" --network="$NETWORK" --subnet="$SUBNET" --vpc-egress=private-ranges-only)
db="DB_ENGINE=postgres,PGHOST=/cloudsql/$SQL_INSTANCE,POSTGRES_USERS_DATABASE=v6_staging_users,POSTGRES_SUBSCRIPTIONS_DATABASE=v6_staging_sites"
password=PGPASSWORD=v6-staging-db:latest
gc run jobs deploy v6-stg-migrate "${base[@]}" --set-cloudsql-instances="$SQL_INSTANCE" \
  --service-account="$(identity migrate)" --command=python --args=services/crud-api/cloudrun/migrate.py \
  --set-env-vars="$db,PGUSER=v6_staging_migrate" --set-secrets=PGPASSWORD=v6-staging-migrate-db:latest \
  --tasks=1 --max-retries=0 --execute-now --wait
db="$db,PGUSER=v6_staging_app,CRUD_SCHEMA_MANAGED=1,CRUD_POOL_SIZE=4"
deploy() {
  local name="v6-stg-$1" vars="$2" secrets="$3"
  shift 3
  local minimum=0 maximum=2 concurrency=4
  if [[ "$name" == v6-stg-discovery ]]; then concurrency=1; fi
  if [[ "$name" == v6-stg-consumer ]]; then minimum=1; maximum=1; fi
  gc run deploy "$name" "${base[@]}" --service-account="$name@$PROJECT.iam.gserviceaccount.com" \
    --set-cloudsql-instances="$SQL_INSTANCE" --no-allow-unauthenticated --min="$minimum" --max="$maximum" \
    --concurrency="$concurrency" --timeout=250 --set-env-vars="$db,$vars" --set-secrets="$password$secrets" "$@"
}
url() { gc run services describe "v6-stg-$1" --region="$REGION" --format='value(status.url)'; }
allow() {
  gc run services add-iam-policy-binding "v6-stg-$1" --region="$REGION" \
    --member="serviceAccount:$(identity "$2")" --role=roles/run.invoker >/dev/null
}
# Discover the canonical audience before granting invocation.
worker="APP_MODULE=discovery_worker:application,DISCOVERY_INVOKER=$(identity queue)"
deploy discovery "$worker" ",GEMINI_API_KEY=v6-staging-gemini:latest"
gc run services update v6-stg-discovery --region="$REGION" --update-env-vars="DISCOVERY_URL=$(url discovery)"
allow discovery queue
tasks="DISCOVERY_QUEUE=projects/$PROJECT/locations/$REGION/queues/$queue,DISCOVERY_URL=$(url discovery),DISCOVERY_INVOKER=$(identity queue)"
deploy sweep "$tasks,APP_MODULE=discovery_worker:application,DISCOVERY_ROLE=sweep,SWEEP_INVOKER=$(identity scheduler)" ""
gc run services update v6-stg-sweep --region="$REGION" --update-env-vars="SWEEP_URL=$(url sweep)"
allow sweep scheduler
action=create
gc scheduler jobs describe v6-stg-recovery --location="$REGION" >/dev/null && action=update
gc scheduler jobs "$action" http v6-stg-recovery --location="$REGION" --schedule='0 * * * *' \
  --uri="$(url sweep)/sweep" --http-method=POST --oidc-service-account-email="$(identity scheduler)" \
  --oidc-token-audience="$(url sweep)" --attempt-deadline=240s
streams="REDIS_REQUEST_STREAM=v6:staging:requests,REDIS_RESPONSE_STREAM=v6:staging:responses,REDIS_CONSUMER_GROUP=v6-staging-crud"
redis=",REDIS_URL=v6-staging-redis:latest"
deploy consumer "$tasks,$streams,APP_MODULE=consumer:application" "$redis" --no-cpu-throttling
api="$streams,ADAPTER_EMBEDDED_WORKER=false,GATEWAY_EXPECTED_SERVICE_ACCOUNT=$(identity gateway),DJANGO_CSRF_TRUSTED_ORIGINS=$ORIGIN,GOOGLE_OAUTH_CLIENT_ID=$GOOGLE_CLIENT_ID"
deploy api "$api" "$redis,DJANGO_SECRET_KEY=v6-staging-django:latest,EMAIL_UNSUBSCRIBE_SECRET=v6-staging-unsubscribe:latest"
endpoint=$(url api)
gc run services update v6-stg-api --region="$REGION" --update-env-vars="GATEWAY_EXPECTED_AUDIENCE=$endpoint"
allow api gateway
spec=$(mktemp --suffix=.yaml)
trap 'rm -f "$spec"' EXIT
sed -e "s|^  address: .*|  address: $endpoint/gateway|" -e "s|^  jwt_audience: .*|  jwt_audience: $endpoint|" \
  -e 's/V5 API Gateway/V6 staging API Gateway/' -e 's/jobalerts-vm/Cloud Run/' ../../api-gateway/openapi.yaml > "$spec"
gc api-gateway api-configs create "v6-$VERSION" --api=v6-staging --openapi-spec="$spec" \
  --backend-auth-service-account="$(identity gateway)"
action=create
gc api-gateway gateways describe v6-staging --location="$REGION" >/dev/null && action=update
gc api-gateway gateways "$action" v6-staging --location="$REGION" --api=v6-staging --api-config="v6-$VERSION"
