# V2 Architecture

V2 separates crawling and email delivery into independent queued workflows and adds an LLM-assisted extraction step for job pages. The diagram shows the proposed workflow; the implementation considerations below refine its handling of updates, subscriptions, and retries.

![Original V2 architecture diagram showing separate crawl and email queues, LLM-assisted job extraction, and user, subscription, and job databases](images/architecture.png)

## Services

| Service | Functionality |
| --- | --- |
| CRUD API | Provides endpoints to create, read, update, and delete users, company sources, and subscriptions. |
| Scheduler | Schedules company crawls at 9 a.m. and email digests at 10 a.m., using a configured timezone. Enqueues one crawl task per company and one notification task per user and digest. |
| Crawler | Fetches company career pages, discovers job URLs, and stores or updates job listings. Uses structured website data or a deterministic parser where available, with the external LLM API assisting extraction when needed. |
| Notification | Matches jobs to user subscriptions, prepares email digests, sends them, and records delivery status and the included jobs. |

## Databases

| Database | Functionality |
| --- | --- |
| User | Stores user identifiers and email addresses, plus notification timing, digest contents, and delivery status needed to track notifications and retries. |
| Subscription | Stores company identifiers, names, and career website URLs, along with user-to-company subscription relationships. |
| Job | Stores company references, job identifiers, titles, URLs, extracted details, and active or inactive status. Keeps discovery time (`first_seen_at`), last observation time (`last_seen_at`), and content update time separately from the employer's posting date (`posted_at`), when available. |

## Queues and Extraction

- **Crawl queue:** Carries company identifiers and crawl-run identifiers so crawler workers can process and retry company tasks independently.
- **Notification queue:** Carries user and digest identifiers so email delivery can scale and retry independently of crawling.
- **LLM API:** An external dependency used by the crawler, not an additional application service. Validate extracted fields before saving. Treat page content as data rather than instructions, and preserve fetched content so extraction can be retried without downloading it again.

## Implementation Considerations

- Recheck known URLs for updates and availability; skip repeated extraction only when content is unchanged. Enforce job uniqueness using a company and source job identifier or canonical URL.
- Mark missing jobs inactive only after a successful, complete crawl. A failed or partial crawl must not deactivate existing listings.
- A 10 a.m. digest does not imply that the 9 a.m. crawl has completed. Initially, include available results and carry late discoveries into the next digest; track crawl completion separately.
- Use discovery and delivery records to select notifications, not the employer's posting date or a last-notification timestamp alone. Persist each digest's included jobs and delivery status, and define whether new subscribers receive existing jobs.
- Use stable task and digest identifiers to make repeated processing safe. Use email-provider deduplication where supported; a crash after sending but before recording success otherwise leaves an ambiguous delivery outcome.
- Keep subscriptions as explicit user-to-company relationships using identifiers rather than company names. Repeated database symbols in the diagram refer to the same three logical databases.
