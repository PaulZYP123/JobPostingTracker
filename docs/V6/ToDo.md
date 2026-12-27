# V6 implementation and refinement priorities

## Steps within each task

Keep existing regression suites intact. For task 1, use `backend/test/V6/01/` for cross-service tests and `backend/test/V6/01/ManualTest/` for manual checks. Use the corresponding two-digit number for each subsequent task.

1. Write automated tests for the expected result and the main failure case. Keep component tests with their service or frontend suite.
2. Document manual steps, test data, expected results and cleanup in the task’s `ManualTest/` directory.
3. Implement the change against isolated data and test recipients.
4. Run the relevant regression suites and explicitly run the task directory with pytest. The current root configuration lists specific test directories.
5. Run the manual checks and record the results, including failures and retries.
6. Check off each item only after verification. Resolve failed checks before advancing to a dependent task.

## Tasks in implementation order

Build the crawler with saved test blueprints first. Blueprint Discovery and Generation comes after Verification so new rules can use the same checks as scheduled crawls.

| Task | Description | Priority | Failure risk |
| ---: | --- | --- | --- |
| 1 | Extend the User, Career Site and Job databases and add the Blueprint database | 🔴 Critical | Very high |
| 2 | Implement Career Site Validation and Accessibility | 🔴 Critical | Very high |
| 3 | Refactor existing extractors for Blueprint Execution | 🔴 Critical | Very high |
| 4 | Implement resumable Pagination | 🔴 Critical | Very high |
| 5 | Implement Verification of crawl results | 🔴 Critical | Very high |
| 6 | Build Blueprint Discovery and Generation with automatic repair | 🔴 Critical | Very high |
| 7 | Refactor Job Reconciliation to use verification results | 🔴 Critical | Very high |
| 8 | Update Emailing to match jobs and handle unsubscribe requests **🏁Full V6 workflow** | 🔴 Critical | High |
| 9 | Migrate the API Gateway backend and CRUD to Cloud Run | 🔴 Critical | Very high |
| 10 | Rebuild the dashboard in Angular and integrate Google sign-in | 🟠 High | High |
| 11 | Migrate scheduling and crawler workers to Cloud Scheduler, Cloud Tasks and Cloud Run | 🟠 High | High |
| 12 | Verify Cloud SQL and Redis recovery **🏁V6 pilot** | 🔴 Critical | Very high |
| 13 | Benchmark Crawling and Emailing | 🟠 High | Medium |
| 14 | Review the budget and assess production readiness | 🟡 Medium | Medium |

**🏁 Milestone 1 after task 8** — Prove the [V6 workflow](architecture.md) on the [existing stack](MigrationPlan.md#existing-tech-stack). Use the current API and a test mailbox to verify the workflow independently of the Angular migration.

**🏁 Milestone 2 after task 12** — Replay the same cases on the [planned stack](MigrationPlan.md#planned-tech-stack). Verify recovery and rollback before switching traffic. Use tasks 13 and 14 to decide whether to expand beyond the pilot.

## Task 1. Extend the User, Career Site and Job databases and add the Blueprint database

**Risk** — A schema change can lose subscriptions, reset delivery history or let two workers commit the same crawl.

- [ ] **User Database, Career Site Database and Job Database.** Capture anonymized fixtures for existing users, preferences, companies, jobs, pending tasks and accepted deliveries. Record counts and representative query results.
- [ ] Add `employment_type` to Job and `target_employment_type[]` and `notification_turned_on` to User. Preserve existing opt-outs and treat an empty target-type list as unrestricted.
- [ ] **Blueprint Database.** Store `blueprint_id`, `company_id`, `version`, `blueprint_json` (JSONB), `status` and `fail_count`. Track run IDs, expiring company leases, staged jobs, checkpoints and pending work. Enforce one active blueprint per company and one staged row per run and canonical URL.
- [ ] Rehearse upgrade and restore. Replay the same task twice and prove that a worker with an expired lease cannot overwrite its replacement.

## Task 2. Implement Career Site Validation and Accessibility

**Risk** — An inaccessible page can look like an empty job board.

- [ ] **Company Discovery.** Test **Add New** with manual entry and automatic URL discovery by Agent A. Have Agent B verify the careers URL. Check for an existing Career Site before saving the user’s selection.
- [ ] Validate the URL and resolved destination before each request and redirect. Pass the approved response and final URL to Blueprint Execution or discovery.
- [ ] Reject unsafe URLs immediately. Test three-second retry intervals for timeouts, DNS errors, 5xx, 429, 403, CAPTCHA, 404 and 410 responses. Respect provider rate limits.
- [ ] After three failures or an unsafe URL, preserve active jobs, record the failure and set `needs_human_review`.

## Task 3. Refactor existing extractors for Blueprint Execution

**Risk** — A faulty field mapping can silently drop listings or extract jobs from the wrong board.

- [ ] **Crawling.** Test a supported ATS, a self-hosted structured feed, custom HTML, a JSON API, a JavaScript-rendered board and a genuinely empty site. Record expected IDs and empty-state evidence.
- [ ] Start with saved test blueprints. Validate the JSON schema, allowed hosts and page limits before making requests. Increment `fail_count` on validation failure and mark the blueprint failed when `fail_count > 3`.
- [ ] **Blueprint Execution.** Crawl with the active blueprint. Resolve the board identifier for `ats_api`. Verify field mappings for `json_ld`, `feed`, `embedded_json`, `html_list` and `json_api`. For `empty_only`, check explicit empty text and the absence of listing cards.
- [ ] Return staged jobs, source evidence, reported totals and paging controls. Verify that saved rules run without an LLM call or changes to active jobs.

## Task 4. Implement resumable Pagination

**Risk** — A repeated cursor can trap a worker in a loop or leave a crawl incomplete.

- [ ] **Pagination.** Exercise page numbers, offsets, cursors and next links. Discover missing paging rules and verify that the next page returns new job IDs. Flag the site after three failed discovery retries.
- [ ] Stop on a repeated cursor, duplicate page or failed fetch. Pass the reason and staged rows to Verification.
- [ ] At the batch limit, save the next request and collected IDs in Redis, then queue a continuation under the same run ID.
- [ ] Interrupt a batch after checkpointing. Resume with the same run ID and blueprint version. Replay the continuation and compare unique IDs with an uninterrupted crawl.

## Task 5. Implement Verification of crawl results

**Risk** — A valid first page can hide missing pages or an unexplained drop in job count.

- [ ] **Verification.** Compare against the previous job count, remove duplicates, validate required fields and job URLs, then check pagination and the reported total. Test repeated cursors, duplicate pages, missing fields, invalid URLs, conflicting totals and unexpected count drops. Record the reason for each verification outcome.
- [ ] Return `COMPLETE` only for an exhausted board with matching totals where available. Return `PARTIAL` when rows are valid but coverage is unproven.
- [ ] Require explicit empty evidence and no contradictory listings for `CONFIRMED_EMPTY`. Return `INVALID` for unexplained zero results, wrong boards or contradictory data. Verify that this module performs no inventory writes.

## Task 6. Build Blueprint Discovery and Generation with automatic repair

**Risk** — An untested candidate can replace a working blueprint.

- [ ] **Blueprint Discovery and Generation.** If no active blueprint exists, check for a supported ATS provider, then JobPosting JSON-LD, RSS or Atom links, embedded JSON and public API references. Render JavaScript if needed. Send the sanitized source, sample rows and paging controls to the LLM for custom rules.
- [ ] Validate the candidate schema and scope. Dry-run the candidate through Blueprint Execution, Pagination and Verification from tasks 3–5. Pass the staged results to Job Reconciliation without fetching the same pages again.
- [ ] Deactivate an invalid active blueprint and rerun discovery. Break a selector, pass the validation error into repair and verify recovery. After three unsuccessful attempts, preserve inventory and flag the site for review. Rediscover when an empty-only rule encounters listings.

## Task 7. Refactor Job Reconciliation to use verification results

**Risk** — An incomplete crawl or replayed task can incorrectly deactivate jobs or apply changes twice.

- [ ] Verify that only `COMPLETE` can deactivate missing jobs. For `PARTIAL`, upsert verified rows and preserve unseen jobs and the previous baseline. For `INVALID`, preserve inventory. For `CONFIRMED_EMPTY`, require explicit empty evidence and preserve active jobs.
- [ ] **Job Reconciliation.** Insert new jobs, update existing jobs and mark missing jobs inactive only for `COMPLETE`. Update crawl metadata and commit changes once per run. Promote a verified replacement only after its scope and paging behavior pass verification. Retain the previous version for rollback.
- [ ] Replay the same run ID and verify that the job inventory, active blueprint version and crawl metadata remain unchanged.

## Task 8. Update Emailing to match jobs and handle unsubscribe requests

**Risk** — Retries can duplicate alerts, and an already queued digest can reach a user who has opted out.

- [ ] **Emailing.** Group subscriptions by user ID, skip users with notifications turned off and queue one entry per remaining user. Match active jobs by company, title, location and employment type. Test co-op and internship equivalence, full-time roles and unspecified types.
- [ ] Use the last 30 days when `last_notified_at` is null. Otherwise, select jobs posted since `last_notified_at`. Group jobs by company and check both expandable and plain email layouts.
- [ ] Test dashboard opt-out, signed unsubscribe confirmation, invalid links and re-enabling alerts. Recheck consent before sending and skip empty digests.
- [ ] Replay a delivery after provider acceptance but before the database update. Verify a single accepted email and one notification cutoff update.

### 🏁 Milestone 1. Full V6 workflow on the existing stack

- [ ] Add one ATS company and one self-hosted company, subscribe a test user, crawl both, verify inventory and deliver a matching digest.
- [ ] Repeat the cycle with unchanged jobs, a partial crawl and a user who unsubscribes after queueing. Confirm no duplicate emails or unintended job closures. Save these cases for the pilot.

## Task 9. Migrate the API Gateway backend and CRUD to Cloud Run

**Risk** — An instance can stop between a successful write and task submission.

- [ ] Follow the [migration plan](MigrationPlan.md#v6-migration-plan). Publish versioned images, isolate staging queues and configure Secret Manager, service identities and authenticated worker endpoints.
- [ ] Keep Cloud SQL during the application cutover. Bound connection pools and maximum instance counts. Confirm startup from zero and reject unauthenticated worker calls.
- [ ] **API Gateway and CRUD.** Handle authentication in Django. Reject unauthorized requests before dispatch. Send request IDs and actor context over Redis Streams, enforce ownership in CRUD and correlate replies on a separate stream. Test out-of-order replies and timeouts. Queue discovery with an operation ID and persist progress in PostgreSQL.
- [ ] Stop a worker after saving pending work but before enqueueing. Verify the recovery sweep submits it once. Verify private Redis connectivity from Cloud Run and keep consumers running during idle periods.

## Task 10. Rebuild the dashboard in Angular and integrate Google sign-in

**Risk** — Frontend or identity changes can break existing sessions, expose another user’s subscriptions or reintroduce dashboard lag.

- [ ] **User Flow.** Port the [dashboard](architecture.md#angular-dashboard) to Angular, TypeScript, Angular Material and Reactive Forms. Verify deep links, same-origin API routing, CSRF and write idempotency.
- [ ] **CRUD and Company Discovery.** Test the 200 ms RxJS search delay, stale responses, company discovery, editable preferences and notification controls. Keep React available for independent rollback.
- [ ] Preserve the [returning-user fix](LaggingSolution.md) for V5 issue 7. Trace one session lookup starting alongside the catalog request. Show user info immediately, load subscriptions only after authentication and filter once both lists arrive. Test both response orders and signed-out visits. Compare time to usable dashboard with React.
- [ ] Test valid and expired Google ID tokens, account creation, database session restoration and cookie removal on logout. Require owner confirmation before linking an existing account. Verify session expiry, cross-instance logout and denial of another user’s records.

## Task 11. Migrate scheduling and crawler workers to Cloud Scheduler, Cloud Tasks and Cloud Run

**Risk** — Overlapping schedules and retries can duplicate work or overwhelm career sites and the database.

- [ ] **Cron Job and Message Queue.** Replace the VM cron job with Cloud Scheduler for even-hour crawls, odd-hour digests and pending-work recovery. Test daylight-saving transitions and duplicate dispatches in `America/New_York`.
- [ ] Verify Cloud Tasks OIDC authentication, deterministic task names and bounded retries. Compare scheduled company and opted-in user IDs against the existing scheduler.
- [ ] **Crawler Worker.** Acquire the company lock, load active jobs and last crawl metadata, then check for an active blueprint after site validation. Verify lock release after success, failure and continuation. Exercise HTTP and Chromium workers from zero instances. Start with one browser request per instance and measure memory, queue age and database connections.
- [ ] Disable old triggers before enabling replacements. Confirm replaying a scheduled slot produces no duplicate jobs or emails.

## Task 12. Verify Cloud SQL and Redis recovery

**Risk** — A lost checkpoint or replayed request could close valid jobs, duplicate a write or resend a digest.

- [ ] Restore a Cloud SQL backup in isolation. Compare schema, subscriptions, sessions, blueprint versions, active jobs and delivery history with the source snapshot.
- [ ] Restart a Redis consumer during a write. Reclaim pending messages and verify ownership, request correlation and a single committed change.
- [ ] Expire a pagination checkpoint and replay the run from the beginning. Verify deduplication and ensure incomplete coverage cannot deactivate jobs.
- [ ] Rehearse the [cutover and rollback](MigrationPlan.md#9-monitoring-and-cutover) with dispatch paused and the previous application revision using the compatible schema.

### 🏁 Milestone 2. Verified V6 pilot

- [ ] Replay milestone 1 over a full day. Verify a single dispatch per slot, safe continuation after instance shutdown and no duplicate deliveries.
- [ ] Check that idle Cloud Run services scale down while Redis consumers and Cloud SQL stay available. Measure stream backlog, checkpoint memory and database connections before retiring superseded processes.

## Task 13. Benchmark Crawling and Emailing

- [ ] **Coverage and performance** — Benchmark 200, 400 and 500 companies with 10, 200 and 500 opted-in users respectively. Use recorded responses for load tests and a bounded live sample for freshness. Report complete, partial, invalid and confirmed-empty outcomes separately.
- [ ] **Timing** — Measure mean and p95 billed seconds per batch, total time per company, continuation count, cold starts, browser memory and repair calls. Compare the measured mean with the [7-second budget baseline](Budget.md). Count failed attempts in cost and exclude them from successful extraction counts.

## Task 14. Review the budget and assess production readiness

- [ ] **Cost review** — Compare actual Cloud Run, Cloud SQL, Redis host, network, queue, model and email charges with the [monthly estimates](Budget.md#production-launch) for pilot, small launch and growth. Publish anonymized results and explain material differences.
- [ ] **Product decisions** — Review [issues 1, 2 and 5](Issues.md) for custom alert times, multiple careers sites and fuzzy title matching. Record scope and acceptance criteria before scheduling implementation.
