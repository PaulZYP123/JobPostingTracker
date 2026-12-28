# Task 11 manual checks (real-life cases)

Step 5 sandbox results are recorded below. See the staging execution log below for verified checks and remaining work. Run these checks against isolated staging databases (`v6_staging_jobs`, `v6_staging_sites`, `v6_staging_users`, `v6_staging_queues`), private Redis, dedicated staging Cloud Tasks queues (`v6-staging-crawl`, `v6-staging-crawl-browser`, `v6-staging-notification`), private Cloud Run services (`v6-stg-dispatcher`, `v6-stg-crawl-http`, `v6-stg-crawl-browser`, `v6-stg-notification`), real Cloud Scheduler jobs in `America/New_York`, live public career sites, and a test mailbox you control. Never log OIDC tokens, secrets, cookies, or email contents.

## Prerequisites

1. Follow `backend/services/scheduler/cloudrun/README.md` to run `./provision.sh`, `./build.sh`, and `./deploy.sh` with pinned immutable image digests (`@sha256:`) for both the slim HTTP worker image and the Chromium browser worker image. Keep all 3 staging Cloud Scheduler jobs **paused** initially (verify the state after deployment).
2. Seed the isolated staging catalog with real public career sites covering HTTP and Chromium paths plus an explicitly empty site:
   - **Mozilla** (`https://job-boards.greenhouse.io/mozilla`) — ATS API (`crawl_http`)
   - **Python.org** (`https://www.python.org/jobs/`) — structured feed / self-hosted HTML (`crawl_http`)
   - **A live JS-rendered board** (e.g., an active SPA career page with a saved `render: true` blueprint, or a live site requiring Chromium discovery) — routed to `crawl_browser`
   - **An unreachable/unsafe test entry** (e.g., `http://127.0.0.1/careers` in a disposable staging row) — verifies immediate site-validation rejection before blueprint lookup
3. Seed at least two staging subscribers: one active opted-in user (`notification_turned_on = true`) following Mozilla and Python.org, one opted-out user (`notification_turned_on = false`), and one inactive user (`is_active = false`).

## Real-life manual test cases

1. **Cloud Scheduler triggers, `America/New_York` DST transitions, duplicate dispatches, and pending-work recovery.**
   - Inspect the 3 Cloud Scheduler jobs (`v6-stg-crawl-even` on `0 0-22/2 * * *`, `v6-stg-digest-odd` on `0 1-23/2 * * *`, `v6-stg-pending-recovery` on `*/15 * * * *`, all with `--time-zone=America/New_York` and OIDC auth targeting `v6-stg-dispatcher`). Confirm `GET /health` on `v6-stg-dispatcher` reports `service_role: "dispatcher"` and `background_scheduler_enabled: false`.
   - Invoke `v6-stg-crawl-even` twice for the same even-hour slot (e.g., via `gcloud scheduler jobs run` or authenticated `POST /scheduler/dispatch/crawl` with the same `X-CloudScheduler-ScheduleTime`). Verify `schedule_triggers` persists the slot before dispatch, the first run enqueues one task per active company, and the second run returns `deduplicated: true, enqueued_new: 0`.
   - Verify DST handling against `v6-stg-dispatcher` using real `America/New_York` transition timestamps in `X-CloudScheduler-ScheduleTime`:
     - **Spring-forward (`2026-03-08`):** `05:00Z` (`00:00 EST` -> `2026-03-08-00`), `06:00Z` (`01:00 EST` -> `2026-03-08-01`), `07:00Z` (`03:00 EDT` -> `2026-03-08-03`), `08:00Z` (`04:00 EDT` -> `2026-03-08-04`). Confirm no `02:00` slot exists.
     - **Fall-back (`2026-11-01`):** invoke `POST /scheduler/dispatch/digest` with `2026-11-01T05:00:00Z` (`01:00 EDT`) and then `2026-11-01T06:00:00Z` (`01:00 EST`). Confirm both derive slot `2026-11-01-01` and the second call produces `deduplicated: true, enqueued_new: 0`.
   - Simulate a worker crash after persisting an unsent `pending_work` continuation row (temporarily revoke `roles/cloudtasks.enqueuer` or inject a fault during batch handoff, then restore permission). Run `v6-stg-pending-recovery` and verify it submits the missing continuation once with its deterministic task name and sets `pending_work.submitted_at`.

2. **Cloud Tasks OIDC authentication, deterministic task names, bounded retries, and parity with existing VM scheduler.**
   - Call `v6-stg-dispatcher`, `v6-stg-crawl-http`, `v6-stg-crawl-browser`, and `v6-stg-notification` without credentials, with the retired `X-CloudTasks-Token` header, and with each *other* queue's OIDC identity. Confirm `401`/`403` and zero database or queue changes. Confirm cross-role paths (e.g., `POST /tasks/notification` on `v6-stg-crawl-http`) return `404`.
   - Inspect live Cloud Tasks queue configs (`gcloud tasks queues describe`) for `v6-staging-crawl`, `v6-staging-crawl-browser`, and `v6-staging-notification`: confirm `maxAttempts=4`, `minBackoff=10s`, `maxBackoff=120s`, `maxDoublings=3`, `maxRetryDuration=600s`, `maxConcurrentDispatches=2` (or `1` on browser queue).
   - Submit the same deterministic task name twice to `v6-staging-crawl`; confirm Cloud Tasks returns `AlreadyExists` and only one task executes.
   - Trigger a transient failure (`CLOUD_TASKS_ALLOW_FAULT_INJECTION=true` on staging with `simulate_transient_failures=2`) and verify Cloud Tasks retries with backoff and succeeds on attempt 3 (`X-CloudTasks-TaskRetryCount: 2`); repeat with `simulate_transient_failures=4` and verify retries stop at `maxAttempts=4` and record `status='failed'` in `crawl_tasks`.
   - **Shadow parity check:** Run the existing VM scheduler in read-only/staging comparison mode against the same catalog and user snapshot, compare scheduled company IDs and opted-in user IDs against `v6-stg-dispatcher`, and record exact set equality before enabling live triggers.

3. **Crawler Worker lock lifecycle, site validation order, HTTP and Chromium cold starts from zero, concurrency=1, and resource telemetry.**
   - Confirm `v6-stg-crawl-http` and `v6-stg-crawl-browser` are scaled to **0 active instances** in Cloud Run Metrics before dispatching.
   - Dispatch **Mozilla** and **Python.org** to `v6-stg-crawl-http` and the live JS-rendered site to `v6-stg-crawl-browser`.
   - Verify in Cloud Logging and PostgreSQL:
     - First request on each worker logs `cold_start: true` and subsequent requests on the warm instance log `cold_start: false`.
     - For each crawl, the worker acquires `company_leases`, loads active job count and `companies.last_successful_job_count`, runs site validation before blueprint lookup (confirm the unsafe `127.0.0.1` row fails immediately, preserves active jobs, sets `human_review_needed = true`, and leaves `blueprints.fail_count` unchanged), and releases the company lock on **success**, **failure**, and **continuation** (`batch_page_limit=1` on a multi-page live board).
     - Test runtime browser handoff: dispatch a `render: true` company to `v6-stg-crawl-http` and verify it releases the lease, queues onto `v6-staging-crawl-browser`, and finishes on `v6-stg-crawl-browser` without Chromium in the HTTP image.
   - Send 2 simultaneous browser tasks to `v6-stg-crawl-browser` (`--concurrency=1`): confirm each instance handles at most 1 browser request at a time (`browser_concurrency.max_observed_concurrency == 1`), and record from Cloud Monitoring / structured logs:
     - `memory_rss_mb` and `browser_peak_rss_mb`
     - `queue_delay_seconds` (queue age from `X-CloudTasks-TaskETA`)
     - `db_connections` on Cloud SQL (`pg_stat_activity` count vs bounded `DB_POOL_SIZE=4` per service)
     - Cold-start and warm execution latency (`execution_duration_ms`).

4. **Disable old VM triggers before enabling Cloud Scheduler replacements, and verify full slot replay safety.**
   - Attempt `./cutover.sh enable-new` while the old VM scheduler trigger is still running; verify the script **refuses** to enable Cloud Scheduler jobs until the old trigger is disabled.
   - Run `./cutover.sh disable-old`, verify the VM scheduler process/cron is stopped and no new VM ticks appear in `schedule_triggers`, then run `./cutover.sh enable-new` to resume the 3 Cloud Scheduler jobs and verify `CLOUD_TASKS_AUTH_MODE=oidc` (shared token retired).
   - Observe one live even-hour crawl slot and one live odd-hour digest slot end-to-end:
     - Verify live jobs from Mozilla and Python.org are reconciled in PostgreSQL and the test mailbox receives 1 matching digest (opted-out user receives 0).
     - Replay the exact same crawl slot and digest slot at Cloud Scheduler AND replay a captured task payload to `/tasks/crawl` and `/tasks/notification`.
     - Confirm **zero duplicate job rows**, **zero duplicate emails** in the test mailbox, and unchanged `users.last_notified_at`.
   - Rehearse `./cutover.sh rollback` (pauses Cloud Scheduler jobs first, drains queues cleanly) and remove disposable staging test rows.

## Sandbox execution log for 2026-12-28 UTC

The disposable workspace used socket-only PostgreSQL 16, Uvicorn over Unix sockets, Chromium, live public websites and a temporary file outbox. The dispatcher used in-memory queues and local test identities for successful requests. No cloud resources, live VM triggers or external mailboxes were changed.

- [x] All seven Task 11 pytest cases passed, including recovery, parity, retry limits, browser handoff and lease release. The browser tests used Playwright with the installed Chromium headless shell.
- [x] The manual dispatcher run enqueued two companies and one eligible subscriber. Repeating either slot enqueued zero. Spring-forward produced local hours 00, 01, 03 and 04. The repeated fall-back hour produced one digest task in total.
- [x] All four local roles returned HTTP 200 on health checks and 401 on valid requests with absent credentials or the retired token. Uvicorn returned 503 with the previous browser command. Cloud Run concurrency and the browser semaphore remain set to one.
- [x] Direct live crawls returned 50 active Mozilla jobs and 20 Python.org jobs (partial coverage). A separate rendered Python.org blueprint returned 17. The unsafe loopback entry failed validation. All four leases were released.
- [x] Replaying each live-site task preserved row counts. The local outbox received one digest for the eligible subscriber across both deliveries. The replay preserved last_notified_at. Muted and inactive users received no tasks.
- [x] A local trigger marker and recording gcloud substitute verified refusal for active or unknown trigger state, ordered disable and resume, and rollback failure reporting when one pause failed.
- [ ] Verify the managed services, real OIDC identities, queue timing, private Redis, Cloud SQL and scale-from-zero telemetry, a JS-dependent board, an explicitly empty site, external mailbox delivery and actual staging cutover and rollback. The configured project lacked the four Task 11 services and the worker database and Resend secrets at inspection.

## Staging progress on 2026-12-28 UTC

In `jobalerts-vm-7429`, region `us-central1`, all seven local tests passed again. Only the staging runtime and invoker identities received grants. The live VM trigger stayed active.

- Created and verified all nine service accounts in `provision.sh`. The existing Redis instance reported READY. Worker connectivity remains untested.
- Created `v6_staging_jobs` and `v6_staging_queues` on `v6-staging-pg`. Confirmed the users and sites databases exist.
- Verified all three new queues have four attempts, 10–120 second backoff, three doublings and a 600 second retry duration. HTTP, browser and notification concurrency limits are 2, 1 and 2 respectively.
- Fixed the missing libatomic1 dependency before Playwright startup. Cloud Build `b1553319-deae-496e-94a5-1a9c28ba6251` succeeded. The initial build was superseded after Cloud Run exposed a missing Django dependency.

```bash
export PROJECT=jobalerts-vm-7429 REGION=us-central1 VERSION=v6-t11-outbox-03
export SQL_INSTANCE=jobalerts-vm-7429:us-central1:v6-staging-pg
export NETWORK=v6-staging SUBNET=v6-staging-central SKIP_EMAIL=1
export HTTP_IMAGE=us-central1-docker.pkg.dev/jobalerts-vm-7429/v6-staging/scheduler-workers@sha256:91d6e347c5436ec332b5a8c6466b8e0f26b7e0ec948ae964b58e60dbdbdef1e8
export BROWSER_IMAGE=us-central1-docker.pkg.dev/jobalerts-vm-7429/v6-staging/crawl-browser@sha256:5726e66effb1683b25de50e4328377540b633e81a830d20bd67695263b79882b
```

### Managed staging execution log

- Cloud Build 2062d671-381c-4e9f-89bf-32b9c27d9d40 published the final images above. Both images include a non-root startup check. Cloud SQL migration v6-stg-worker-migrate-2bnb7 succeeded. A temporary Cloud Run job using the HTTP worker identity passed a private Redis PING.
- Four private services returned 200 on authenticated health checks, with background scheduling off. Anonymous and retired-token probes returned 403. All 12 wrong invoker combinations were denied and four cross-role routes returned 404. Initial OIDC requests during IAM propagation returned 403 before all seven probes succeeded on retry.
- Signed dispatches produced spring hours 00, 01, 03 and 04 and one fall 01 slot. A duplicate Cloud Tasks name returned 409. Temporary Scheduler jobs copied the paused targets and ran fixed crawl, digest and recovery slots twice each. Each temporary job was deleted. Read-only VM selection logic matched the four dispatched companies and one opted-in user.
- The initial Mozilla fixture lacked max_pages. After correction a fresh slot persisted 129 Mozilla, 17 Python.org and 30 JS-rendered Linear jobs. Loopback was flagged for review with zero blueprint failures. Replaying tasks preserved all 176 distinct keys, one simulated digest and last_notified_at. Muted and inactive users had no delivery. No external email was sent.
- A simulated missing browser handoff recovered and completed. A live HTTP-to-browser handoff completed too. Separate Mozilla fixtures completed four batches with one page per batch and confirmed zero listings on an explicitly empty page after fixing the card selector.
- Cloud Tasks scheduled a fifth attempt with the configured 600-second retry duration. Dedicated workers now acknowledge terminal handled failures after recording failed status. The final probes succeeded on attempt three after two faults and stopped at four after four faults. Fault injection was removed. All 28 scheduler, notification and Task 11 tests passed.
- The first browser request took 6222 ms, followed by 2699 and 2818 ms. Queue delays were 0, 0 and 2 seconds. Peak Chromium RSS was 284.96 MiB. Worker RSS ranged from 205.82 to 234.90 MiB. Maximum observed concurrency was one. Telemetry reported two active jobs database connections and a pool limit of four. A warm HTTP crawl took 2177 ms with 191.51 MiB RSS and four seconds of queue delay.
- All queues drained and no leases or unsent work remained. Removed the seven fixture companies, three test users, eight test slots and associated records. Verified empty staging job and task tables. The live VM guard refused activation. The three New York schedules remain paused.

### Scale from zero, rollback and production switch on 2026-12-28 UTC

Cloud Monitoring reported both active and idle counts of zero at 01:20 UTC for the serving staging revisions (HTTP 00005-bmx, Chromium 00004-rhn). The temporary VM service used SchedulerService.tick against an empty staging catalog and in-memory delivery. The guard refused activation while it ran. After stopping that service, the real three staging schedules were resumed. Manual runs of the enabled Scheduler jobs dispatched the upcoming New York hour keys (22 crawl, 21 digest).

| Worker | First crawl | Queue delay | Memory |
| --- | ---: | ---: | ---: |
| HTTP, Mozilla | 2,213 ms | 7 s | 184.81 MiB process RSS |
| Chromium, Linear | 7,013 ms | 7 s | 239.73 MiB browser peak RSS |

Both workers logged cold_start=true. The warm Python.org crawl took 1,245 ms. Repeating the two Scheduler calls left three completed crawls, 176 distinct job keys and one simulated digest. Rollback paused all three staging schedules, verified empty queues and no outstanding work, then the isolated VM scheduler successfully ticked again. Removed all temporary staging records and stopped the temporary service.

The production dispatcher recognized the prior VM's completed 19 digest and 20 crawl keys and logged deduplicated=true and enqueued_new=0 for both. Five old and new queues were empty before the switch. The guard refused activation with the old service active. At approximately 01:23 UTC the production jobalerts-scheduler unit was stopped and disabled before enabling the three v6-prod schedules. Staging remains paused.

Production uses the existing jobalerts-pg databases and current Gmail SMTP account. A temporary notification job authenticated over TLS without sending mail and was deleted. No Resend configuration was deployed. The four private service health checks passed with OIDC and background loops disabled. Their queue metadata fields returned permission denied because the runtime identities lack cloudtasks.queues.get. The signed-in operator lacks iam.roles.create. Queue configuration and state were verified directly with the operator account.

