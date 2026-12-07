# V3 Architecture

V3 covers the CRUD API and three scheduled workflows for company discovery, crawling, and email digests.

## CRUD

Users and developers access the CRUD API with curl. User operations manage records in the User database, and developer operations manage company records in the Subscription database.

![CRUD flows for users and developers](images/crud.png)

## Company Discovery

An hourly job deduplicates the companies users follow and queues those missing from the Subscription database. One agent proposes a career site and a second verifies it. A verified URL is saved with the company name. After four failed attempts, the workflow saves the company name with an empty website field.

![Hourly company discovery and career-site verification](images/company-discovery.png)

## Crawling

An hourly job reads company websites from the Subscription database and queues a crawl for each source. The crawler checks the Job database for known URLs, skips those URLs, and extracts structured listings from newly found postings.

![Hourly crawl queue and job extraction](images/crawling.png)

## Emailing

A daily 9 a.m. job queues one digest per user. The email worker selects jobs that match the user's companies and target titles and are newer than their last notification. If there is no previous notification, it includes all matching jobs. After sending the email, the worker updates the user's last notification time.

![Daily email digest and notification timestamp update](images/emailing.png)

## Services

| Service | Role |
| --- | --- |
| CRUD API | Manages user records and company career-site records. |
| Scheduler | Queues company discovery and crawling every hour and email digests daily at 9 a.m. |
| Company discovery | Uses two agents to find and verify career sites for companies users follow. |
| Crawler | Fetches job postings from known career sites and saves structured listings. |
| Emailing | Matches listings to user preferences, sends digests, and records the last notification time. |

The scheduled workflows use message queues for discovery, crawling, and digests. The emailing service uses an email provider for delivery.

## Databases

| Database | Stores |
| --- | --- |
| User | User IDs, email addresses, followed companies, target jobs, and last notification times. |
| Subscription | Company names and career-site URLs. |
| Job | Company names, job titles, posting URLs, timestamps, and active status. |

## Tech Stack

| Prototype | Production Level (Planned) | What it does |
| --- | --- | --- |
| Python, FastAPI, Uvicorn, and Pydantic | Python, Django, and Django REST Framework (DRF) | **Backend.** Serves APIs and task endpoints and validates requests. |
| curl and FastAPI's interactive docs | React, TypeScript, Vite, and Django Admin for staff | **Frontend.** Lets users find and follow companies and set job and email preferences. Staff can manage company records and review discovery results in Django Admin. |
| Cloud Tasks shared token for worker endpoints | Google sign-in via django-allauth, Django sessions, and DRF session authentication | **Authentication.** Signs users in on the same HTTPS origin as the API and uses CSRF protection for requests that change data. Worker endpoints use separate service credentials. |
| — | DRF permissions and ownership checks, plus Django staff permissions | **Authorization.** Limits subscribers to their own records and restricts company management to staff. The API filters subscription lists by the signed-in user and assigns ownership on the server. |
| MySQL via PyMySQL | Google Cloud SQL | **Database.** Stores users, subscriptions, job listings, and delivery history. |
| Python scheduler and Google Cloud Tasks, with an in-memory dispatcher for tests | Python scheduler and Google Cloud Tasks with separate schedules | **Scheduling and queues.** Queues company discovery and crawls hourly and sends digests daily at 9 a.m. in V3. |
| HTTPX, Beautiful Soup, ATS data, and JSON-LD | Same tools, using verified career sites | **Crawler.** Fetches career pages and extracts structured job listings. |
| Optional fallback extraction via OpenAI or Google Gemini | OpenAI or Google Gemini with direct tool calling and Pydantic validation | **LLM.** Extracts job details when parsers fall short and helps find career URLs when initial checks cannot verify a match. |
| Gmail SMTP, with a local file outbox fallback | Resend API with a verified business domain | **Email.** Sends job digests. The local outbox supports development. |
| pytest with database-backed tests | pytest and end-to-end email delivery checks | **Testing.** Tests the API, background workflows, and delivery through the production email provider. |

See [Budget](Budget.md) for prototype and production cost estimates.
