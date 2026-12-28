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
| Browser sessions | Django session cookie | Check the deployed session backend against the [API contract](../../frontend/API.md). Preserve signing keys and cookie settings during the hosting move. |

## Scheduled jobs

The [scheduler](../../backend/services/scheduler/README.md) supports several crawl modes. Record the deployed mode and time zone before switching to the V6 cadence.

| Job | Existing trigger | V6 target in America/New_York |
| --- | --- | --- |
| Crawl dispatch | VM scheduler with configurable daily or hourly runs | Even hours, `0 */2 * * *` |
| Digest dispatch | VM scheduler on odd hours | Odd hours, `0 1-23/2 * * *` |
| Company discovery | User selects Add New | On demand |

# Planned Tech Stack

Cloud Run hosts HTTP services and task workers. Keep Cloud SQL for PostgreSQL and a private Redis service with continuously running CRUD consumers. The [budget](Budget.md) assumes Redis and those consumers share the existing VM. Verify capacity before cutover.

## Application and processing

| Function | Planned tech stack | Responsibility |
| --- | --- | --- |
| Frontend | Angular, TypeScript, RxJS, Angular Material and Nginx on Cloud Run | Serve the dashboard and proxy same-origin API requests. |
| API and subscriptions | Google Cloud API Gateway, OpenAPI, Django and Django REST Framework on Cloud Run | Handle authentication in Django. Authorize business requests and correlate Redis Streams replies by request ID. |
| Authentication | Google OAuth and Django database sessions | Link identities, check permissions and revoke sessions on sign-out. |
| Company discovery | Python workers on Cloud Run, OpenAI or Gemini | Find and verify careers URLs on demand. |
| Crawling | Cloud Run, HTTPX, Beautiful Soup, Pydantic and Playwright with Chromium | Execute saved blueprints, render pages when needed and verify inventory before reconciliation. |
| Blueprint generation | ATS templates, structured parsers and OpenAI or Gemini | Generate standard rules locally and use a model to propose or repair custom JSON rules. |
| Email digest | Python on Cloud Run and Resend | Match active listings, honor opt-outs and record accepted deliveries. |

## Data stores

| Store | Planned tech stack | Data and lifecycle |
| --- | --- | --- |
| Application and workflow state | PostgreSQL on Cloud SQL | Preserve identities, sessions, subscriptions, jobs, blueprint versions, leases, staged rows and delivery records. |
| Messaging and pagination | Private Redis | Separate request and response streams. Store the next request and seen IDs by run ID with expiry and cleanup. |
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

Move the HTTP and scheduled workloads independently. Keep one database writer path per operation and preserve the Redis request and response contract. Rehearse each rollback in staging before moving production traffic.

## 1. Container images, networking and permissions

1. **Package each workload.** Publish versioned images to Artifact Registry for the frontend proxy, Django API, dispatcher, discovery, crawler and email worker. Pin Chromium and its dependencies in the browser worker image. Keep the last working image digest for rollback.
2. **Separate access.** Expose the frontend publicly. Allow the gateway identity to invoke Django, the scheduler identity to invoke dispatch, and queue identities to invoke only their assigned workers. Use Cloud Tasks OIDC tokens and Cloud Run IAM. Retire the shared task header after old deliveries drain.
3. **Protect credentials.** Store database credentials, Django signing keys, OAuth secrets, model keys and Resend tokens in Secret Manager. Give each runtime identity only the secrets it needs. Keep staging queues, credentials and email recipients separate from production.
4. **Test access.** Verify a legitimate request succeeds and unauthenticated requests to private services fail. Test startup with no warm instances.

## 2. PostgreSQL and durable workflow state

Keep [Cloud SQL connected to Cloud Run](https://cloud.google.com/sql/docs/postgres/connect-run) throughout the migration. Apply backward-compatible migrations before routing traffic. Run schema migrations once per release through a controlled job.

| Durable record | Key | Recovery behavior |
| --- | --- | --- |
| Dispatch | Workflow and scheduled slot | A retry resumes missing tasks for the same slot. |
| Crawl run | Company and run ID | Track the pinned blueprint version, lease owner, expiry, batch number and verification status. |
| Staged jobs | Run ID and canonical job URL | Merge repeated pages without duplicating listings. |
| Blueprint | Company and version | Keep the last verified version available during repair. |
| Delivery | User and digest window | Persist the selected jobs, provider idempotency key and delivery result. |
| Pending work | Operation ID and batch number | Record task intent in the same transaction as its source change. Retry unsent entries on a scheduled sweep. |

Bound each service’s instance count and database pool so their combined maximum connections leave room for migrations and administration. Test concurrent crawls and dashboard reads before raising limits.

## 3. Frontend, gateway and subscriptions

Deploy the Angular rewrite separately from the backend cutover so either release can be rolled back independently.

1. **Port the dashboard.** Keep React available while building the [Angular dashboard](architecture.md#angular-dashboard) against the existing API. Port sign-in, subscriptions, company search and discovery, preference forms, notification controls and unsubscribe confirmation. Allow signed unsubscribe links to open without a dashboard session.
2. **Preserve the browser contract.** Serve the Angular CLI production build through Nginx on Cloud Run. Route client-side deep links to `index.html` while excluding API routes and static assets. Keep `/api/*` on the same origin and forward cookies, CSRF and idempotency headers to API Gateway.
3. **Preserve Redis routing.** Point the staging [OpenAPI configuration](../../backend/services/api-gateway/openapi.yaml) at private Django on Cloud Run. Configure private network access to Redis. Reject unauthorized calls with 401 or 403 before dispatch. Send the request ID and server-derived actor context to the request stream. Consumers check ownership and write replies to the response stream. Match replies by ID within the gateway deadline. Test concurrent callers, timeouts and idempotent retries.
4. **Move long operations off the request path.** Return an operation ID for company discovery. Queue the work, persist its status and let the dashboard fetch the result. Accept manual input or an Agent A suggestion. Agent B verifies the company and site. Offer correction on failure and reuse an existing record before creating a new one.
5. **Preserve [parallel dashboard loading](LaggingSolution.md).** Start one session lookup alongside the company catalog. Show the restored user immediately and load subscriptions only for that user. Filter by company ID once both lists arrive. Test both completion orders, sign-out, preference edits, notification toggles and CSRF rejection.

## 4. Authentication and sessions

Verify the deployed Google sign-in flow against the [authentication design](architecture.md#authentication). Validate the Google ID token and reject expired or invalid tokens. Look up or create the account by provider and subject. Require owner confirmation before linking an existing account. Store sessions in PostgreSQL, restore the user from the session cookie and revoke the session and clear the cookie on logout. Test across instances.

## 5. Scheduled dispatch and queues

1. **Replace the scheduler loop.** Configure authenticated Cloud Scheduler calls for the two schedules above and an hourly pending-work sweep. Derive the slot from the scheduled time, with a documented policy of one run per local hour during daylight-saving changes. Persist the slot before dispatch.
2. **Reuse the existing queues.** Send one crawl per company with company name, website, run ID and task type to `jobalerts-crawl-queue` and one digest per opted-in user to `jobalerts-notification-queue`. Add a separate discovery queue. Use stable task names and durable completion records to handle duplicate deliveries.
3. **Bound each invocation.** Page through large dispatch lists and persist progress. Return success only after the batch or its pending work is durable. Compare company and user IDs against the old scheduler in a staging queue before enabling production triggers.

See [Cloud Scheduler authentication](https://cloud.google.com/scheduler/docs/http-target-auth) and [Cloud Tasks with Cloud Run](https://cloud.google.com/run/docs/triggering/using-tasks).

## 6. Crawler and blueprint discovery

1. **Acquire a company lease.** Atomically claim the run in PostgreSQL. Reject stale owners at commit and release the lease on completion or handoff. A replacement worker can resume after expiry.
2. **Validate and extract.** Load active jobs and crawl metadata. Reject unsafe URLs immediately. Follow the [site validation and blueprint rules](architecture.md#crawling) for three-second retries, review flags and failure counters. Validate schema, hosts and page limits before execution. When discovery is needed, prefer ATS templates, then structured sources, then sanitized samples for model-generated rules. Dry-run, paginate and verify before activation.
3. **Continue pagination.** Stage rows and pending work in Cloud SQL. Save the next request and seen IDs in Redis under the run ID before dispatching a continuation. Resume with the pinned blueprint version. If the checkpoint is missing or stale, replay from the start with deduplication. Never interpret lost progress as the end of a board.
4. **Verify and reconcile.** Compare unique jobs with required fields, URLs, source totals, paging evidence and prior counts. Only `COMPLETE` can deactivate missing jobs. Upsert valid `PARTIAL` rows and preserve unseen jobs. Record `CONFIRMED_EMPTY` only with explicit evidence and preserve existing jobs. On `INVALID`, skip inventory writes, deactivate the invalid blueprint and restart discovery. Commit valid job changes and crawl metadata together.
5. **Prove recovery.** Test an ATS board, a self-hosted listing, a JavaScript site and an explicitly empty board. Interrupt a multi-page run, replay its continuation and compare the final job IDs with an uninterrupted run.

### Scale crawler workers from zero

Use [Cloud Run autoscaling](https://cloud.google.com/run/docs/about-instance-autoscaling) with zero minimum instances. Start with the existing staging limit of two concurrent crawl deliveries. Give the browser worker one request per instance initially. Separate browser work into its own queue when it competes with lightweight crawls. Increase capacity only after measuring queue age, browser memory, database connections and per-site rate limits.

## 7. Email digest

1. **Build the digest.** Read committed active jobs matching company, title, location and employment type. Treat co-op and internship labels as equivalent. Use the previous 30 days for a first digest, then the last successful notification cutoff.
2. **Honor opt-outs.** Group jobs by company, include an unsubscribe link and recheck the notification setting immediately before delivery. Skip disabled users and empty digests.
3. **Handle retries.** Persist the delivery intent before calling Resend. Reuse the same payload and idempotency key on retry. Record acceptance and advance the notification cutoff together. Investigate uncertain sends outside the provider’s deduplication window before resending.
4. **Verify delivery.** Use a test mailbox to exercise unsubscribe after queueing, duplicate tasks and a crash after provider acceptance. Confirm that no duplicate digest arrives.

## 8. Cloud SQL and Redis recovery

Use the [Task 12 rehearsal](../../backend/test/V6/12/ManualTest/README.md) for the staging commands and evidence. Apply the additive users and sites migrations before starting the new consumers. Keep both `stream_write_receipts` tables during rollback. The previous revision can ignore them.

Each successful PostgreSQL CRUD write stores its response in the same database transaction as the primary mutation. A reclaimed request can reuse that response for 24 hours if the consumer died between commit and Redis completion. The receipt contains application data and needs the same access controls as the source tables. Expired receipts are removed in batches on successful writes. Treat older pending operations as requiring reconciliation before replay. Profile edits that also change subscriptions span separate databases. Verify both records after an interruption because the transaction covers only one database.

1. Restore a Cloud SQL backup to an isolated instance. Compare row counts, sequences, indexes, blueprint versions, active jobs, session records and delivery timestamps. Verify compatibility with the previous application revision.
2. Restart a consumer during a write. Reclaim pending messages, deduplicate the operation and verify the response reaches only its caller. Simulate Redis checkpoint expiry and compare the resumed crawl with a clean run.
3. Rehearse rollback by pausing dispatch, draining in-flight work and reverting application revisions against the compatible schema. Resume from recorded slots. For data loss, isolate writers and reconcile deliveries and changes since the backup before reopening writes.

## 9. Monitoring and cutover

Use Cloud Logging and Cloud Monitoring to track request latency, cold starts, queue age, expired leases, partial inventories, failed repairs, duplicate deliveries and database connections. Include run and operation IDs in logs. Exclude tokens and email content.

| Stage | Required evidence | Rollback |
| --- | --- | --- |
| Angular frontend | Verify direct links, sign-in, search, saved preferences and unsubscribe against the same API as React. | Restore the React build without reverting backend services. |
| API | Same responses, authorization and subscription records on both paths | Route traffic to the prior revision and restore its consumers if needed. |
| Workers | Matching job IDs, safe retries and no real emails during shadow tests | Pause new queues and resume the old workers from recorded progress. |
| Schedules | One dispatch per slot and no duplicate digests across a full day | Disable new triggers before restarting the previous scheduler. |
| Cloud SQL and Redis | Tested restore, pending message recovery and checkpoint replay | Pause dispatch and follow the recovery procedure above. |

After a full daily cycle and rollback rehearsal, retire superseded application processes only. Keep Redis, CRUD consumers and Cloud SQL available. Verify that idle HTTP and task services can scale down.

The [V6 budget](Budget.md) includes the retained VM and Cloud SQL. Recalculate it using measured Cloud Run CPU and memory time, browser duration, database compute and storage, scheduled calls, queue operations, gateway traffic, logs, network transfer, model calls and email volume before production approval.
