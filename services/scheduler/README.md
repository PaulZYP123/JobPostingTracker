# Scheduler & Independent Queue Workers (V2 Step 5)

Implements Step 5 of the V2 Roadmap using durable MySQL InnoDB queues (`jobalerts_queues`):
- **Independent Queues**: `crawl_tasks` (1 task per subscribed company) and `notification_tasks` (1 task per user digest), claimed atomically via `SELECT ... FOR UPDATE SKIP LOCKED`.
- **Timezone-Aware Scheduling**: Fires company crawls at **09:00** and user digests at **10:00** in `SCHEDULER_TIMEZONE` (default `America/New_York`), deduplicated via `schedule_triggers`.
- **Non-Blocking Digests**: 10:00 a.m. digests immediately send available listings without waiting for slow crawls; late discoveries are automatically included in the next digest.
- **Fault Tolerance**: Bounded retries (`QUEUE_MAX_ATTEMPTS=3`) with exponential backoff, lease-expiry recovery for crashed/restarted workers, terminal `failed` dead-letter inspection (`/queues/dead-letter`), and manual requeue (`/queues/requeue/{queue}/{id}`).

## Endpoints (Port 8003)
- `GET /health`
- `POST /schedule/trigger-crawl`
- `POST /schedule/trigger-digest`
- `POST /workers/drain`
- `GET /queues/crawl` / `GET /queues/notification` / `GET /queues/dead-letter`
- `POST /queues/requeue/{queue_name}/{task_id}`
- `GET /schedule/triggers`
