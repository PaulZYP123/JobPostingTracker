#!/usr/bin/env bash
# Deploy isolated Cloud Run dispatcher, HTTP crawler, Chromium crawler, and email worker,
# plus paused Cloud Scheduler jobs in America/New_York. Use cutover.sh to disable old VM triggers first.
set -euo pipefail
cd "$(dirname "$0")"
: "${PROJECT:?}" "${REGION:?}" "${VERSION:?}" "${HTTP_IMAGE:?}" "${BROWSER_IMAGE:?}" "${SQL_INSTANCE:?}"
service_prefix=v6-stg
queue_prefix=v6-staging
notification_image=$HTTP_IMAGE
case "${DEPLOY_TARGET:-staging}" in
production)
  [[ "$PROJECT" == jobalerts-vm-7429 && "$REGION" == us-central1 && "$SQL_INSTANCE" == "$PROJECT:$REGION:jobalerts-pg" ]]
  [[ "${SMTP_IMAGE:?}" =~ ^us-central1-docker\.pkg\.dev/jobalerts-vm-7429/v6-prod/notification@sha256:[0-9a-f]{64}$ ]]
  service_prefix=v6-prod
  queue_prefix=v6-prod
  notification_image=$SMTP_IMAGE
  email_env=",SMTP_USE_TLS=true"
  email_secrets=",SMTP_HOST=v6-prod-smtp-host:1,SMTP_PORT=v6-prod-smtp-port:1,SMTP_USER=v6-prod-smtp-user:1,SMTP_PASSWORD=v6-prod-smtp-password:1,EMAIL_FROM=v6-prod-smtp-from:1"
  crawler_secrets=",OPENAI_API_KEY=v6-prod-openai:1"
  ;;
staging)
  : "${NETWORK:?}" "${SUBNET:?}"
  crawler_secrets=",REDIS_URL=v6-staging-redis:latest,GEMINI_API_KEY=v6-staging-gemini:latest"
if [[ "${STAGING_EMAIL_PROVIDER:-}" == smtp ]]; then
  : "${UNSUBSCRIBE_URL:?}"
  email_env=",SMTP_USE_TLS=true,EMAIL_UNSUBSCRIBE_URL=$UNSUBSCRIBE_URL"
  email_secrets=",SMTP_HOST=v6-staging-smtp-host:latest,SMTP_PORT=v6-staging-smtp-port:latest,SMTP_USER=v6-staging-smtp-user:latest,SMTP_PASSWORD=v6-staging-smtp-password:latest,EMAIL_FROM=v6-staging-smtp-from:latest,EMAIL_UNSUBSCRIBE_SECRET=v6-staging-unsubscribe:latest"
else
case "${SKIP_EMAIL:-0}" in
  1) email_env="" ; email_secrets="" ;;
  0) : "${UNSUBSCRIBE_URL:?}" "${EMAIL_FROM:?}"
     email_env=",EMAIL_FROM=$EMAIL_FROM,EMAIL_UNSUBSCRIBE_URL=$UNSUBSCRIBE_URL"
     email_secrets=",RESEND_API_KEY=v6-staging-resend:latest,EMAIL_UNSUBSCRIBE_SECRET=v6-staging-unsubscribe:latest" ;;
  *) echo "SKIP_EMAIL must be 0 or 1" >&2; exit 1 ;;
esac
fi
  ;;
*) echo "Unknown deployment target" >&2; exit 1 ;;
esac
[[ "$HTTP_IMAGE" == "$REGION-docker.pkg.dev/$PROJECT/v6-staging/scheduler-workers@sha256:"* ]]
[[ "$BROWSER_IMAGE" == "$REGION-docker.pkg.dev/$PROJECT/v6-staging/crawl-browser@sha256:"* ]]
[[ "$VERSION" =~ ^[a-z0-9][a-z0-9-]{0,36}$ && "$VERSION" != latest ]]

gc() { gcloud --project="$PROJECT" --quiet "$@"; }
identity() { echo "${service_prefix}-$1@$PROJECT.iam.gserviceaccount.com"; }

CRAWL_QUEUE="${CLOUD_TASKS_CRAWL_QUEUE:-${queue_prefix}-crawl}"
BROWSER_QUEUE="${CLOUD_TASKS_CRAWL_BROWSER_QUEUE:-${queue_prefix}-crawl-browser}"
NOTIFY_QUEUE="${CLOUD_TASKS_NOTIFICATION_QUEUE:-${queue_prefix}-notification}"

if [[ "$service_prefix" == v6-prod ]]; then
  [[ "$CRAWL_QUEUE" == v6-prod-crawl && "$BROWSER_QUEUE" == v6-prod-crawl-browser && "$NOTIFY_QUEUE" == v6-prod-notification ]]
  # Production already has the V6 tables. Do not execute schema changes here.
  net=(--region="$REGION")
  db_base="DB_ENGINE=postgres,PGHOST=/cloudsql/$SQL_INSTANCE,POSTGRES_USERS_DATABASE=jobalerts_users,POSTGRES_SUBSCRIPTIONS_DATABASE=jobalerts_subscriptions,POSTGRES_JOBS_DATABASE=jobalerts_jobs,POSTGRES_QUEUES_DATABASE=jobalerts_queues,PGUSER=jobalerts"
  db_secret="PGPASSWORD=v6-prod-worker-db:1"
else
net=(--region="$REGION" --network="$NETWORK" --subnet="$SUBNET" --vpc-egress=private-ranges-only)
db_base="DB_ENGINE=postgres,PGHOST=/cloudsql/$SQL_INSTANCE,POSTGRES_USERS_DATABASE=v6_staging_users,POSTGRES_SUBSCRIPTIONS_DATABASE=v6_staging_sites,POSTGRES_JOBS_DATABASE=v6_staging_jobs,POSTGRES_QUEUES_DATABASE=v6_staging_queues"

# 1. Run schema migration job once per release under privileged migration identity
gc run jobs deploy ${service_prefix}-worker-migrate "${net[@]}" --image="$HTTP_IMAGE" \
  --set-cloudsql-instances="$SQL_INSTANCE" --service-account="$(identity worker-migrate)" \
  --command=python --args=services/scheduler/cloudrun/migrate.py \
  --set-env-vars="$db_base,PGUSER=v6_staging_migrate" \
  --set-secrets=PGPASSWORD=v6-staging-worker-migrate-db:latest \
  --tasks=1 --max-retries=0 --execute-now --wait

  db_base="$db_base,PGUSER=v6_staging_app"
  db_secret="PGPASSWORD=v6-staging-worker-db:latest"
fi

db_app="$db_base,SCHEMA_MANAGED=1,DB_POOL_SIZE=4,GCP_PROJECT_ID=$PROJECT,CLOUD_TASKS_LOCATION=$REGION,CLOUD_TASKS_CRAWL_QUEUE=$CRAWL_QUEUE,CLOUD_TASKS_CRAWL_BROWSER_QUEUE=$BROWSER_QUEUE,CLOUD_TASKS_NOTIFICATION_QUEUE=$NOTIFY_QUEUE,CLOUD_TASKS_AUTH_MODE=oidc,SCHEDULER_TIMEZONE=America/New_York,SCHEDULER_MODE=even_odd,SCHEDULER_DISABLE_BACKGROUND_LOOP=true,SCHEDULER_TRIGGER_MODE=cloud_scheduler"

url() { gc run services describe "${service_prefix}-$1" --region="$REGION" --format='value(status.url)'; }
allow() {
  gc run services add-iam-policy-binding "${service_prefix}-$1" --region="$REGION" \
    --member="serviceAccount:$(identity "$2")" --role=roles/run.invoker >/dev/null
}

# 2. Deploy private workers scaling from zero (--min=0)
gc run deploy ${service_prefix}-crawl-browser "${net[@]}" --image="$BROWSER_IMAGE" \
  --service-account="$(identity crawl-browser)" --set-cloudsql-instances="$SQL_INSTANCE" \
  --no-allow-unauthenticated --min=0 --max=2 --concurrency=1 --cpu=2 --memory=2Gi --timeout=300 \
  --set-env-vars="$db_app,SERVICE_ROLE=crawl_browser,CRAWLER_ALLOW_BROWSER=true,BROWSER_MAX_CONCURRENCY=1,CRAWL_BROWSER_OIDC_SERVICE_ACCOUNT=$(identity browser-invoker)" \
  --set-secrets="${db_secret}${crawler_secrets}"
BROWSER_URL=$(url crawl-browser)

gc run deploy ${service_prefix}-crawl-http "${net[@]}" --image="$HTTP_IMAGE" \
  --service-account="$(identity crawl-http)" --set-cloudsql-instances="$SQL_INSTANCE" \
  --no-allow-unauthenticated --min=0 --max=2 --concurrency=2 --cpu=1 --memory=512Mi --timeout=300 \
  --set-env-vars="$db_app,SERVICE_ROLE=crawl_http,CRAWLER_ALLOW_BROWSER=false,CRAWL_OIDC_SERVICE_ACCOUNT=$(identity crawl-invoker),CLOUD_TASKS_CRAWL_BROWSER_TARGET_URL=$BROWSER_URL/tasks/crawl,CLOUD_TASKS_CRAWL_BROWSER_OIDC_SERVICE_ACCOUNT=$(identity browser-invoker),CLOUD_TASKS_CRAWL_BROWSER_OIDC_AUDIENCE=$BROWSER_URL" \
  --set-secrets="${db_secret}${crawler_secrets}"
HTTP_URL=$(url crawl-http)

gc run deploy ${service_prefix}-notification "${net[@]}" --image="$notification_image" \
  --service-account="$(identity notification)" --set-cloudsql-instances="$SQL_INSTANCE" \
  --no-allow-unauthenticated --min=0 --max=2 --concurrency=2 --cpu=1 --memory=512Mi --timeout=120 \
  --set-env-vars="$db_app,SERVICE_ROLE=notification,NOTIFICATION_OIDC_SERVICE_ACCOUNT=$(identity notify-invoker)$email_env" \
  --set-secrets="${db_secret}${email_secrets}"
NOTIFY_URL=$(url notification)

# Pin canonical OIDC audiences on workers and allow each queue identity to invoke only its assigned worker
gc run services update ${service_prefix}-crawl-browser --region="$REGION" \
  --update-env-vars="CRAWL_BROWSER_OIDC_AUDIENCE=$BROWSER_URL,CLOUD_TASKS_CRAWL_TARGET_URL=$HTTP_URL/tasks/crawl,CLOUD_TASKS_CRAWL_OIDC_SERVICE_ACCOUNT=$(identity crawl-invoker),CLOUD_TASKS_CRAWL_OIDC_AUDIENCE=$HTTP_URL,CLOUD_TASKS_CRAWL_BROWSER_TARGET_URL=$BROWSER_URL/tasks/crawl,CLOUD_TASKS_CRAWL_BROWSER_OIDC_SERVICE_ACCOUNT=$(identity browser-invoker),CLOUD_TASKS_CRAWL_BROWSER_OIDC_AUDIENCE=$BROWSER_URL"
gc run services update ${service_prefix}-crawl-http --region="$REGION" \
  --update-env-vars="CRAWL_OIDC_AUDIENCE=$HTTP_URL,CLOUD_TASKS_CRAWL_TARGET_URL=$HTTP_URL/tasks/crawl,CLOUD_TASKS_CRAWL_OIDC_SERVICE_ACCOUNT=$(identity crawl-invoker),CLOUD_TASKS_CRAWL_OIDC_AUDIENCE=$HTTP_URL"
gc run services update ${service_prefix}-notification --region="$REGION" \
  --update-env-vars="NOTIFICATION_OIDC_AUDIENCE=$NOTIFY_URL"

allow crawl-browser browser-invoker
allow crawl-http crawl-invoker
allow notification notify-invoker

# 3. Deploy private Cloud Scheduler dispatcher scaling from zero
gc run deploy ${service_prefix}-dispatcher "${net[@]}" --image="$HTTP_IMAGE" \
  --service-account="$(identity dispatcher)" --set-cloudsql-instances="$SQL_INSTANCE" \
  --no-allow-unauthenticated --min=0 --max=2 --concurrency=2 --cpu=1 --memory=512Mi --timeout=240 \
  --set-env-vars="$db_app,SERVICE_ROLE=dispatcher,SCHEDULER_OIDC_SERVICE_ACCOUNT=$(identity sched-invoker),CLOUD_TASKS_CRAWL_TARGET_URL=$HTTP_URL/tasks/crawl,CLOUD_TASKS_CRAWL_OIDC_SERVICE_ACCOUNT=$(identity crawl-invoker),CLOUD_TASKS_CRAWL_OIDC_AUDIENCE=$HTTP_URL,CLOUD_TASKS_CRAWL_BROWSER_TARGET_URL=$BROWSER_URL/tasks/crawl,CLOUD_TASKS_CRAWL_BROWSER_OIDC_SERVICE_ACCOUNT=$(identity browser-invoker),CLOUD_TASKS_CRAWL_BROWSER_OIDC_AUDIENCE=$BROWSER_URL,CLOUD_TASKS_NOTIFICATION_TARGET_URL=$NOTIFY_URL/tasks/notification,CLOUD_TASKS_NOTIFICATION_OIDC_SERVICE_ACCOUNT=$(identity notify-invoker),CLOUD_TASKS_NOTIFICATION_OIDC_AUDIENCE=$NOTIFY_URL" \
  --set-secrets="$db_secret"
DISPATCHER_URL=$(url dispatcher)
gc run services update ${service_prefix}-dispatcher --region="$REGION" \
  --update-env-vars="SCHEDULER_OIDC_AUDIENCE=$DISPATCHER_URL,DISPATCHER_URL=$DISPATCHER_URL"
allow dispatcher sched-invoker

# 4. Create/update Cloud Scheduler jobs in America/New_York (paused until old VM triggers are disabled!)
upsert_job() {
  local name="$1" cron="$2" path="$3"
  local action=create header_flag=--headers
  gc scheduler jobs describe "$name" --location="$REGION" >/dev/null 2>&1 && { action=update; header_flag=--update-headers; }
  gc scheduler jobs "$action" http "$name" --location="$REGION" \
    --schedule="$cron" --time-zone="America/New_York" \
    --uri="${DISPATCHER_URL}${path}" --http-method=POST \
    "$header_flag"="Content-Type=application/json" --message-body='{}' \
    --oidc-service-account-email="$(identity sched-invoker)" \
    --oidc-token-audience="$DISPATCHER_URL" \
    --attempt-deadline=240s --max-retry-attempts=3
  gc scheduler jobs pause "$name" --location="$REGION"
}

upsert_job ${service_prefix}-crawl-even "0 0-22/2 * * *" "/scheduler/dispatch/crawl"
upsert_job ${service_prefix}-digest-odd "0 1-23/2 * * *" "/scheduler/dispatch/digest"
upsert_job ${service_prefix}-pending-recovery "*/15 * * * *" "/scheduler/dispatch/recovery"

echo "Deployed $service_prefix scheduler & workers (Cloud Scheduler jobs are PAUSED; run cutover.sh after disabling old VM triggers)."
