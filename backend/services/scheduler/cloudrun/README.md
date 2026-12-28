# V6 Cloud Scheduler, Cloud Tasks & Cloud Run Workers

Packages and deploys the V6 scheduled dispatcher, slim HTTP crawler worker, pinned Chromium browser crawler worker, and email digest worker to Cloud Run with zero minimum instances (`--min=0`), OIDC authentication, bounded retries, and per-service IAM isolation.

## Architecture & Roles

| Cloud Run Service | `SERVICE_ROLE` | Image | Scale & Concurrency | Allowed Invoker |
| --- | --- | --- | --- | --- |
| `v6-stg-dispatcher` | `dispatcher` | `scheduler-workers` (slim) | `min=0, max=2, concurrency=2, 512Mi` | `v6-stg-sched-invoker` (Cloud Scheduler) |
| `v6-stg-crawl-http` | `crawl_http` | `scheduler-workers` (slim) | `min=0, max=2, concurrency=2, 512Mi` | `v6-stg-crawl-invoker` (`v6-staging-crawl`) |
| `v6-stg-crawl-browser` | `crawl_browser` | `crawl-browser` (Playwright + Chromium) | `min=0, max=2, concurrency=1, 2Gi, 2 vCPU` | `v6-stg-browser-invoker` (`v6-staging-crawl-browser`) |
| `v6-stg-notification` | `notification` | `scheduler-workers` (slim) | `min=0, max=2, concurrency=2, 512Mi` | `v6-stg-notify-invoker` (`v6-staging-notification`) |

- **No VM background polling loop:** Setting `SERVICE_ROLE != all` (and `SCHEDULER_DISABLE_BACKGROUND_LOOP=true`) disables the in-process polling thread.
- **OIDC-only authentication:** `CLOUD_TASKS_AUTH_MODE=oidc` rejects anonymous calls, retired `X-CloudTasks-Token` headers, and tokens minted by another queue's service account.
- **DST policy (`America/New_York`):** One run per local hour (`YYYY-MM-DD-HH`) derived from `X-CloudScheduler-ScheduleTime` and persisted in `schedule_triggers` before dispatch. Spring-forward skips the nonexistent `02:00` hour; fall-back maps both `01:00 EDT` and `01:00 EST` to the same `YYYY-MM-DD-01` slot so the second firing deduplicates.
- **Bounded Cloud SQL connections:** Each service sets `DB_POOL_SIZE=4` and `SCHEMA_MANAGED=1`. Schema DDL runs once per release via the `v6-stg-worker-migrate` Cloud Run Job.
- **Browser offloading:** Companies with active `render: true` blueprints route directly to `v6-staging-crawl-browser`. If `crawl_http` discovers a JS-rendered site at runtime, it releases the company lease, records `pending_work`, and hands off cleanly to `v6-staging-crawl-browser`.

## Release, Cutover & Rollback

1. Export `PROJECT`, `REGION`, `VERSION` (unique lowercase SHA), `SQL_INSTANCE`, `NETWORK`, `SUBNET`, `UNSUBSCRIBE_URL`, and `EMAIL_FROM` (a sender on the verified Resend domain).
2. Run `./provision.sh` once and populate Secret Manager versions (`v6-staging-worker-migrate-db`, `v6-staging-worker-db`, `v6-staging-redis`, `v6-staging-gemini`, `v6-staging-resend`, `v6-staging-unsubscribe`).
3. Run `./build.sh` and export the emitted `HTTP_IMAGE` and `BROWSER_IMAGE` immutable `@sha256:` digests.
4. Run `./deploy.sh`. All 3 Cloud Scheduler jobs (`v6-stg-crawl-even`, `v6-stg-digest-odd`, `v6-stg-pending-recovery`) are created **paused** to prevent overlap with legacy VM triggers.
5. Complete shadow parity and staging checks in `backend/test/V6/11/ManualTest/README.md`.
6. Cut over safely in order:
   - `./cutover.sh disable-old` (stops/disables the legacy VM scheduler trigger first)
   - `./cutover.sh enable-new` (refuses to run if the legacy trigger is still active; resumes the 3 Cloud Scheduler jobs)
7. Rollback: run `./cutover.sh rollback` to pause Cloud Scheduler jobs first, let in-flight Cloud Tasks drain, then revert Cloud Run revisions or re-enable the prior trigger.

### Staging with Gmail SMTP

To verify staging email delivery with the existing Gmail SMTP account instead of Resend, provision `v6-staging-smtp-{host,port,user,password,from}` secrets and export `STAGING_EMAIL_PROVIDER=smtp` and `UNSUBSCRIBE_URL` (the public staging API Gateway `/api/v1/unsubscribe` URL) before running `provision.sh` and `deploy.sh`. This mounts the dedicated staging SMTP secrets alongside `v6-staging-unsubscribe` while keeping `v6-stg-*` Cloud Scheduler jobs paused outside supervised tests.

### Staging without external email

For an isolated staging catalog with disposable subscribers, export `SKIP_EMAIL=1` before running both provision.sh and deploy.sh. This omits the Resend grant and deploys the notification worker without sender, provider or unsubscribe secrets. The existing file provider writes under `/tmp/outbox` on each instance. Files disappear when the instance stops. A successful simulated digest still advances database delivery state. Keep all three schedules paused outside supervised tests and never use real subscribers in this mode.

To enable delivery later, unset SKIP_EMAIL, configure the verified sender, unsubscribe URL and provider secrets, then rerun provisioning and deployment. Use fresh test slots and subscribers for delivery verification.

### Production with the existing SMTP sender

Use `DEPLOY_TARGET=production`, `PROJECT=jobalerts-vm-7429`, `REGION=us-central1` and `SQL_INSTANCE=jobalerts-vm-7429:us-central1:jobalerts-pg`. The deployment uses the existing production schema. It skips staging migrations. The validated release is recorded in `production-release.env`. This file contains image identifiers and non-secret settings only.

- `provision-production.sh` configures dedicated identities, queues and access to production secrets. The password, OpenAI key and SMTP values use Secret Manager version 1. Rotate by pinning and verifying a new version before retiring the old one. Keep the VM's loopback Redis address off Cloud Run. The production release persists pending work and checkpoints in PostgreSQL and uses the process-local cache fallback. Staging has private Redis.
- `build-smtp.sh` overlays the digest matching and message template from commit b329c83 on the pinned scheduler image. This keeps the deployed SMTP workflow while Resend is deferred. Review future notification changes before changing that pin. The HTTP and browser images are pinned by digest in the original build repository. Retain those digests for redeployment.
- `deploy.sh` pauses replacement schedules. For a running production release plan a maintenance window before running it again. Verify private access, SMTP login, database targets and the absence of pending legacy work. Run `cutover.sh disable-old` then `cutover.sh enable-new` with the production environment. Confirm the previous service stays disabled.
- For rollback, load the production environment and run `bash cutover.sh rollback`. This pauses all three schedules before polling the three queues. Check active leases, pending work, running crawls and any ambiguous SMTP outcomes. Restore the known working VM code and configuration before starting the previous service. The working tree may differ from the version the VM was running. Avoid forced production Scheduler calls, which can consume the next scheduled slot.
- Optional `queue-health.sh` requires an IAM role administrator to create a custom metadata-only role. The worker health response includes queue settings only when this permission is present.
