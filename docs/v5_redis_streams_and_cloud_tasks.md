# V5 Redis Streams Adapter & Cloud Tasks Staging Configuration

This document specifies the V5 asynchronous processing architecture, error/retry coordination contract with **Teammate B** (frontend + Google Cloud API Gateway), write-idempotency guarantees, and **staging settings** for Redis Streams and Google Cloud Tasks.

---

## 1. Redis Request & Response Streams (Django HTTP Adapter)

### Topology & Data Flow

```text
Frontend (Nginx /api/*)
  -> Google Cloud API Gateway (deadline: 30.0s, mints OIDC ID token)
    -> Django HTTP Adapter (/gateway/* on jobalerts-vm:8002)
       1. Verifies Google OIDC ID token + Django session + CSRF
       2. Captures response cursor on `jobalerts:adapter:responses`
       3. XADD `jobalerts:adapter:requests` with unique `request_id`
       4. XREAD BLOCK on `jobalerts:adapter:responses` (timeout: 25.0s < 30.0s)
    <- Backend Stream Consumers (group `jobalerts-adapter-workers`)
       - XREADGROUP + periodic XAUTOCLAIM (recovers stalled entries after 30s idle)
       - Executes operations concurrently (out-of-order completion supported)
       - Enforces atomic write idempotency (Redis `SET NX EX` + SHA-256 fingerprint)
       - XADD correlated result (same `request_id`) to `jobalerts:adapter:responses`
       - XACK entry on `jobalerts:adapter:requests`
```

### Staging Redis & Adapter Settings (`jobalerts-vm` `.env`)

| Setting | Staging Value | Purpose / Rationale |
| --- | --- | --- |
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | Redis 7 bound strictly to loopback (`127.0.0.1`), 64 MB memory cap |
| `REDIS_REQUEST_STREAM` | `jobalerts:adapter:requests` | Queued operations published by the Django HTTP adapter |
| `REDIS_RESPONSE_STREAM` | `jobalerts:adapter:responses` | Correlated HTTP responses published by backend stream consumers |
| `REDIS_CONSUMER_GROUP` | `jobalerts-adapter-workers` | Shared consumer group enabling concurrent & horizontally scaled workers |
| `REDIS_STREAM_MAXLEN` | `10000` | Approximate stream trim (`MAXLEN ~ 10000`) keeping Redis memory bounded |
| `REDIS_CLAIM_MIN_IDLE_MS` | `30000` | `XAUTOCLAIM` reclaims unacked entries idle >= 30 s after a consumer crash |
| `REDIS_CLAIM_INTERVAL_SECONDS` | `5.0` | Consumer polling interval for reclaiming stalled pending entries |
| `ADAPTER_EMBEDDED_WORKER` | `true` | Runs embedded `AdapterStreamWorker` inside Gunicorn for single-VM staging (`false` to run standalone workers exclusively) |
| `ADAPTER_WORKER_THREADS` | `4` | Concurrent worker threads per consumer process (supports out-of-order execution) |
| `GATEWAY_DEADLINE_SECONDS` | `30.0` | Matches `x-google-backend.deadline` in `services/api-gateway/openapi.yaml` |
| `ADAPTER_WAIT_TIMEOUT_SECONDS` | `25.0` | Strictly below gateway deadline (enforced in code: clamped `<= deadline - 1.0s`), giving a 5 s margin to return a clean `504` |

### Horizontal Scaling of Stream Consumers

For higher concurrency beyond staging's single-VM embedded worker, set `ADAPTER_EMBEDDED_WORKER=false` on the HTTP adapter or add dedicated consumer processes sharing consumer group `jobalerts-adapter-workers`:

```bash
PYTHONPATH=. .venv/bin/python services/crud-api/stream_worker.py
```

---

## 2. Write Idempotency & Safe Redelivery

All mutating operations (`POST`, `PATCH`, `PUT`, `DELETE`) flowing through `/gateway/*` are protected against duplicate execution:

1. **Client-supplied `X-Idempotency-Key`** (recommended on every retried write):
   - Scoped to `(actor_scope, HTTP method, path, X-Idempotency-Key)` so separate users can never collide or leak responses.
   - Worker computes a deterministic SHA-256 fingerprint over `(actor_user_id, is_staff, operation, method, path, path_params, body)`.
   - Uses atomic Redis `SET <key> '{"state":"in_progress","fingerprint":...}' NX EX 60`:
     - **First delivery**: acquires claim, executes handler once, stores completed result (`TTL = 86400s` / 24h) for any `< 500` status code, and returns normal status (`201`/`200`/etc.).
     - **Repeat delivery (same payload)**: returns exact original status & body with header `X-Idempotent-Replay: true` (does **not** re-execute DB write or fail with `409`).
     - **Concurrent duplicate while first write is in flight**: waits briefly (`2.0s`) for completion and replays transparently; if still running, returns `409` (`error_code: "idempotency_in_progress"`, `retryable: true`, `Retry-After: 1`).
     - **Same key reused with a different payload**: returns `409` (`error_code: "idempotency_conflict"`, `retryable: false`).
     - **Transient `5xx` worker error**: releases the in-progress lock (not cached) so a subsequent retry executes cleanly.
2. **Stream-level `XAUTOCLAIM` redelivery (no client key)**:
   - Writes without `X-Idempotency-Key` still deduplicate on `stream:<request_id>`, preventing double execution if a consumer crashes after DB commit and before `XACK`.

---

## 3. Error & Retry Coordination Contract with Teammate B

Every `/gateway/*` response includes `X-Request-ID` (echoing the client header when provided, or generating `req_<hex>`). Error responses preserve `detail` and include machine-readable fields (`error_code`, `retryable`, `request_id`) and headers (`X-Retryable`, `Retry-After`).

| HTTP Status | `error_code` | `retryable` | Headers | Teammate B Frontend / Client Action |
| --- | --- | --- | --- | --- |
| `200` / `201` | — | — | `X-Request-ID`, optional `X-Idempotent-Replay: true` | Accept response as authoritative. |
| `400` / `422` | *(DRF validation)* | `false` | `X-Request-ID`, `X-Retryable: false` | **Do not retry.** Show validation feedback to user. |
| `401` | `gateway_auth_failed` | `false` | `X-Request-ID`, `X-Retryable: false` | **Do not retry.** Gateway OIDC token missing/invalid (ops misconfiguration). |
| `403` | `csrf_failed` / permission | `false` | `X-Request-ID`, `X-Retryable: false` | Refresh CSRF via `GET /api/v1/auth/csrf` if CSRF failed; do not blind-retry permission denials. |
| `404` | *(not found)* | `false` | `X-Request-ID`, `X-Retryable: false` | **Do not retry.** Handle missing resource in UI. |
| `409` | `idempotency_conflict` | `false` | `X-Request-ID`, `X-Retryable: false` | **Do not retry with same key.** Generate a fresh UUID `X-Idempotency-Key` for distinct payloads. |
| `409` | `idempotency_in_progress` | `true` | `X-Request-ID`, `X-Retryable: true`, `Retry-After: 1` | Retry after `Retry-After` using the **same** `X-Idempotency-Key`. |
| `503` | `stream_broker_unavailable` | `true` | `X-Request-ID`, `X-Retryable: true`, `Retry-After: 2` | Retry with capped exponential backoff + jitter (max 2–3 attempts). Keep the same `X-Idempotency-Key` on writes. |
| `504` | `adapter_timeout` | `true` | `X-Request-ID`, `X-Retryable: true`, `Retry-After: 2` | Returned at `25.0s` (5 s before API Gateway's `30.0s` deadline). Safe to retry reads, and safe to retry writes **only** with the same `X-Idempotency-Key`. |
| `500` | `backend_worker_error` | `true` | `X-Request-ID`, `X-Retryable: true`, `Retry-After: 2` | Retry at most once/twice with backoff + same `X-Idempotency-Key`; surface `request_id` for debugging. |

### Frontend Retry Rules Agreed for Teammate B

- **Company typeahead search (`GET /api/v1/companies?q=...`)**: keep the V5 **200 ms** debounce/retry on transient failures; cancel stale in-flight requests with `AbortController`.
- **Write mutations (`POST`/`PATCH`/`DELETE`)**: always generate one UUIDv4 `X-Idempotency-Key` per user action and reuse that exact key across retries on `503`, `504`, `500`, network timeout, or `409 idempotency_in_progress`.
- **Never retry** `400`, `401`, `403`, `404`, `422`, or `409 idempotency_conflict`.

---

## 4. Google Cloud Tasks Staging Settings (Crawl & Digest Workers)

Applied via `scripts/configure_cloud_tasks_staging.sh` against project `jobalerts-vm-7429` (`us-central1`).

### Queue Configuration Matrix

| Parameter | `jobalerts-crawl-queue` (Staging) | `jobalerts-notification-queue` (Staging) | Staging Sizing Rationale |
| --- | --- | --- | --- |
| **Target Endpoint** | `POST http://34.42.168.179:8003/tasks/crawl` | `POST http://34.42.168.179:8003/tasks/notification` | Authenticated via `X-CloudTasks-Token` (unauthorized requests rejected with `401`) |
| **`maxDispatchesPerSecond`** | `1.0` | `2.0` | Crawl: polite pacing to ATS APIs & smooth CPU/RAM on `e2-micro`. Digest: matches Resend's 2 req/s API rate limit & avoids SMTP throttling |
| **`maxConcurrentDispatches`** | `2` | `3` | Keeps total concurrent worker DB connections well within Cloud SQL `db-f1-micro` (~25 conn limit) and `e2-micro` RAM |
| **`maxBurstSize`** | *(Cloud Tasks auto: 10)* | *(Cloud Tasks auto: 10)* | Controlled by Cloud Tasks from dispatch rate |
| **`maxAttempts`** | `4` *(1 initial + 3 retries)* | `4` *(1 initial + 3 retries)* | Synced with `QUEUE_MAX_ATTEMPTS=4` in `.env` |
| **`minBackoff`** | `10s` | `10s` | Fast recovery on transient 503s and practical live retry verification in staging |
| **`maxBackoff`** | `120s` | `120s` | Upper bound on retry spacing |
| **`maxDoublings`** | `3` | `3` | Retry schedule: `+10s -> +20s -> +40s` (~70s total retry span) |
| **`maxRetryDuration`** | `600s` (10 min) | `600s` (10 min) | Prevents permanently broken tasks from spilling into the next hourly crawl/digest slot |
| **Per-Task `dispatch_deadline`** | `300s` (5 min) | `120s` (2 min) | Set on each `Task` via `CLOUD_TASKS_*_DISPATCH_DEADLINE_SECONDS` so stalled HTTP workers fail fast |
| **`logSamplingRatio`** | `1.0` (100%) | `1.0` (100%) | Full dispatch/retry visibility in Cloud Logging during staging |

### Worker Retry & Duplicate-Side-Effect Safety

- **Authentication**: Both `/tasks/crawl` and `/tasks/notification` fail closed (`401 Unauthorized`) on missing or invalid `X-CloudTasks-Token`.
- **Crawl retry safety**:
  - `CrawlerService` upserts jobs by `UNIQUE(company_id, unique_key)` so retried crawls never create duplicate job rows.
  - Failed crawls (`HTTP 503`) do **not** deactivate previously active postings and keep `crawl_tasks.status='pending'` until `maxAttempts` is reached.
  - Redeliveries of an already-completed `task_key` short-circuit with `200 OK` (`status: "skipped_already_completed"`, `deduplicated: true`).
- **Digest retry safety**:
  - `NotificationService` persists per-digest (`digest_id`) and per-job delivery state before/after provider send.
  - Retrying a completed digest returns `200 OK` (`delivery_status: "skipped_already_sent"`) without resending email.
  - Ambiguous sends return `202 Accepted` (`ambiguous_stopped`) so Cloud Tasks does **not** blindly double-email; only definite pre-send failures return `503` to trigger backoff retries.

### Applying or Inspecting Staging Queue Settings

```bash
# Apply documented staging rate limits, concurrency, retries, and logging
bash scripts/configure_cloud_tasks_staging.sh

# Inspect live queue settings via scheduler health endpoint
curl -s http://127.0.0.1:8003/health
```

---

## 5. Observed Staging Verification Baseline (`jobalerts-vm` + Cloud SQL + Redis 7)

Verified end-to-end against live Google Cloud API Gateway (`https://jobalerts-gateway-nyqv69p.uc.gateway.dev`), `jobalerts-frontend-vm` Nginx proxy (`http://34.70.78.78`), Redis 7 (`127.0.0.1:6379`), Google Cloud Tasks (`us-central1`), and Cloud SQL PostgreSQL 16 (`jobalerts-pg`):

- **Automated Test Suite**: `28/28 passed` (`manage.py check`: 0 issues) covering CRUD, PostgreSQL, notifications, V5 Gateway OIDC + session/CSRF + Redis Streams out-of-order correlation + distributed idempotency (`201` replay / `409` conflict / concurrent dedupe / `XAUTOCLAIM` recovery / `504` timeout / `503` broker outage), and Cloud Tasks auth + bounded retries + duplicate-skip safety.
- **Live Gateway + Redis Streams**:
  - Out-of-order concurrent requests (`stage_slow_A` 1000 ms vs `stage_fast_B` 0 ms): `stage_fast_B` (`stripe`) completed **946 ms ahead** of `stage_slow_A` (`google`), each preserving its own `X-Request-ID`.
  - Write redelivery with identical `X-Idempotency-Key`: `201 Created` → `201 Created` + `X-Idempotent-Replay: true` (1 DB row created).
  - Reusing the same `X-Idempotency-Key` with a different payload: `409 Conflict` + `error_code: "idempotency_conflict"` + `X-Retryable: false`.
  - Redis Streams state after verification: `XLEN requests == XLEN responses == 36`, consumer group `jobalerts-adapter-workers` at `pending: 0`, `lag: 0`.
- **Live Cloud Tasks Auth, Batch Concurrency, Rate Limit & Forced Retry**:
  - Unauthorized requests to `POST /tasks/crawl` (no token) and `POST /tasks/notification` (wrong token): both rejected with **`401 Unauthorized`**.
  - Authenticated 3-task crawl batch (`google`, `stripe-ok`, `stripe-retry` with forced `503` on attempt 0) + 1 notification task:
    - Queue delay on healthy tasks: `0s` (`google`), `1s` (`stripe-ok`, paced by `maxDispatchesPerSecond=1.0`), `2s` (`stripe-retry`, held until slot freed under `maxConcurrentDispatches=2`).
    - Task execution durations: `1313 ms` (`stripe-ok`), `3383 ms` (`google`), `651 ms` (`stripe-retry` on attempt 1).
    - Forced `503 Service Unavailable` on attempt 0 (`19:32:20`) retried automatically by Cloud Tasks at `19:32:30` (**10 s exact `minBackoff`**) with `retry=1` and succeeded (`200 OK`, `attempts=2`).
    - Cloud SQL PostgreSQL row counts before/after batch + forced retry: `google=(37, 0 dupes) -> (37, 0 dupes)`, `stripe=(750, 0 dupes) -> (750, 0 dupes)` — **zero duplicate side effects**.

