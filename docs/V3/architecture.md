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
