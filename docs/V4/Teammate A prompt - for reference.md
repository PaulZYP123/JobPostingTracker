# Teammate A prompt - for reference

Use these examples with the [V4 To Do list](ToDo.md) and [V4 architecture](architecture.md). The numbering follows Teammate A's task list. The queue, discovery, and digest examples include acceptance checks for retries and handoffs so the individual changes work together.

## 1. Send digests from the business email

**Example prompt**

> Update the notification service to send through Resend using a configurable address on our verified business domain. Reuse the existing provider interface, delivery states, and idempotency keys. Keep the local file outbox available for development. Document the required configuration and run tests with a fake provider.

**Example checking steps**

- Run the notification tests with a fake provider and confirm the configured address appears in the sender field.
- Send one staging digest to a designated test inbox. Check the visible sender, message body, links, and provider delivery status.
- Retry the same digest and confirm the recipient receives one message. Simulate a failed send and confirm the last notification time stays unchanged.

## 2. Refactor API endpoints from FastAPI/Uvicorn to Django

**Example prompt**

> Inventory the existing FastAPI routes and migrate their behavior to Django REST Framework. Cover users, companies, subscriptions, health, and the crawl-plan endpoint. Preserve the paths, response fields, validation, status codes, and pagination that existing clients rely on. Reuse the existing business logic where practical and coordinate the API contract with Teammate B.

**Example checking steps**

- Run equivalent requests against both implementations with the same fixture data. Compare responses for create, read, update, delete, validation failures, and missing records.
- Confirm existing clients can still use the routes they depend on, including any supported aliases.
- Start the application through the documented Django entry point and run a CRUD and crawl-plan smoke test.

## 3. Migrate the database to Google Cloud SQL

**Example prompt**

> Identify the database engine and schema used by the current environment. Prepare a migration to Cloud SQL using the same engine unless an engine conversion is explicitly in scope. Include connection configuration, schema and data migration, staging validation, and a cutover and rollback procedure. Keep credentials out of the repository and rehearse the migration against a staging copy.

**Example checking steps**

- Compare source and staging row counts and sampled records across users, subscriptions, companies, jobs, and digest history. Check foreign keys, uniqueness rules, timestamps, and character encoding.
- Run CRUD, crawl persistence, and digest selection against the staging database.
- Rehearse restoring the source backup or rolling back the connection change. Record the cutover steps and how to account for writes made during the cutover.

## 4. Configure the message queue to scale

**Example prompt**

> Review the Cloud Tasks dispatcher and worker endpoints. Configure discovery, crawl, and digest queues with deployment-specific project, region, queue names, and authenticated HTTPS worker URLs. Make concurrency, dispatch rates, and retry settings configurable per queue. Keep handlers safe when tasks are delivered again. Document the worker capacity and the queue settings used in staging.

**Example checking steps**

- Start the app with missing queue configuration and confirm it reports the missing values. Confirm a staging task reaches the staging worker.
- Send unauthenticated and authenticated requests to the staging worker endpoint. Confirm only the authorized request is accepted.
- Enqueue a representative crawl batch and observe queue delay, throughput, and retry behavior. Force one retry and confirm the worker does not duplicate its side effects.

## 5. Implement the Company Discovery Service

**Example prompt**

> Implement event-driven discovery from a new user record. Insert missing companies into the Career Site database and enqueue one discovery task per newly inserted company. Make the handoff recoverable if enqueueing fails. Check official career sites and known ATS providers first, then use the proposal and verification agents for unresolved cases. Save a verified URL for the crawl scheduler or set Human Review Needed after four failed attempts.

**Example checking steps**

- Create two user records that reference the same company and confirm one career-site record and one discovery task.
- Test an official-site match, a verified agent suggestion, and four failed attempts. Confirm that only verified sources become eligible to crawl and the failed record appears for review.
- Simulate a queue outage after the database write. Restore the queue and confirm the pending discovery is dispatched without creating a duplicate company.

## 6. Add Workday support to the outsourced crawler

**Example prompt**

> Add a Workday adapter using the crawler's existing ATS adapter pattern. Resolve the board from the career-site URL, retrieve all available listing pages, and map results to the existing job representation. Handle empty pages, duplicates, rate limits, and failures during pagination. Use saved response fixtures for automated tests.

**Example checking steps**

- Run fixture tests for a single-page board, a multi-page board, an empty board, and a failed later page.
- Compare results with two representative Workday career sites and confirm titles, locations, and posting URLs match the source.
- Simulate a failed page and confirm the crawl reports incomplete results so the caller can avoid marking existing jobs inactive.

## 7. Align the Crawling Service with the V4 design

**Example prompt**

> Update the scheduled crawler to route supported outsourced boards to their adapters and compare the full set of seen posting URLs with stored jobs. Keep already known URLs in the seen set even when extraction is skipped. Save newly extracted listings and mark missing postings inactive only after a complete, successful crawl. Leave custom-script generation and execution for the next round.

**Example checking steps**

- Seed one known URL, one removed URL, and one new URL. After a successful crawl, verify the known job remains active, the removed job becomes inactive, and the new job is saved.
- Repeat with a failed or incomplete crawl and confirm previously active jobs stay active.
- Repeat a successful crawl and confirm it produces no duplicate job records.

## 8. Align the Emailing Service with the V4 design

**Example prompt**

> Build one digest per user from their company, title, and location preferences. Include active matching jobs and all eligible matches on the first send. Preserve the existing per-job delivery records so a job discovered while an email is being sent can appear in the next digest. Update the last notification timestamp after successful delivery and skip sending empty digests.

**Example checking steps**

- Seed matching, nonmatching, and inactive jobs across companies and locations. Confirm the first digest contains every eligible match.
- Insert a matching job after digest selection and before delivery completes. Confirm the next digest includes it and excludes jobs already delivered.
- Simulate failed delivery and retry it. Verify that failure leaves the last notification timestamp unchanged and that retrying does not duplicate a successful send.

## 9. Align the CRUD Service with the V4 design

**Example prompt**

> Update the CRUD models and endpoints to support user email, followed companies, target titles, locations, and last notification time, plus developer-managed career-site records with unique company names, website URLs, and a human-review flag. Coordinate the contract and access rules with Teammate B. Preserve existing subscription data through the schema change.

**Example checking steps**

- Create and update a user with multiple companies, titles, and locations. Read the record back and verify the values and existing subscriptions survive.
- Create and update a career-site record. Verify duplicate company names follow the agreed API behavior and the human-review flag persists.
- Confirm users can access their own records and that developer-only actions are protected once Teammate B's access control is integrated.

## 10. Change the cron schedule

**Example prompt**

> Give crawling and digesting independent schedules in the configured application timezone. Queue crawl batches on the hour except at 9 a.m. and queue digests once daily at 9 a.m. Keep company discovery event-driven. Reuse existing scheduler deduplication so repeated ticks or a restart do not enqueue a second batch for the same scheduled slot.

**Example checking steps**

- Use a controlled clock at 8 a.m., 9 a.m., and 10 a.m. on the same day. Verify crawl, digest, and crawl respectively.
- Run the scheduler twice for the same slot, including after a restart, and check that it queues each batch once.
- Verify a daylight-saving transition in the configured timezone and confirm the digest still runs at 9 a.m. local time.

## 11. Fix the 500-listing cutoff before index tuning

**Example prompt**

> Inspect the notification service's digest candidate query. Fix the 500-listing cutoff by paging through eligible listings in a stable order or moving the eligibility filters into the query, while preserving the existing matching rules. Keep processing bounded per page and avoid duplicate or skipped rows at page boundaries. Capture a query timing baseline for Teammate B before changing indexes.

**Example checking steps**

- Seed more than 500 active listings for one company, with a matching job beyond the first 500. Verify that it reaches the digest.
- Add records with tied sort values across a page boundary. Check that every eligible record is returned once.
- Run a representative dataset and record query time and queue delay for the indexing work.
