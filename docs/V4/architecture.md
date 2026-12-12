# V4 Architecture

V4 covers the CRUD API, event-driven company discovery, scheduled crawling, and daily email digests.

## CRUD

Users and developers access the CRUD API with curl. User operations manage records in the User database, including email addresses, company lists, target job titles, locations, and last notification times. Developer operations manage company records in the Career Site database.

![CRUD flows for users and developers](images/CRUD.png)

## Company Discovery

When a row is added to the User database, a listener attempts to insert the company name into the Career Site database. A duplicate company name ends the workflow without creating a task. A successful insert queues the company name and ID for discovery.

Agent A proposes a career-site URL and Agent B verifies that it is the company's job-posting site. If verification fails, Agent A tries a different site. On success, the workflow saves the verified URL. After four failed attempts, it sets the company's Human Review Needed flag.

![Company discovery triggered by a new user record](images/Company%20Discovery.png)

## Crawling

The crawl cron job runs at the top of each hour except 9 a.m. It reads company names and websites from the Subscription database and queues a crawl for each site. The crawler looks up known job titles and URLs, skips URLs already stored, and extracts structured data from new postings. It compares the listings found in the current crawl with stored listings to identify postings that should be marked inactive.

- For outsourced job boards, the crawler routes to the provider-specific script, resolves the board identifier, and calls the provider API for structured listings.
- For other sites, the crawler tests and reuses an existing script if it passes. If no script exists or the test fails, an LLM generates a script. The workflow records the script version, runs it, checks that it returns structured data with at least three populated fields, and stores the output locally. An LLM then checks the output against the site. A passing script has its status updated for reuse. After three failed attempts, the workflow flags the career site for human review.

![Hourly crawl queue and job extraction](images/Crawling.png)

## Emailing

At 9 a.m. each day, a cron job pulls records from the User database, combines preferences by user ID, and queues one task per user. The email worker selects active jobs that match the user's companies, target job titles, and locations. It includes jobs posted after the user's last notification time, or all matching jobs if that time is empty. When there are matching jobs, the worker sends the digest and then updates the user's last notification time.

![Daily email digest and notification timestamp update](images/Emailing.png)

## Services

| Service | Role |
| --- | --- |
| CRUD API | Manages user records and company career-site records. |
| Scheduler | Queues crawls at the top of each hour except 9 a.m. and email digests daily at 9 a.m. |
| Company discovery | Listens for new user records and queues newly added companies. Two agents propose and verify career sites. |
| Crawler | Uses job board APIs or tested scripts to collect and structure postings and mark inactive listings. |
| Emailing | Matches listings to user preferences, sends digests, and records the last notification time. |

Company discovery, crawling, and email digests use message queues. The emailing service uses an email provider for delivery.

## Databases

| Database | Stores |
| --- | --- |
| User | User IDs, email addresses, company lists, target job titles, locations, and last notification times. |
| Career Site | Company IDs, unique company names, website URLs, and Human Review Needed flags. |
| Subscription | Supplies the company names and websites used to queue crawls. |
| Job | Company names, job titles, locations, qualifications, posting URLs, timestamps, and active status. |
| Scripts | Company IDs, script versions and bodies, status, and failure counts. |

## Tech Stack

| Prototype | Production Level (Planned) | What it does |
| --- | --- | --- |
| Python, FastAPI, Uvicorn, and Pydantic | Python, Django, and Django REST Framework (DRF) | **Backend.** Serves APIs and task endpoints and validates requests. |
| curl and FastAPI's interactive docs | React, TypeScript, Vite, and Django Admin for staff | **Frontend.** Lets users find and follow companies and set job and email preferences. Staff can manage company records and review discovery results in Django Admin. |
| Cloud Tasks shared token for worker endpoints | Google sign-in via django-allauth, Django sessions, and DRF session authentication | **Authentication.** Signs users in on the same HTTPS origin as the API and uses CSRF protection for requests that change data. Worker endpoints use separate service credentials. |
| — | DRF permissions and ownership checks, plus Django staff permissions | **Authorization.** Limits subscribers to their own records and restricts company management to staff. The API filters subscription lists by the signed-in user and assigns ownership on the server. |
| MySQL via PyMySQL | Google Cloud SQL | **Database.** Stores users, subscriptions, job listings, and delivery history. |
| Python scheduler and Google Cloud Tasks, with an in-memory dispatcher for tests | Python scheduler and Google Cloud Tasks with separate schedules | **Scheduling and queues.** Queues discovery on new company inserts, crawls hourly except at 9 a.m., and digests daily at 9 a.m. |
| HTTPX, Beautiful Soup, ATS data, and JSON-LD | Same tools, using verified career sites | **Crawler.** Collects structured listings via provider APIs or tested site-specific scripts. |
| Optional fallback extraction via OpenAI or Google Gemini | OpenAI or Google Gemini with direct tool calling and Pydantic validation | **LLM.** Proposes and verifies career-site URLs, generates site-specific crawlers, and checks their output against the source site. |
| Gmail SMTP, with a local file outbox fallback | Resend API with a verified business domain | **Email.** Sends job digests. The local outbox supports development. |
| pytest with database-backed tests | pytest and end-to-end email delivery checks | **Testing.** Tests the API, background workflows, and delivery through the production email provider. |

See [Budget](Budget.md) for prototype and production cost estimates.
