# Scheduler & GCP Cloud Tasks Workers (V2 Step 5)

Implements Step 5 of the V2 Roadmap using **Google Cloud Tasks** for independent, durable task queues:
- **Independent GCP Cloud Tasks Queues** (`us-central1`):
  - `jobalerts-crawl-queue` → dispatches HTTP `POST` to `/tasks/crawl` (1 task per subscribed company, `max_attempts=3`, backoff `30s`–`300s`).
  - `jobalerts-notification-queue` → dispatches HTTP `POST` to `/tasks/notification` (1 task per active user digest, `max_attempts=3`, backoff `30s`–`300s`).
- **Authentication & Deduplication**:
  - Enqueues via VM metadata ADC (`google-cloud-tasks` SDK, zero static JSON keys).
  - Deterministic Cloud Tasks task names prevent duplicate enqueueing natively (`AlreadyExists`).
  - Shared `X-CloudTasks-Token` header protects `/tasks/crawl` and `/tasks/notification`.
- **Timezone-Aware Scheduling & Unix Timestamps**:
  - Defaults to **daily mode** (`09:00` crawl / `10:00` digest) in `SCHEDULER_TIMEZONE` (`America/New_York`); also supports optional **hourly mode** (`:55` crawl / `:59` digest).
  - All stored and returned timestamps (task audit records, trigger timestamps, user `last_notified_at`, job timestamps) use integer Unix epoch seconds.
  - Non-blocking digests deliver available results immediately and carry slow/late crawls into the next digest.

## Endpoints (Port 8003)
- `GET /health`
- `POST /schedule/trigger-crawl` / `POST /schedule/trigger-digest`
- `POST /tasks/crawl` / `POST /tasks/notification` *(GCP Cloud Tasks HTTP push targets)*
- `GET /queues/crawl` / `GET /queues/notification` / `GET /queues/dead-letter`
- `POST /queues/requeue/{queue_name}/{task_id}`
- `GET /schedule/triggers`
