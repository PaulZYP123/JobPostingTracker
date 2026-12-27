# Existing Tech Stack

The starting point is the V5 repository and its deployment notes. Confirm the live settings before cutover. The [V6 architecture](architecture.md) describes planned features, including reusable crawl blueprints and employment-type filters.

## Application and processing

| Function | Existing tech stack | Current behavior |
| --- | --- | --- |
| [Frontend](../../frontend/README.md) | React, TypeScript, Vite, Nginx | A VM serves the dashboard and proxies same-origin API requests. |
| [API gateway](../../backend/services/api-gateway/README.md) | Google Cloud API Gateway, OpenAPI, Django | The gateway authenticates to the Django adapter. Django checks browser sessions, permissions and CSRF tokens. |
| [Subscriptions and preferences](../../backend/services/crud-api/) | Django, Redis Streams, PostgreSQL | The adapter dispatches queued operations and waits for correlated replies. |
| [Company discovery](../../backend/services/agent/) | Python and model APIs | Discovery proposes or verifies a careers URL for a company. |
| [Crawler](../../backend/services/crawler/) | Python, HTTPX, HTML parsers and ATS adapters | Workers extract openings from supported sources and update job records. |
| [Email digest](../../backend/services/notification/README.md) | Python, Resend, SMTP or local outbox | Workers match subscriptions to jobs and track deliveries. |

## Data stores

| Store | Existing tech stack | Data to preserve |
| --- | --- | --- |
| [Application database](../V5%20%28second%20sprint%29/postgres_cloud_sql_migration.md) | Cloud SQL for PostgreSQL | Users, subscriptions, companies, jobs, task history and delivery records. |
| [Messaging](../V5%20%28second%20sprint%29/v5_redis_streams_and_cloud_tasks.md) | Redis Streams and Cloud Tasks | Outstanding requests, replies, pending deliveries and retry identities. Drain transient messages before retiring consumers. |
| Browser sessions | Django signed cookies | Preserve signing keys and cookie settings during the hosting move. Migrate session storage separately. |

## Scheduled jobs

The [scheduler](../../backend/services/scheduler/README.md) supports several crawl modes. Record the deployed mode and time zone before switching to the V6 cadence.

| Job | Existing trigger | V6 target in America/New_York |
| --- | --- | --- |
| Crawl dispatch | VM scheduler with configurable daily or hourly runs | Even hours, `0 */2 * * *` |
| Digest dispatch | VM scheduler on odd hours | Odd hours, `0 1-23/2 * * *` |
| Company discovery | User selects Add New | On demand |

# Planned Tech Stack

V6 uses request-driven services and scheduled tasks. Application instances can scale to zero between requests. PostgreSQL stores the state workers need to resume interrupted runs.

## Application and processing

| Function | Planned tech stack | Responsibility |
| --- | --- | --- |
| Frontend | Angular, TypeScript, RxJS, Angular Material and Nginx on Cloud Run | Serve the dashboard and proxy same-origin API requests. |
| API and subscriptions | Google Cloud API Gateway, OpenAPI, Django and Django REST Framework on Cloud Run | Authenticate requests and handle subscription and preference changes directly in Django. |
| Authentication | Google OAuth and Django database sessions | Link identities, check permissions and revoke sessions on sign-out. |
| Company discovery | Python workers on Cloud Run, OpenAI or Gemini | Find and verify careers URLs on demand. |
| Crawling | Cloud Run, HTTPX, Beautiful Soup, Pydantic and Playwright with Chromium | Execute saved blueprints, render pages when needed and verify inventory before reconciliation. |
| Blueprint generation | ATS templates, structured parsers and OpenAI or Gemini | Generate standard rules locally and use a model to propose or repair custom JSON rules. |
| Email digest | Python on Cloud Run and Resend | Match active listings, honor opt-outs and record accepted deliveries. |

## Data stores

| Store | Planned tech stack | Data and lifecycle |
| --- | --- | --- |
| Application and workflow state | PostgreSQL on Cloud SQL during migration, then Neon Serverless PostgreSQL | Preserve users, sessions, subscriptions, jobs, blueprint versions, leases, checkpoints and delivery records. Neon compute can suspend when idle. |
| Container images | Artifact Registry | Keep versioned images for deployment and rollback. |
| Credentials | Secret Manager | Store database credentials, signing keys and provider secrets with per-service access. |

## Scheduled jobs and queues

| Workflow | Planned tech stack | Trigger |
| --- | --- | --- |
| Crawl dispatch | Cloud Scheduler, Cloud Run and Cloud Tasks | Every even hour in `America/New_York`, enqueue one crawl per company. |
| Digest dispatch | Cloud Scheduler, Cloud Run and Cloud Tasks | Every odd hour in the same time zone, enqueue one digest per opted-in user. |
| Discovery and pagination | Cloud Tasks and private Cloud Run workers | Start discovery on user request and resume unfinished crawl batches under the original run ID. |
| Pending work recovery | Cloud Scheduler and Cloud Run | Periodically retry task submissions that workers recorded but could not send. |

## Operations

Cloud Run IAM and service accounts restrict access to private endpoints. Cloud Logging and Cloud Monitoring track service latency, queue age, crawl completeness, database connections and delivery failures.

# V6 Migration Plan

The goal is to retire the application VMs, persistent Redis consumers and provisioned database compute. Use **Cloud Run** for HTTP services, **Cloud Scheduler** for timed dispatch and **Cloud Tasks** for background work. Keep PostgreSQL compatibility. Move the application first, then migrate Cloud SQL to **Neon** if the database checks below pass.

The migration is complete when an incoming request or scheduled task can start each service from zero, work survives instance shutdown, and no VM or continuously running listener is required. Frequent traffic can keep compute active. Storage and other usage can still incur charges.

## 1. Container images, networking and permissions

1. **Package each workload.** Publish versioned images to Artifact Registry for the frontend proxy, Django API, dispatcher, discovery, crawler and email worker. Pin Chromium and its dependencies in the browser worker image. Keep the last working image digest for rollback.
2. **Separate access.** Expose the frontend publicly. Allow the gateway identity to invoke Django, the scheduler identity to invoke dispatch, and queue identities to invoke only their assigned workers. Use Cloud Tasks OIDC tokens and Cloud Run IAM. Retire the shared task header after old deliveries drain.
3. **Protect credentials.** Store database credentials, Django signing keys, OAuth secrets, model keys and Resend tokens in Secret Manager. Give each runtime identity only the secrets it needs. Keep staging queues, credentials and email recipients separate from production.
4. **Test access.** Verify a legitimate request succeeds and unauthenticated requests to private services fail. Test startup with no warm instances.

## 2. PostgreSQL and durable workflow state

Keep [Cloud SQL connected to Cloud Run](https://cloud.google.com/sql/docs/postgres/connect-run) for the first cutover. Apply backward-compatible migrations before routing traffic. Run schema migrations once per release through a controlled job.

| Durable record | Key | Recovery behavior |
| --- | --- | --- |
| Dispatch | Workflow and scheduled slot | A retry resumes missing tasks for the same slot. |
| Crawl run | Company and run ID | Track the pinned blueprint version, lease owner, expiry, checkpoint and verification status. |
| Staged jobs | Run ID and canonical job URL | Merge repeated pages without duplicating listings. |
| Blueprint | Company and version | Keep the last verified version available during repair. |
| Delivery | User and digest window | Persist the selected jobs, provider idempotency key and delivery result. |
| Pending work | Operation ID and batch number | Record task intent in the same transaction as its source change. Retry unsent entries on a scheduled sweep. |

Bound each service’s instance count and database pool so their combined maximum connections leave room for migrations and administration. Test concurrent crawls and dashboard reads before raising limits.

## 3. Frontend, gateway and subscriptions

Deploy the Angular rewrite separately from the backend cutover so either release can be rolled back independently.

1. **Port the dashboard.** Keep React available while building the [Angular dashboard](architecture.md#angular-dashboard) against the existing API. Port sign-in, subscriptions, company search and discovery, preference forms, notification controls and unsubscribe confirmation. Allow signed unsubscribe links to open without a dashboard session.
2. **Preserve the browser contract.** Serve the Angular CLI production build through Nginx on Cloud Run. Route client-side deep links to `index.html` while excluding API routes and static assets. Keep `/api/*` on the same origin and forward cookies, CSRF and idempotency headers to API Gateway.
3. **Remove the Redis round trip.** Point a staging [OpenAPI configuration](../../backend/services/api-gateway/openapi.yaml) at private Django on Cloud Run. Set the backend audience to the service URL. Call existing CRUD handlers directly within Django. Preserve ownership checks, status codes and duplicate-write protection.
4. **Move long operations off the request path.** Return an operation ID for company discovery. Queue the work, persist its status and let the dashboard fetch the result. Verify the proposed URL and check for an existing company before saving a subscription.
5. **Verify the dashboard.** Resolve the session once and load independent subscription and company requests in parallel. Test returning users, preference edits, notification toggles, CSRF rejection and access across accounts. Drain outstanding Redis replies before stopping the old consumers.

## 4. Authentication and sessions

Move Google sign-in separately from the infrastructure switch. Register the production callback URL and validate the OAuth response. Link identities by provider and subject. Require an authenticated account owner to confirm linking an existing account. Store sessions in PostgreSQL and revoke the session on logout. Test sign-in, account linking, expiry and logout across different instances.

## 5. Scheduled dispatch and queues

1. **Replace the scheduler loop.** Configure two authenticated Cloud Scheduler calls using the schedules above. Derive the slot from the scheduled time, with a documented policy of one run per local hour during daylight-saving changes. Persist the slot before dispatch.
2. **Reuse the existing queues.** Send one crawl per company to `jobalerts-crawl-queue` and one digest per opted-in user to `jobalerts-notification-queue`. Add a separate discovery queue. Use stable task names and durable completion records to handle duplicate deliveries.
3. **Bound each invocation.** Page through large dispatch lists and persist progress. Return success only after the batch or its pending work is durable. Compare company and user IDs against the old scheduler in a staging queue before enabling production triggers.

See [Cloud Scheduler authentication](https://cloud.google.com/scheduler/docs/http-target-auth) and [Cloud Tasks with Cloud Run](https://cloud.google.com/run/docs/triggering/using-tasks).

## 6. Crawler and blueprint discovery

1. **Acquire a company lease.** Atomically claim the run in PostgreSQL. Reject stale owners at commit and release the lease on completion or handoff. A replacement worker can resume after expiry.
2. **Execute the blueprint.** Validate the careers URL and approved hosts. Reuse the active blueprint or discover an ATS template, structured source or custom extraction rule. Use Chromium only when rendering is necessary. Give the model sanitized samples for custom rules and validate the returned JSON before a dry run.
3. **Continue pagination.** Save staged jobs, visited cursors, the next request and pending continuation together before the task deadline. Resume with the same run ID and blueprint version. A repeated cursor or failed page yields a partial result. An unfinished batch cannot close jobs.
4. **Verify and reconcile.** Compare unique jobs with source totals, paging evidence and prior inventory. Only `COMPLETE` can deactivate missing jobs. Preserve unseen jobs on partial results. Require explicit evidence for confirmed zero. Reject invalid output and flag repeated repair failures for review.
5. **Prove recovery.** Test an ATS board, a self-hosted listing, a JavaScript site and an explicitly empty board. Interrupt a multi-page run, replay its continuation and compare the final job IDs with an uninterrupted run.

### Scale crawler workers from zero

Use [Cloud Run autoscaling](https://cloud.google.com/run/docs/about-instance-autoscaling) with zero minimum instances. Start with the existing staging limit of two concurrent crawl deliveries. Give the browser worker one request per instance initially. Separate browser work into its own queue when it competes with lightweight crawls. Increase capacity only after measuring queue age, browser memory, database connections and per-site rate limits.

## 7. Email digest

1. **Build the digest.** Read committed active jobs matching company, title, location and employment type. Treat co-op and internship labels as equivalent. Use the previous 30 days for a first digest, then the last successful notification cutoff.
2. **Honor opt-outs.** Group jobs by company, include an unsubscribe link and recheck the notification setting immediately before delivery. Skip disabled users and empty digests.
3. **Handle retries.** Persist the delivery intent before calling Resend. Reuse the same payload and idempotency key on retry. Record acceptance and advance the notification cutoff together. Investigate uncertain sends outside the provider’s deduplication window before resending.
4. **Verify delivery.** Use a test mailbox to exercise unsubscribe after queueing, duplicate tasks and a crash after provider acceptance. Confirm that no duplicate digest arrives.

## 8. Move database compute to serverless PostgreSQL

Cloud SQL remains a provisioned cost during the transition. The proposed final database is [Neon with scale to zero](https://neon.com/docs/introduction/scale-to-zero). This adds a provider outside Google Cloud. Verify region, data residency, TLS, latency, backup retention and transfer costs before approving the move.

1. **Rehearse on a copy.** Restore a PostgreSQL export into an isolated branch. Check extensions, roles, sequences, indexes, JSONB blueprints and Django migrations. Compare row counts and representative subscription, job and delivery queries.
2. **Test cold starts.** Use pooled connections for request traffic and a direct connection for migrations. Let compute suspend, then run a dashboard request and scheduled batch. Check timeouts, transaction behavior and connection limits. Avoid idle database polling that prevents suspension.
3. **Switch writers once.** Pause dispatch, drain workers and briefly freeze writes. Take a final backup, restore the final dataset and verify counts and latest delivery timestamps. Switch the database secret for every service and confirm the old revisions cannot write before resuming.
4. **Protect rollback.** Keep Cloud SQL read-only through the rollback window. Before new writes, revert the connection secret if checks fail. After new writes, freeze writes again and reconcile the delta back to Cloud SQL before switching. Never run both databases as independent writers.

## 9. Monitoring and cutover

Use Cloud Logging and Cloud Monitoring to track request latency, cold starts, queue age, expired leases, partial inventories, failed repairs, duplicate deliveries and database connections. Include run and operation IDs in logs. Exclude tokens and email content.

| Stage | Required evidence | Rollback |
| --- | --- | --- |
| Angular frontend | Verify direct links, sign-in, search, saved preferences and unsubscribe against the same API as React. | Restore the React build without reverting backend services. |
| API | Same responses, authorization and subscription records on both paths | Route traffic to the prior revision and restore its consumers if needed. |
| Workers | Matching job IDs, safe retries and no real emails during shadow tests | Pause new queues and resume the old workers from recorded progress. |
| Schedules | One dispatch per slot and no duplicate digests across a full day | Disable new triggers before restarting the previous scheduler. |
| Database | Matching records, successful wake-up and a tested restore | Follow the database rollback procedure above. |

After a full daily cycle and a successful rollback rehearsal, retire the old VMs and Redis consumers. Remove Cloud SQL only after the rollback window and backup validation. Confirm all services scale down during an idle test.

The [V6 budget](Budget.md) still models VM hosting and Cloud SQL. Recalculate it using measured Cloud Run CPU and memory time, browser duration, database compute and storage, scheduled calls, queue operations, gateway traffic, logs, network transfer, model calls and email volume before production approval.
