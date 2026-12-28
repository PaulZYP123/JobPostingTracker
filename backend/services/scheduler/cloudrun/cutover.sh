#!/usr/bin/env bash
# Ordered cutover & rollback helper: ALWAYS disable old VM triggers before enabling Cloud Scheduler replacements.
set -euo pipefail
: "${PROJECT:?}" "${REGION:?}"

gc() { gcloud --project="$PROJECT" --quiet "$@"; }

case "${DEPLOY_TARGET:-staging}" in
  staging) prefix=v6-stg; queue_prefix=v6-staging ;;
  production)
    [[ "$PROJECT" == jobalerts-vm-7429 && "$REGION" == us-central1 ]]
    prefix=v6-prod; queue_prefix=v6-prod ;;
  *) exit 1 ;;
esac
JOBS=("$prefix-crawl-even" "$prefix-digest-odd" "$prefix-pending-recovery")
require_inactive() {
  if [[ -n "${OLD_TRIGGER_CHECK_CMD:-}" ]]; then
    # Custom checks return 0 for active, 1 for inactive, anything else for unknown.
    local status=0
    eval "$OLD_TRIGGER_CHECK_CMD" >/dev/null 2>&1 || status=$?
    if (( status == 1 )); then return 0; fi
  else
    local state
    if state=$(systemctl show --property=ActiveState --value jobalerts-scheduler) && [[ "$state" == inactive ]]; then
      return 0
    fi
  fi
  echo "REFUSED: Old VM scheduler trigger is still active or its state is unknown." >&2
  exit 1
}

pause_jobs() {
  local job failed=0
  for job in "${JOBS[@]}"; do
    if ! gc scheduler jobs pause "$job" --location="$REGION"; then
      # A partial activation can leave some jobs already paused.
      [[ "$(gc scheduler jobs describe "$job" --location="$REGION" --format='value(state)')" == PAUSED ]] || failed=1
    fi
  done
  return "$failed"
}

wait_for_drain() {
  local queue pending busy deadline=$((SECONDS + ${DRAIN_TIMEOUT_SECONDS:-660}))
  local queues=("${CLOUD_TASKS_CRAWL_QUEUE:-${queue_prefix}-crawl}"
                "${CLOUD_TASKS_CRAWL_BROWSER_QUEUE:-${queue_prefix}-crawl-browser}"
                "${CLOUD_TASKS_NOTIFICATION_QUEUE:-${queue_prefix}-notification}")
  while true; do
    busy=0
    for queue in "${queues[@]}"; do
      pending=$(gc tasks list --queue="$queue" --location="$REGION" --limit=1 --format='value(name)') || return 1
      if [[ -n "$pending" ]]; then busy=1; fi
    done
    if (( ! busy )); then return 0; fi
    if (( SECONDS >= deadline )); then return 1; fi
    sleep 5
  done
}

OLD_TRIGGER_DISABLE_CMD="${OLD_TRIGGER_DISABLE_CMD:-sudo systemctl disable --now jobalerts-scheduler}"

cmd="${1:-}"
case "$cmd" in
  disable-old)
    echo "Disabling legacy VM scheduler trigger..."
    eval "$OLD_TRIGGER_DISABLE_CMD"
    require_inactive
    echo "Legacy VM scheduler trigger disabled."
    ;;

  enable-new)
    require_inactive
    for job in "${JOBS[@]}"; do
      echo "Enabling Cloud Scheduler job: $job"
      if ! gc scheduler jobs resume "$job" --location="$REGION"; then
        echo "Activation failed. Pausing replacements." >&2
        pause_jobs || echo "Pause incomplete. Inspect all jobs before restoring the old trigger." >&2
        exit 1
      fi
    done
    echo "Cloud Scheduler replacements enabled (America/New_York)."
    ;;

  rollback)
    if ! pause_jobs || ! wait_for_drain; then
      echo "Rollback incomplete. Keep the legacy trigger disabled." >&2
      exit 1
    fi
    echo "All three schedules paused and queues empty. Check running workers before restoring the old trigger."
    ;;

  *)
    echo "Usage: $0 {disable-old|enable-new|rollback}" >&2
    exit 2
    ;;
esac
