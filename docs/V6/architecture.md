# V6 Architecture

V6 builds on the [V5 architecture](../V5%20%28second%20sprint%29/architecture.md). This document describes the proposed design. The crawler uses a versioned JSON blueprint for each career site. A blueprint tells the worker which extractor to run, how to read job fields and how to request the next page. The worker can reuse those rules on scheduled crawls without calling an LLM.

## Frontend

### Angular Dashboard

The V6 frontend is an Angular single-page application written in TypeScript. Angular Router handles navigation, Angular Material supplies dashboard controls, and Reactive Forms manage job filters and notification settings. Nginx serves the production build on Cloud Run and proxies same-origin `/api/*` requests to API Gateway.

- **Dashboard loading.** Route guards and components share one session lookup. Once authenticated, load subscriptions and the company catalog in parallel. Clear session state on sign-out or authentication failure. Django enforces permissions on every request.
- **Company search.** Use RxJS `debounceTime(200)`, `distinctUntilChanged` and `switchMap` so only the latest query updates the results. Offer discovery when a successful search returns no matches.
- **API access.** Use Angular `HttpClient` services for subscriptions, discovery and preferences. Match Django’s CSRF cookie and header names and preserve idempotency keys across retries of the same write.

### User Flow

Visitors can browse the landing page. When they interact with it, the frontend prompts them to sign in or create an account. Signed-in users can select companies, review or remove subscriptions, and edit target job titles, employment types and locations. They can turn email notifications on or off without changing their subscriptions or job preferences. If search returns no match, they can [add a company](#company-discovery).

![Sign-in, subscription management, company search, job preferences and the email notification toggle](images/User%20Flow.png)

## Backend

### API Gateway

The diagram shows the application gateway implemented by the Django HTTP adapter. The frontend sends same-origin API requests over HTTPS. The frontend proxy forwards API requests through managed Google Cloud API Gateway, which uses OpenAPI to route them to Django. Django verifies the managed gateway's service-account ID token. [Google Cloud routing](https://docs.cloud.google.com/api-gateway/docs/passing-data) · [Backend authentication](https://docs.cloud.google.com/api-gateway/docs/securing-backend-services)

The browser-facing design uses Google OAuth for sign-in and sign-up. The Auth database stores login identities and sessions, and the application gateway handles sign-out. Session and authorization checks run before API routing. The current adapter uses signed session cookies, CSRF checks, and permission checks. Google user sign-in and persistent session storage are pending. [Frontend API integration](../../frontend/API.md)

For queued operations, API routing publishes a request with an ID to the Redis request stream. Backend services work from that stream and publish results with the same ID to a separate response stream. The adapter returns the matching result over HTTP before the managed gateway's deadline. Redis stays on the backend network.

![V6 application gateway with Google OAuth, an auth database, session middleware, API routing, and separate Redis request and response streams](images/API%20Gateway.png)

### CRUD

As the user types a company name, the frontend waits 200 ms after the latest keystroke before searching. CRUD searches the Career Site catalog with a case-insensitive PostgreSQL `ILIKE` match and returns company names and URLs. Selecting a result sends the selection to CRUD to update the user's record. CRUD saves the selected employment types in `target_employment_type[]`. An empty list allows all employment types. CRUD stores the notification toggle as a per-user boolean, `notification_turned_on`. Authorized developers manage Career Site records through the API.

![Company search, employment type preferences, notification settings, and developer CRUD](images/CRUD.png)

Use shared normalization rules for company names, locations, and URLs. Apply them in CRUD when saving or searching records, in Company Discovery when checking for existing sites, in Crawling when comparing URLs, and in Emailing when matching companies and locations. Preserve display values and keep distinct companies, locations, and pages separate.

### Company Discovery

If search finds no company, the user clicks **Add New**. In manual mode, the user enters the company name and careers URL. In automatic mode, Agent A proposes the URL. Agent B verifies that the URL is a job-posting site for the company. If verification fails, the user receives a hint and can try manual entry.

After verification, the workflow checks the Career Site database. Show the matched company name and careers URL, plus its location if known. Ask the user to confirm the match. On confirmation, reuse the existing record or create a career-site record, then save the selection through CRUD. If the user rejects it, let them correct their input or try discovery again.

![Manual and automatic discovery, verification, and existing-site reuse](images/Company%20Discovery.png)

### Crawling

At the start of each even-numbered hour in the application time zone, the scheduler reads the Career Site database and queues one initial Cloud Tasks request per company. The message carries the company name, website, `run_id` and `task_type` (`initial` or `continuation`). A continuation belongs to the same logical crawl.

The worker acquires the company lock, loads active jobs and previous crawl metadata, and checks site access. It executes the active blueprint or discovers a candidate if one is missing. Both paths pass their results through verification before reconciliation. The worker releases its lock after committing, deferring, or stopping a task, including on failure.

![Even-hour scheduling, queue, company lock, blueprint lookup, reconciliation and lock release](images/Crawling.png)

#### Crawler Modules

<details>
<summary><strong>Career Site Validation and Accessibility</strong></summary>

Validate the URL and resolved destination before each request, including redirects. Reject unsafe destinations. Reuse the approved response and final URL for extraction. The diagram shows a three-second retry delay and a three-failure limit. Respect server rate limits and stop on access blocks or CAPTCHA challenges. If the site remains inaccessible, preserve its jobs, record the failure and set `needs_human_review`.

</details>

<details>
<summary><strong>Blueprint Discovery and Generation</strong></summary>

Company Discovery identifies the employer’s careers URL. Blueprint Discovery determines how to read listings from that URL.

1. **Supported ATS.** Resolve the applicant tracking system (ATS) provider and board identifier. Create a blueprint from the provider template.
2. **Recognized structured data.** Inspect the page for JobPosting JSON-LD, RSS or Atom links, embedded JSON and public API references. Choose a matching parser and record its source and field mappings.
3. **Custom source.** Inspect the page and render JavaScript when necessary. If the browser reveals a recognized source, reuse the corresponding parser. Otherwise, give the LLM a sanitized DOM or API sample, pagination controls, the JSON schema and any prior validation errors.
4. **Candidate validation.** Check the schema, allowed hosts and page limits. Execute the candidate once through the shared engine. Reuse the staged output for verification and reconciliation. On a structural failure, return the error to discovery. After three unsuccessful attempts, preserve existing jobs and flag the company for review.

![Saved blueprint execution and discovery paths for ATS, structured and custom sources, including validation and repair](images/Blueprint%20Execution%20and%20Discovery.png)

</details>

<details>
<summary><strong>Blueprint Execution</strong></summary>

The trusted worker interprets `blueprint_json`. A model can propose configuration, but the worker controls requests, parsing and persistence.

| Blueprint type | How the worker collects jobs |
| --- | --- |
| `ats_api` | Resolve the stored tenant or board ID and use the provider adapter to request a page of listings. |
| `json_ld`, `feed`, `embedded_json` | Read recognized JobPosting objects, RSS or Atom entries, or a known embedded job array. |
| `html_list` | Render only when required, select repeating listing elements and extract fields from each element. |
| `json_api` | Call the approved endpoint, locate the records and map the response fields. |
| `empty_only` | Require explicit empty text and no contradictory listing cards. If the marker disappears or jobs appear, rediscover the source. |

Use `empty_only` when there is no reusable listing structure. An ATS or API blueprint can return zero jobs and remain valid. Record structural failures against the affected version. A temporary outage alone does not justify replacing a blueprint.

</details>

<details>
<summary><strong>Pagination</strong></summary>

Each extraction handler knows how to fetch one page. The pagination engine decides whether to fetch another, continue later or return the accumulated results.

- **Discover the rule.** Read the paging configuration from `blueprint_json`. If more jobs are expected and the rule is missing, inspect next links, page numbers, offsets, cursors or browser requests. Test that the next page yields new job IDs. Save a working rule with the blueprint. Escalate after three failed discovery attempts.
- **Traverse pages.** Merge records by stable job ID or canonical URL. Track visited requests, reported totals and failed pages. A repeated cursor, failed page or lack of progress before the expected end produces a partial result.
- **Resume a batch.** At the task limit, save the next request, blueprint version, seen IDs and staged results under the same `run_id`. Queue a continuation and release the lock. The next worker reacquires it and restores progress. If the checkpoint is missing, restart safely without treating the remaining pages as a full inventory.

</details>

<details>
<summary><strong>Verification</strong></summary>

Verification reads the previous successful job count, checks required titles and URLs, removes duplicates and checks for inconsistent records. It returns a decision without modifying the job inventory. The worker passes pagination evidence to verification so it does not need to fetch the same pages again.

| Result | Evidence | Reconciliation action |
| --- | --- | --- |
| `COMPLETE` | The correct board was exhausted, no pages were skipped and the unique count agrees with any reported total. | Insert or update seen jobs and evaluate missing jobs for deactivation. |
| `PARTIAL` | Valid jobs were found, but coverage is incomplete or unproven. A recent-only feed is an example. | Save valid jobs, preserve unseen jobs and retain the previous complete count. Resume when possible. |
| `CONFIRMED_EMPTY` | The correct board explicitly reports zero openings and no listings contradict it. | Record the empty result. Under the diagram’s complete-only rule, preserve existing active jobs pending a separate closure policy. |
| `INVALID` | The source is wrong, the output is contradictory, or an unexpected drop or zero cannot be explained. | Preserve inventory. Retry temporary failures, rediscover broken rules or request review. |

</details>

<details>
<summary><strong>Job Reconciliation</strong></summary>

Each crawler records the source’s employment type in `employment_type` when available. Leave it unset when the source provides no reliable type. Preserve the original label for display.

Compare the approved rows with existing records for the same company. Insert new listings, update matching records and mark missing jobs inactive only for `COMPLETE`. Update `last_crawled_at` and `last_crawl_status` for the attempt. Advance `last_successful_job_count` only after a verified full inventory or confirmed zero.

Keep blueprint validity separate from inventory coverage. A verified incremental feed can be reused without authorizing deactivation. An unfinished or broken pagination rule stays a candidate. When promoting a replacement, retain the previous version and allow only one active blueprint per company. Commit approved changes once per logical run so a replay cannot repeat reconciliation.

![Verification outcomes, pagination discovery and continuation, job reconciliation and site access checks](images/Crawl%20Verification.png)

</details>

### Emailing

At the start of each odd-numbered hour in the same time zone, the scheduler groups subscriptions by user ID and queues one digest task per subscriber with `notification_turned_on` set to true. Each task includes the recipient’s email, companies, target titles, employment types and locations.

The email worker selects active jobs matching the subscriber’s companies, titles, locations and employment types. Match any selected type. For matching, treat `coop`, `co-op`, `intern` and `internship` as one category, distinct from full-time roles. Jobs with no known type qualify only when the type filter is empty. If `last_notified_at` is null, the first digest covers the preceding 30 days. Later digests include new matches since the last successful notification. Skip empty digests.

Group matches by company. Each company section expands to show linked job titles, locations and employment types. Show the full list in email clients that cannot expand sections.

Include an **Unsubscribe** button in every digest. It opens a confirmation page using a signed, recipient-specific link. Confirming turns off `notification_turned_on` without removing subscriptions or filters. Users can turn alerts back on from the dashboard.

Recheck the notification setting immediately before sending. If the user opted out after queueing, skip delivery and leave `last_notified_at` unchanged. Update `last_notified_at` only after successful delivery and retain per-job delivery history to avoid duplicate messages on retries.

![Odd-hour digest scheduling, opt-out filtering, employment type matching, grouped listings and unsubscribe button](images/Emailing.png)

### Services

| Service | Role |
| --- | --- |
| Google Cloud API Gateway | Routes HTTPS traffic to the Django adapter and authenticates the gateway request. |
| Application gateway | Handles authentication, sessions, authorization and request correlation over Redis Streams. |
| CRUD API | Searches the company catalog and manages subscriptions, preferences, notification settings and authorized site edits. |
| Company Discovery | Finds and verifies career sites and reuses existing company records. |
| Scheduler | Dispatches even-hour crawls and odd-hour digests through Cloud Tasks. |
| Crawler worker | Owns the company lock and coordinates validation, blueprint discovery, execution, pagination, verification and reconciliation. These are modules in one worker. |
| Emailing | Matches active jobs to preferences, sends digests and records delivery. |

### Databases

| Database | Fields and purpose |
| --- | --- |
| Auth (planned) | Google login identities and sessions. |
| User | `user_id`, `email`, `company_names[]`, `target_job_titles[]`, `target_employment_type[]`, `notification_turned_on`, `locations[]`, `last_notified_at`. |
| Career Site | `company_id`, unique `company_name`, `website`, `last_crawled_at`, `last_successful_job_count`, `last_crawl_status`, `needs_human_review`. |
| Job | `company_id`, `job_title`, `locations[]`, `qualifications`, `job_url`, `employment_type`, `posted_at`, `is_active`. Match by company and canonical job URL. |
| Blueprint | `blueprint_id`, `company_id`, `version`, `blueprint_json` (JSONB), `status`, `fail_count`. Each company and version pair is unique. |

The diagram assumes one career site per company. Reusable pagination rules live in the Blueprint database. Redis holds temporary progress by run ID, including the next request and the IDs already seen.

## Tech Stack

See the [V6 budget](Budget.md) for monthly operating estimates.

| Prototype | Production Level (Planned) | What it does |
| --- | --- | --- |
| Python, FastAPI, Uvicorn, and Pydantic | Python, Django, and Django REST Framework (DRF) | **Backend.** Serves APIs and task endpoints. The Django HTTP adapter connects gateway routes to Redis Streams. |
| — | Google Cloud API Gateway with OpenAPI and the Django application gateway | **API routing.** The managed edge routes HTTPS traffic to Django, which checks access and hands queued operations to backend workers. |
| curl and FastAPI's interactive docs | Angular, TypeScript, RxJS, Angular Material and Django Admin for staff | **Frontend.** Lets users find and follow companies and set job and email preferences. Staff can manage company records and review discovery results in Django Admin. |
| Cloud Tasks shared token for worker endpoints | Google OAuth and an Auth database for user and session records | **Authentication.** The current adapter uses signed session cookies and CSRF for same-origin API requests and checks the managed gateway's service-account ID token separately. Cloud Tasks uses separate service credentials. |
| — | DRF permissions and ownership checks, plus Django staff permissions | **Authorization.** Limits subscribers to their own records and restricts company management to staff. The API filters subscription lists by the signed-in user and assigns ownership on the server. |
| MySQL via PyMySQL | PostgreSQL on Google Cloud SQL | **Database.** Supports the `ILIKE` search and stores user preferences, career sites, job listings, and versioned JSON blueprints. |
| Python scheduler and Google Cloud Tasks, with an in-memory dispatcher for tests | Cron, Cloud Tasks, Redis Streams and Redis checkpoints | **Scheduling and queues.** The Django adapter and its workers exchange messages over separate Redis request and response streams. Cron uses Cloud Tasks for even-hour crawls and odd-hour digests. |
| HTTPX, Beautiful Soup, ATS data, and JSON-LD | HTTPX, Beautiful Soup, Pydantic and Playwright with Chromium | **Crawler.** Executes blueprints through trusted handlers. Uses a browser when static requests cannot expose the listings. |
| Optional fallback extraction via OpenAI or Google Gemini | OpenAI or Google Gemini with direct tool calling and Pydantic validation | **LLM.** Proposes and verifies career-site URLs, and proposes or repairs declarative extraction rules when standard handlers do not fit. |
| Gmail SMTP, with a local file outbox fallback | Resend API with a verified business domain | **Email.** Sends job digests. The local outbox supports development. |
| pytest with database-backed tests | pytest and end-to-end email delivery checks | **Testing.** Tests the API, background workflows, and delivery through the production email provider. |
