# V5 Architecture

V5 builds on the [V4 architecture](../V4/architecture.md). The [issue log](Issues.md) tracks the open design questions.

## API Gateway

The frontend sends an HTTP POST to the API Gateway. The gateway publishes the request to a Redis Stream. Backend services consume requests and publish results to a separate Redis response stream. The gateway returns the result to the frontend over HTTP.

![API Gateway with separate Redis request and response streams](images/API%20Gateway.png)

## CRUD

As the user types a company name, the frontend retries the search after 200 ms. CRUD searches the User database with a case-insensitive `ILIKE` match and returns company names and URLs. Selecting a result sends the selection to CRUD to update the user's record. Developers use curl to manage Career Site records.

![Company search, user selection, and developer CRUD](images/CRUD.png)

Use shared normalization rules for company names, locations, and URLs. Apply them in CRUD when saving or searching records, in Company Discovery when checking for existing sites, in Crawling when comparing URLs, and in Emailing when matching companies and locations. Preserve display values and keep distinct companies, locations, and pages separate.

## Company Discovery

If search finds no company, the user clicks **Add New**. In manual mode, the user enters the company name and careers URL. In automatic mode, Agent A proposes the URL. Agent B verifies that the URL is a job-posting site for the company. If verification fails, the user receives a hint and can try manual entry.

After verification, the workflow checks the Career Site database. Show the matched company name and careers URL, plus its location if known. Ask the user to confirm the match. On confirmation, reuse the existing record or create a career-site record, then save the selection through CRUD. If the user rejects it, let them correct their input or try discovery again.

![Manual and automatic discovery, verification, and existing-site reuse](images/Company%20Discovery.png)

## Crawling

Cron reads company names and websites from the Career Site database and queues crawls through Cloud Tasks at the start of each even-numbered hour in the configured application time zone. The crawler loads the associated jobs and collects the current listings. It skips reprocessing known URLs, structures new postings, and compares the full set of current URLs with stored URLs to identify inactive postings. It updates the Job database with the results.

- For outsourced job boards, the crawler selects the provider script, resolves the site's board identifier, and calls the provider API.
- In the next round, the crawler tests and reuses an existing script if it passes. If the script is missing or fails, an LLM generates one and the workflow records its version in the Scripts database.
- The test runs the script, requires structured output with at least three populated fields, and saves the output locally. An LLM then checks the output against the site. A passing script is marked ready for reuse. After three failed attempts, the workflow sets **Human Review Needed** on the career-site record.

![Even-hour crawl, provider routing, script validation, and human review](images/Crawling.png)

## Emailing

At the start of each odd-numbered hour in the same time zone, cron reads the User database, combines preferences by user ID, and queues one Cloud Tasks job per user. The email worker selects active jobs that match the user's companies, job titles, and locations. It includes jobs newer than the last notification time. If that time is empty, it includes all active matches. The worker sends an email only when there are matches and updates the last notification time after sending.

![Odd-hour email queue, job filtering, and notification timestamp update](images/Emailing.png)

## Services

| Service | Role |
| --- | --- |
| API Gateway | Routes HTTP requests and backend responses through separate Redis Streams. |
| CRUD API | Searches company names and manages user records and career sites. |
| Company Discovery | Verifies manually entered or automatically proposed career sites and checks for existing records. |
| Scheduler | Queues crawls on even hours and digests on odd hours. |
| Crawler | Collects jobs using provider APIs or tested scripts and marks inactive postings. |
| Emailing | Matches jobs to user preferences, sends digests, and records the last notification time. |

## Databases

| Database | Stores |
| --- | --- |
| User | User IDs, email addresses, company lists, target job titles, locations, and last notification times. |
| Career Site | Company IDs, unique company names, website URLs, and Human Review Needed flags. |
| Job | Company names, job titles, locations, qualifications, posting URLs, timestamps, and active status. |
| Scripts | Company IDs, script versions and bodies, validation status, and failure counts. |

## Tech Stack

| Prototype | Production Level (Planned) | What it does |
| --- | --- | --- |
| Python, FastAPI, Uvicorn, and Pydantic | Python, Django, and Django REST Framework (DRF) | **Backend.** Serves APIs and task endpoints and validates requests. |
| curl and FastAPI's interactive docs | React, TypeScript, Vite, and Django Admin for staff | **Frontend.** Lets users find and follow companies and set job and email preferences. Staff can manage company records and review discovery results in Django Admin. |
| Cloud Tasks shared token for worker endpoints | Google sign-in via django-allauth, Django sessions, and DRF session authentication | **Authentication.** Signs users in on the same HTTPS origin as the API and uses CSRF protection for requests that change data. Worker endpoints use separate service credentials. |
| — | DRF permissions and ownership checks, plus Django staff permissions | **Authorization.** Limits subscribers to their own records and restricts company management to staff. The API filters subscription lists by the signed-in user and assigns ownership on the server. |
| MySQL via PyMySQL | PostgreSQL on Google Cloud SQL | **Database.** Supports the `ILIKE` search and stores user preferences, career sites, job listings, and crawler scripts. |
| Python scheduler and Google Cloud Tasks, with an in-memory dispatcher for tests | Cron, Cloud Tasks, and Redis Streams | **Scheduling and queues.** Redis Streams carries gateway requests and responses. Cron uses Cloud Tasks for even-hour crawls and odd-hour digests. |
| HTTPX, Beautiful Soup, ATS data, and JSON-LD | Same tools, using verified career sites | **Crawler.** Collects structured listings via provider APIs or tested site-specific scripts. |
| Optional fallback extraction via OpenAI or Google Gemini | OpenAI or Google Gemini with direct tool calling and Pydantic validation | **LLM.** Proposes and verifies career-site URLs, generates site-specific crawlers, and checks their output against the source site. |
| Gmail SMTP, with a local file outbox fallback | Resend API with a verified business domain | **Email.** Sends job digests. The local outbox supports development. |
| pytest with database-backed tests | pytest and end-to-end email delivery checks | **Testing.** Tests the API, background workflows, and delivery through the production email provider. |

See [Budget](Budget.md) for prototype and production cost estimates.
