# V1 Architecture

![Original JobPostingTracker architecture diagram showing subscription management, scheduled crawling, job storage, and email notifications](images/architecture.png)

## Services

The four planned services handle the workflow from managing subscriptions to delivering job updates.

| Service | Functionality |
| --- | --- |
| CRUD API | Provides endpoints to create, read, update, and delete users, company sources, and subscriptions. |
| Scheduler | Triggers scheduled company crawls and email digests. Once the message queue is implemented, enqueues company crawl tasks for workers to process. |
| Crawler | Checks company career websites, extracts job titles and URLs, and inserts or updates job records without creating duplicates. Tracks job availability after successful crawls. |
| Notification | Matches new job postings to each user’s subscriptions, sends email updates, and records completed notifications to avoid resending them. |

## Databases

| Database | Functionality |
| --- | --- |
| User | Stores user identifiers, email addresses, and notification timing information. |
| Subscription | Stores company names and career website URLs, along with the relationships linking users to the companies they follow. |
| Job | Stores job listings, including the company, job title, URL, discovery and update timestamps, and active or inactive status. |
