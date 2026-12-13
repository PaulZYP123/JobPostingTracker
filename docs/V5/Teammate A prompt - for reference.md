# Teammate A prompt - for reference

Use these examples with the [V5 To Do list and verification results](ToDo.md#teammate-a) and [V5 architecture](architecture.md). The numbering follows Teammate A's task list. Coordinate Redis message contracts, company search, and discovery screens with Teammate B, who owns the frontend, the Google Cloud API Gateway configuration, and the browser's Google OAuth flow.

## 1. Send digests from the business email

**Example prompt**

> Update the notification service to send through Resend using a configurable address on our verified business domain. Reuse the existing provider interface, delivery states, and idempotency keys. Keep the local file outbox available for development. Document the required configuration and run tests with a fake provider.

**Example checking steps**

- Run the notification tests with a fake provider and confirm the configured address appears in the sender field.
- Send one staging digest to a designated test inbox. Check the visible sender, message body, links, and provider delivery status.
- Retry the same digest and confirm the recipient receives one message. Simulate a failed send and confirm the last notification time stays unchanged.

## 2. Refactor API endpoints from FastAPI/Uvicorn to Django

**Example prompt**

> Inventory the existing FastAPI routes and migrate their behavior to Django REST Framework. Cover users, companies, subscriptions, health, and the crawl-plan endpoint. Preserve the paths, response fields, validation, status codes, and pagination that existing clients rely on. Reuse the existing business logic where practical. Agree with Teammate B on the OpenAPI paths and HTTPS backend address. Add the Django HTTP adapter for the application gateway. Verify the managed gateway service account's ID token on those routes and apply browser session, CSRF, and permission checks before routing work. Coordinate the Google OAuth sign-in, sign-up, sign-out, and Auth database integration with Teammate B.

**Example checking steps**

- Run equivalent requests against both implementations with the same fixture data. Compare responses for create, read, update, delete, validation failures, and missing records.
- Confirm existing clients can still use the routes they depend on, including any supported aliases.
- Start the application through the documented Django entry point and run a CRUD and crawl-plan smoke test. Verify configured routes through Google Cloud API Gateway and confirm that direct requests without valid gateway credentials are rejected on the protected backend entry point.

## 3. Migrate the database to PostgreSQL on Google Cloud SQL

**Example prompt**

> Inventory the current schema and migrate it and its data to PostgreSQL on Google Cloud SQL. Check type mappings, uniqueness constraints, and query behavior across engines. Include connection configuration, staging validation, and a cutover and rollback procedure. Keep credentials out of the repository and rehearse the migration against a staging copy.

**Example checking steps**

- Compare source and staging row counts and sampled records across users, subscriptions, companies, jobs, and digest history. Check foreign keys, uniqueness rules, timestamps, and character encoding.
- Run CRUD, case-insensitive company search, crawl persistence, and digest selection against staging PostgreSQL.
- Rehearse restoring the source backup or rolling back the connection change. Record the cutover steps and how to account for writes made during the cutover.

## 4. Configure Redis Streams and scale the Cloud Tasks workers

**Example prompt**

> Have the Django application gateway publish queued operations to the Redis request stream with a request ID. Have backend services publish correlated results to the separate response stream. Return the matching result over HTTP. Set the adapter's wait timeout below the managed gateway's deadline and coordinate errors and retries with Teammate B. Make repeat delivery safe for writes. Configure Cloud Tasks dispatch rates, concurrency, and retries for crawl and digest workers. Document the staging settings.

**Example checking steps**

- Send two requests through the gateway and let them finish out of order. Confirm each response reaches the correct HTTP caller. Redeliver a write request and verify its effect occurs once.
- Confirm Cloud Tasks reaches its authenticated crawl and digest endpoints. Check that unauthorized requests are rejected.
- Enqueue a representative crawl batch and observe queue delay, throughput, and retry behavior. Force one retry and confirm the worker does not duplicate its side effects.

## 5. Implement the backend Agent Service

**Example prompt**

> Add two backend API endpoints, one for each agent. Agent A's endpoint takes a company name and proposes a careers URL. Agent B's endpoint takes a company name and a candidate URL and checks whether it is the company's job-posting site. Both agents use the same LLM API key from server-side configuration. Validate inputs and return structured results or errors. Keep the key out of responses and logs.

**Example checking steps**

- Call Agent A's endpoint with a company name and check that it returns a proposed careers URL.
- Call Agent B's endpoint with a company name and URL. Check that the response reports whether the site was verified.
- Use a fake LLM client to check that both endpoints use the same configured API key. Check how each endpoint handles missing inputs and provider errors.

## 6. Add Workday support to the outsourced crawler

**Example prompt**

> Add a Workday adapter using the crawler's existing ATS adapter pattern. Resolve the board from the career-site URL, retrieve all available listing pages, and map results to the existing job representation. Handle empty pages, duplicates, rate limits, and failures during pagination. Use saved response fixtures for automated tests.

**Example checking steps**

- Run fixture tests for a single-page board, a multi-page board, an empty board, and a failed later page.
- Compare results with two representative Workday career sites and confirm titles, locations, and posting URLs match the source.
- Simulate a failed page and confirm the crawl reports incomplete results so the caller can avoid marking existing jobs inactive.

## 7. Align the Crawling Service with the V5 design

**Example prompt**

> Read company names and URLs from the Career Site database. Update the scheduled crawler to route supported outsourced boards to their adapters and compare the full set of seen posting URLs with stored jobs. Keep already known URLs in the seen set even when extraction is skipped. Save newly extracted listings and mark missing postings inactive only after a complete, successful crawl. Leave custom-script generation and execution for the next round.

**Example checking steps**

- Seed one known URL, one removed URL, and one new URL. After a successful crawl, verify the known job remains active, the removed job becomes inactive, and the new job is saved.
- Repeat with a failed or incomplete crawl and confirm previously active jobs stay active.
- Repeat a successful crawl and confirm it produces no duplicate job records.

## 8. Align the Emailing Service with the V5 design

**Example prompt**

> Group preferences by user ID before queueing one digest task per user on each odd hour. Build the digest from the user's company, title, and location preferences. Include active matching jobs and all eligible matches on the first send. Preserve the existing per-job delivery records so a job discovered while an email is being sent can appear in the next digest. Update the last notification timestamp after successful delivery and skip sending empty digests.

**Example checking steps**

- Seed matching, nonmatching, and inactive jobs across companies and locations. Confirm the first digest contains every eligible match.
- Insert a matching job after digest selection and before delivery completes. Confirm the next digest includes it and excludes jobs already delivered.
- Simulate failed delivery and retry it. Verify that failure leaves the last notification timestamp unchanged and that retrying does not duplicate a successful send.

## 9. Align the CRUD Service with the V5 design

**Example prompt**

> Add a company search that uses PostgreSQL `ILIKE` and returns company names and URLs for the frontend. Save selected companies through user CRUD. Support user email, followed companies, target titles, locations, and last notification time. Support developer CRUD for unique company names, website URLs, and the human-review flag. Coordinate the contract and access rules with Teammate B. Preserve existing subscriptions.

**Example checking steps**

- Search using a partial company name with different casing. Check the returned names and URLs, select one, and verify CRUD saves the selection.
- Create and update a user with multiple companies, titles, and locations. Read the record back and verify the values and existing subscriptions survive.
- Create and update a career-site record. Verify duplicate company names follow the agreed API behavior and the human-review flag persists.
- Confirm users can access their own records and that developer-only actions are protected once Teammate B's access control is integrated.

## 10. Change the cron schedule

**Example prompt**

> Give crawling and digesting independent schedules in the configured application timezone. Queue crawl batches from the Career Site database at the start of each even-numbered hour. Queue one digest task per user at the start of each odd-numbered hour. Use Cloud Tasks for both schedules. Reuse existing scheduler deduplication so repeated ticks or a restart do not enqueue a second batch for the same scheduled slot.

**Example checking steps**

- Use a controlled clock across midnight. Verify digests at 11 p.m. and 1 a.m. and crawls at midnight and 2 a.m. Check that each slot queues only its assigned workflow.
- Run the scheduler twice for the same slot, including after a restart, and check that it queues each batch once.
- Check the even/odd schedule and slot deduplication across daylight-saving transitions in the configured time zone.

## 11. Fix the 500-listing cutoff before index tuning

**Example prompt**

> Inspect the notification service's digest candidate query. Fix the 500-listing cutoff by paging through eligible listings in a stable order or moving the eligibility filters into the query, while preserving the existing matching rules. Keep processing bounded per page and avoid duplicate or skipped rows at page boundaries. Capture a query timing baseline for Teammate B before changing indexes.

**Example checking steps**

- Seed more than 500 active listings for one company, with a matching job beyond the first 500. Verify that it reaches the digest.
- Add records with tied sort values across a page boundary. Check that every eligible record is returned once.
- Run a representative dataset and record query time and queue delay for the indexing work.

## 12. Normalize company names, locations, and URLs

**Example prompt**

> Use shared normalization rules in CRUD when saving or searching records. Apply the same rules to Company Discovery's existing-site checks, the crawler's URL comparisons, and digest company and location matching. Keep display values readable. Preserve URL paths and parameters that identify distinct pages. Keep similar company names distinguishable and account for records saved before normalization.

**Example checking steps**

- Verify that differences in company name casing and spacing produce consistent search results. Check that similar names still keep separate company records.
- Confirm that equivalent location formats match the same jobs. Check that locations with the same name in different regions stay distinct.
- Verify that equivalent career-site and posting URLs match existing records. Check that distinct paths and meaningful query parameters stay distinct.
- Repeat the checks with records saved before normalization.
