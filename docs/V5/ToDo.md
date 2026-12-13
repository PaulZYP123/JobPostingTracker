# To Do (Order by Urgency)

## Teammate A

1. Emailing by the business email
2. Refactor API endpoints Code from FastAPI/Uvicorn to Django
3. Migrate the application data to PostgreSQL on Google Cloud SQL
4. Configure Redis Streams for backend handlers and scale the Cloud Tasks workers
5. Implement the backend Agent Service
6. Add a Workday flow to the Crawling Service's outsourcing path
7. Align the Crawling Service with the Career Site database and reconcile inactive postings
8. Build one digest per user on odd hours from active, matching jobs
9. Add company search and update user and career-site CRUD
10. Schedule crawls on even hours and digests on odd hours
11. Fix the 500-listing cutoff before tuning indexes
12. Normalize company names, locations, and URLs in CRUD, Company Discovery, Crawling, and Emailing where those values are stored or compared.

## Teammate B

1. Front-end. Add company search with the 200 ms retry, result selection, and manual and automatic discovery with confirmation.
2. Configure and deploy Google Cloud API Gateway. Publish the OpenAPI routes, route HTTPS requests to the Django adapter, and verify backend authentication.
3. Authentication / Authorization. Preserve same-origin sessions and CSRF through the frontend API proxy. Coordinate trusted gateway access and backend permissions with Teammate A.
4. Database indexing

## Left for next round

1. Implement the non-outsourcing flow in the Crawling Service
2. Optimize the workflow
3. Database sharding

## Finished

The tables show what the prototype already supports and what remains for the [V5 architecture](architecture.md).

### Services

| Service | Prototype status | V5 launch work |
| --- | --- | --- |
| CRUD API | FastAPI endpoints manage users, companies, and subscriptions. | Migrate the endpoints to Django REST Framework. Add case-insensitive company search, align user and career-site operations with the V5 data model, and enforce user and developer permissions. |
| Frontend and access control | The API is accessible through curl and FastAPI's interactive docs. | Build the React company search and selection flows, including Add New and confirmation. Add Google sign-in, session authentication, and authorization for users and staff. |
| API Gateway | Planned. | Deploy Google Cloud API Gateway and configure OpenAPI routes to the authenticated Django HTTPS backend. |
| Django HTTP adapter | Planned. | Verify the gateway's identity, then bridge queued operations to Redis and return the matching worker result. |
| Scheduler and queues | The Python scheduler queues crawl and digest tasks through Cloud Tasks, with daily and hourly modes. | Use Redis Streams between the Django adapter and backend workers. Use Cloud Tasks for even-hour crawls and odd-hour digests. Tune worker concurrency and retries. |
| Agent Service | Planned. | Expose two backend API endpoints, one for Agent A and one for Agent B. Both agents use the same server-side LLM API key. |
| Company discovery | Planned. | Start discovery from Add New. Use the Agent Service to propose or verify a careers URL. Ask the user to confirm before reusing or creating a career-site record and saving the selection. |
| Crawling | Fetches known career sites through supported ATS adapters and page parsers, and saves structured jobs. | Queue sites from the Career Site database. Add Workday support, skip reprocessing known URLs, and reconcile inactive postings after a complete crawl. |
| Emailing | Builds digests from subscriptions and job keywords, supports Resend and SMTP, and records successful delivery. | Configure and verify the business sender. Match active jobs by company, title, and location. Use the last notification time as the cutoff, include all matches on the first send, and update the timestamp after successful delivery. Fix the digest query's 500-listing cutoff before index tuning. |

### Databases

| Data | Prototype status | V5 launch work |
| --- | --- | --- |
| Hosting | The prototype uses MySQL. | Migrate the application database to PostgreSQL on Google Cloud SQL and verify the migrated data. |
| User and subscriptions | User records store email and notification history. Subscriptions link users to companies and store target job preferences. | Preserve existing subscriptions and support company, job title, and location preferences. Make company names and URLs available to search. |
| Career Site | Existing company records store names and career URLs. | Support unique company names, URL verification, and the Human Review Needed flag. |
| Job | Stores listings, locations, URLs, timestamps, active status, crawl runs, and raw snapshots. The schema already defines basic indexes. | Review and tune indexes after the 500-listing cutoff fix, using the resulting crawl and digest queries. |

### Next round

The non-outsourcing crawler will add script generation, isolated execution, output validation, and a human-review flag after three failed attempts. The Scripts database will store company IDs, script versions and bodies, status, and failure counts. Workflow optimization and database sharding are also deferred.
