# V6 Architecture

The proposed V6 design builds on [V5](../V5%20%28second%20sprint%29/architecture.md). Users follow companies and choose which jobs they want to hear about. On even hours, crawler workers refresh the shared job catalog. On odd hours, email workers match active jobs to each subscriber’s preferences.

Two decisions connect these workflows. A **blueprint** stores reusable instructions for reading one company’s career site. **Verification** determines how much of a crawl the worker can trust. Only a complete crawl can retire jobs missing from the results.

## Frontend

### Angular dashboard

The Angular dashboard uses TypeScript, Angular Material and Reactive Forms. Nginx serves the app on Cloud Run and proxies same-origin `/api/*` requests to Google Cloud API Gateway. Route guards and components share a session lookup. Once the session is restored, the dashboard loads subscriptions and the company catalog in parallel.

### User flow

![A visitor signs in, manages subscriptions, searches for companies, edits job preferences or toggles notifications](images/User%20Flow.png)

The first interaction prompts a visitor to sign in or register. Subscribers can select companies, review or remove subscriptions, and edit target titles, locations and employment types. Turning off notifications keeps those choices intact. A search with no matches opens the [company discovery](#company-discovery) path.

## Backend

### API Gateway

![Google Cloud API Gateway forwards requests to Django, which handles authentication or dispatches authorized business requests through Redis Streams](images/API%20Gateway.png)

Google Cloud API Gateway routes HTTPS requests to the Django HTTP adapter. Django checks the gateway’s service identity separately from the browser session. Session middleware runs before routing.

- **Authentication requests** go directly to the [authentication workflow](#authentication).
- **Business requests** require permission. Django returns `401` for missing authentication or `403` for denied access. For an allowed request, it sends a request ID and the authenticated actor’s context to the Redis request stream.
- **Backend services** check record ownership, perform the operation and publish the result to the response stream. Django matches the request ID and returns the HTTP response through the gateway.

### Authentication

![Session restoration, Google ID token verification, account creation and sign-out](images/Authentication.png)

| Action | Session behavior |
| --- | --- |
| Restore | Read the current session and return the associated user information. |
| Sign in or register | Reject an invalid or expired Google ID token. For a valid token, look up the account, create it if missing, then create a session, set the cookie and return the current user. |
| Sign out | Revoke the current session, clear the browser cookie and return the response. |

Google sign-in and persistent sessions are planned for V6. The [current frontend integration](../../frontend/API.md) uses signed cookies and CSRF protection.

### CRUD

![Company search returns name and URL pairs, while user and developer writes update separate records](images/CRUD.png)

The frontend waits 200 ms after typing pauses, skips repeated queries and discards stale responses. The API uses PostgreSQL `ILIKE` to find company names and returns each name with its career URL. Selecting a result updates the signed-in user’s subscriptions. Authorized developers can maintain the shared career-site records through the API.

### Company discovery

![Manual entry and automatic URL discovery converge on verification and a duplicate check before subscription](images/Company%20Discovery.png)

When search finds no match, the user can choose **Add New** and supply a company name and URL or ask Agent A to find the site. Agent B checks whether the site lists jobs for that company. A failed check returns a hint and lets the user correct the URL manually.

After verification, the service checks the career-site catalog. If a record exists, it offers to reuse it. Otherwise, it creates the career-site record. The subscription then links the user to the selected company.

### Crawling

![Even-hour tasks acquire a company lock, load prior state, validate the site and choose blueprint execution or discovery](images/Crawling.png)

Every even hour, the scheduler reads the career-site catalog and queues a task per company with its name, website, run ID and task type. The worker locks the company by name and loads active jobs and previous crawl metadata. After validating the site, it runs the active blueprint or discovers one. The worker releases the lock when processing ends, including on failure.

<details>
<summary><strong>Career-site validation</strong></summary>

![Unsafe URLs and repeated request failures preserve jobs and flag the site for review](images/Site%20Validation.png)

The worker rejects an unsafe URL before sending a request. For timeouts, DNS failures, HTTP 5xx, 429, 403, 404, 410 or a CAPTCHA, it waits three seconds between attempts. After three failures, or immediately for an unsafe URL, it preserves existing jobs, flags the site for human review and stops. A successful response allows extraction to proceed.

</details>

<details>
<summary><strong>Blueprint execution</strong></summary>

![The worker validates a stored blueprint and selects one of five extraction paths](images/Blueprint%20Execution.png)

The worker validates the JSON schema, allowed hosts and page limits before execution. A failed validation increments `fail_count` and stops the attempt. The worker marks the blueprint failed when `fail_count > 3`.

| Blueprint type | How the worker reads the site |
| --- | --- |
| `empty_only` | Check for explicit empty-state text and the absence of listing cards. If either condition changes, restart discovery. Otherwise, go directly to verification. |
| ATS provider | Resolve the board identifier and read the applicant tracking system’s paginated API. |
| `html_list` | Render only when required, then parse matching job records from the HTML. |
| `json_api` | Call the configured endpoint and parse matching records from its response. |
| Deterministic crawl | Reuse the page and URL to extract JobPosting JSON-LD, RSS or Atom feeds, embedded JSON or public API references. |

For listing sources, the worker follows pagination before verification. If verification returns `INVALID`, the worker deactivates the blueprint and reruns the crawl workflow.

</details>

<details>
<summary><strong>Blueprint discovery and generation</strong></summary>

![Provider detection, structured data extraction and LLM generation feed the same dry run and verification checks](images/Blueprint%20Discovery.png)

1. Look for a supported ATS provider. If none matches, look for a recognized structured source. Either match lets the worker generate rules directly.
2. For other sites, inspect the page and render JavaScript if needed. Keep sample listings and paging controls in a sanitized DOM or API sample. Give the LLM that sample, the JSON schema and any errors from a previous attempt.
3. Check the proposed rules against the schema and allowed scope. Run the candidate, follow pagination and verify the results before storing and activating the version. Pass the verified jobs to reconciliation.
4. If scope, schema or verification checks fail, retry discovery while the retry count is below three. Once the limit is reached, flag the site for human review.

</details>

<details>
<summary><strong>Pagination</strong></summary>

![The worker resolves the next page, detects loops and checkpoints a continuation when the batch limit is reached](images/Pagination.png)

Use the blueprint’s paging rule to compute the next cursor, offset or URL. If the rule is missing, discover and test the parameters. Flag the site for review after three unsuccessful retries.

- When no pages remain or a request repeats, stop fetching and send the accumulated results to verification.
- At the batch limit, save the next request and seen IDs in Redis. Queue a continuation with the same run ID.
- Otherwise, fetch and parse the next page. Merge new IDs and repeat. If the page fails to load or adds no IDs, report a partial result for retry.

</details>

<details>
<summary><strong>Verification</strong></summary>

![Checks on counts, duplicates, required fields, URLs and coverage distinguish four crawl outcomes](images/Crawl%20Verification.png)

The worker compares the result count with the previous successful crawl, removes duplicates, checks consistency and validates required fields and job URLs. For nonempty results, it checks pagination and any total reported by the source. A zero count requires explicit evidence from the board.

| Outcome | Evidence | Effect on stored jobs |
| --- | --- | --- |
| `COMPLETE` | Valid listings cover the full board. | Insert or update observed jobs and deactivate missing jobs. |
| `PARTIAL` | Valid listings were found, but coverage is incomplete. | Insert or update observed jobs and preserve unseen jobs. |
| `CONFIRMED_EMPTY` | The board explicitly reports no openings and shows no listings. | Record the empty result and preserve existing jobs under the complete-only rule. |
| `INVALID` | Data checks failed or zero results lack explicit evidence. | Skip job changes and return to blueprint recovery. |

</details>

<details>
<summary><strong>Job reconciliation</strong></summary>

![Reconciliation inserts and updates jobs, conditionally deactivates missing jobs and commits crawl metadata](images/Job%20Reconciliation.png)

The worker compares verified records with stored jobs by company and canonical job URL. It inserts new postings and updates existing ones. Only `COMPLETE` authorizes marking unseen postings inactive. The worker then updates the career site’s crawl metadata and commits the changes.

</details>

### Emailing

![The odd-hour scheduler queues one digest per eligible user and records the notification time after delivery](images/Emailing.png)

Every odd hour, the scheduler groups subscriptions and preferences by user ID, skips users who disabled notifications and queues one entry per remaining user.

The email worker selects active jobs matching the user’s companies, titles, locations and employment types. It treats `coop`, `co-op` and `intern` as equivalent. It looks for postings after `last_notified_at`, using the previous 30 days for a first digest.

If there are no matches, the worker skips delivery. Otherwise, it groups jobs into expandable company sections, lists each title with its locations and employment type, and includes an unsubscribe button. After successful delivery, it updates `last_notified_at`.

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
