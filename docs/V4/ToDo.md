# To Do (Order by Urgency)

## Teammate A

1. Emailing by the business email
2. Refactor API endpoints Code from FastAPI/Uvicorn to Django
3. Refactor Database From MySQL/PostgreSQL to Google Cloud SQL
4. Configure the message queue to scale
5. Implement the Company Discovery Service according to the design
6. Add a Workday flow to the Crawling Service's outsourcing path
7. Adjust the Crawling Service to match the design, leaving the non-outsourcing flow for the next round
8. Adjust the Emailing Service to match the design
9. Adjust the CRUD Service to match the design
10. Change the cron job time
11. Fix the 500-listing cutoff before tuning indexes

## Teammate B

1. Front-end
2. Authentication / Authorization
3. Database indexing

## Left for next round

1. Implement the non-outsourcing flow in the Crawling Service
2. Optimize the workflow
3. Database sharding

## Finished

The tables show what the prototype already supports and what remains for the [V4 architecture](architecture.md).

### Services

| Service | Prototype status | V4 launch work |
| --- | --- | --- |
| CRUD API | FastAPI endpoints manage users, companies, and subscriptions. | Migrate the endpoints to Django REST Framework. Align user and career-site operations with the V4 data model and enforce user and developer permissions. |
| Frontend and access control | The API is accessible through curl and FastAPI's interactive docs. | Build the React frontend and add Google sign-in, session authentication, and authorization for users and staff. |
| Scheduler and queues | The Python scheduler queues crawl and digest tasks through Cloud Tasks, with daily and hourly modes. | Schedule crawls on the hour except at 9 a.m. and digests daily at 9 a.m. Tune queue concurrency and retries for discovery, crawling, and emailing. |
| Company discovery | Planned. | On a new user record, insert the company if it is missing from the Career Site database and queue discovery. Use two agents to propose and verify a URL. Save the verified URL or set Human Review Needed after four failed attempts. |
| Crawling | Fetches known career sites through supported ATS adapters and page parsers, and saves structured jobs. | Add Workday support, fix the 500-listing cutoff, align known-URL handling with the design, and reconcile inactive postings after a complete crawl. |
| Emailing | Builds digests from subscriptions and job keywords, supports Resend and SMTP, and records successful delivery. | Configure and verify the business sender. Match active jobs by company, title, and location. Use the last notification time as the cutoff, include all matches on the first send, and update the timestamp after successful delivery. |

### Databases

| Data | Prototype status | V4 launch work |
| --- | --- | --- |
| Hosting | The prototype uses MySQL. | Migrate the application database to Google Cloud SQL and verify the migrated data. |
| User and subscriptions | User records store email and notification history. Subscriptions link users to companies and store target job preferences. | Align the data model with V4's company, job title, and location preferences. Keep the subscription data needed to queue crawls available to the scheduler. |
| Career Site | Existing company records store names and career URLs. | Support unique company names, URL verification, and the Human Review Needed flag. |
| Job | Stores listings, locations, URLs, timestamps, active status, crawl runs, and raw snapshots. The schema already defines basic indexes. | Review and tune indexes after the 500-listing cutoff fix, using the resulting crawl and digest queries. |

### Next round

The non-outsourcing crawler will add script generation, isolated execution, output validation, and a human-review flag after three failed attempts. The Scripts database will store company IDs, script versions and bodies, status, and failure counts. Workflow optimization and database sharding are also deferred.
