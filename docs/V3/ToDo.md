# To Do (Order by Urgency)

1. Emailing by the business email
2. Authentication / Authorization
3. Filter out non-target jobs
4. Front-end
5. Automatically add rows in subscription database
6. Database indexing
7. Optimize the workflow
8. Database sharding

## Finished

Implementation status for the components in the [V3 architecture](architecture.md).

### Services

| Service | Status | Current behavior and missing parts |
| --- | --- | --- |
| CRUD API | Partially implemented | Supports CRUD for users, companies, and subscriptions. Authentication and authorization for user and developer operations are still missing. |
| Scheduler | Partially implemented | Queues crawls and digests through Cloud Tasks. The built-in scheduler runs both workflows in the same daily or hourly mode. V3 still needs hourly discovery and a schedule that runs crawls hourly and digests daily at 9 a.m. |
| Company discovery | Not implemented | Needs to find followed companies missing from the Subscription database, queue them, and use two agents to find and verify career sites. It also needs to save verified URLs or a company record with a blank URL after four failed attempts. |
| Crawler | Implemented | Fetches known career sites and saves structured listings. It skips repeat extraction when content is unchanged and updates changed listings. Target filtering currently happens during digest preparation. |
| Emailing | Partially implemented | Matches jobs by subscription and by title or department keywords, supports Resend and SMTP, and records the last successful send. Business sender setup and delivery verification remain open. The V3 digest rules still call for using the last notification time as the cutoff and including all matching jobs on the first send. Current selection uses subscription settings and delivery history. |

### Databases

| Database | Status | Current behavior and missing parts |
| --- | --- | --- |
| User | Implemented | Stores user IDs, emails, last notification times, and digest history. Followed companies and target job preferences are stored in the Subscription database. |
| Subscription | Partially implemented | Stores company names, career URLs, and user-to-company subscriptions with target jobs. Automatic company record creation and the workflow for companies awaiting a verified career URL are still missing. |
| Job | Implemented | Stores company details, job titles, URLs, timestamps, and active status, plus crawl runs and raw job snapshots. |
