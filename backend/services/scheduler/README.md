# Scheduler & GCP Cloud Tasks Workers (V2 Step 5)

Implements Step 5 of the V2 Roadmap using **Google Cloud Tasks** for independent, durable task queues:
- **Independent GCP Cloud Tasks Queues** (`us-central1`, staging profile in `scripts/configure_cloud_tasks_staging.sh` and `docs/V5 (second sprint)/v5_redis_streams_and_cloud_tasks.md`):
  - `jobalerts-crawl-queue` → dispatches HTTP `POST` to `/tasks/crawl` (`maxDispatchesPerSecond=1.0`, `maxConcurrentDispatches=2`, `maxAttempts=4`, backoff `10s`–`120s`, `maxDoublings=3`, `maxRetryDuration=600s`, `dispatch_deadline=300s`).
  - `jobalerts-notification-queue` → dispatches HTTP `POST` to `/tasks/notification` (`maxDispatchesPerSecond=2.0`, `maxConcurrentDispatches=3`, `maxAttempts=4`, backoff `10s`–`120s`, `maxDoublings=3`, `maxRetryDuration=600s`, `dispatch_deadline=120s`).
- **Authentication & Deduplication**:
  - Enqueues via VM metadata ADC (`google-cloud-tasks` SDK, zero static JSON keys).
  - Deterministic Cloud Tasks task names prevent duplicate enqueueing natively (`AlreadyExists`).
  - Shared `X-CloudTasks-Token` header protects `/tasks/crawl` and `/tasks/notification`.
- **Timezone-Aware Scheduling & Unix Timestamps**:
  - Queue one digest per active subscriber at the first tick of every odd hour in `SCHEDULER_TIMEZONE` (default `America/New_York`). Task names and trigger records use the local date and hour, so restarts and a repeated daylight-saving hour reuse the same slot.
  - `SCHEDULER_MODE` controls crawls independently. The daily default crawls at 09:00 and hourly mode defaults to minute 55. The old `SCHEDULER_DIGEST_HOUR` and `SCHEDULER_DIGEST_MINUTE` settings no longer control digests.
  - All stored and returned timestamps (task audit records, trigger timestamps, user `last_notified_at`, job timestamps) use integer Unix epoch seconds.
  - Non-blocking digests deliver available results immediately and carry slow/late crawls into the next digest.

## Endpoints (Port 8003)
- `GET /health`
- `POST /schedule/trigger-crawl` / `POST /schedule/trigger-digest`
- `POST /tasks/crawl` / `POST /tasks/notification` *(GCP Cloud Tasks HTTP push targets)*
- `GET /queues/crawl` / `GET /queues/notification` / `GET /queues/dead-letter`
- `POST /queues/requeue/{queue_name}/{task_id}`
- `GET /schedule/triggers`

## V5 Even/Odd Cron Schedule (Default `SCHEDULER_MODE=even_odd`)
- **Crawls**: `0 0-22/2 * * *` (start of every even-numbered hour in `SCHEDULER_TIMEZONE`) from the Career Site database (`companies` where `is_active = TRUE`).
- **Digests**: `0 1-23/2 * * *` (start of every odd-numbered hour in `SCHEDULER_TIMEZONE`), one Cloud Task per active user with active subscriptions.
- **Deduplication**: `schedule_triggers` (`crawl:YYYY-MM-DD-HH`, `digest:YYYY-MM-DD-HH`) + deterministic Cloud Tasks task names prevent double-enqueueing on repeated ticks, restarts, and DST fall-back hours.
