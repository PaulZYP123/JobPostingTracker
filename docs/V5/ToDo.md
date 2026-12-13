# V5 To Do

## Teammate A

Verification on December 13, 2026. All 102 backend tests passed. The live gateway health check returned HTTP 200 and reported PostgreSQL and Redis Streams.

| # | Task | Verification |
| --- | --- | --- |
| 1 | Send digests from the business email | **Open for Resend delivery.** The mocked Resend request used the configured `EMAIL_FROM` and the expected idempotency key. The running notification service reported SMTP, and this checkout had no Resend key configured. Delivery through Resend from the verified business domain remains unverified. |
| 2 | Migrate the CRUD API to Django REST Framework | **Verified.** Tests covered CRUD, existing aliases, validation, pagination, crawl-plan, gateway identity, session and CSRF checks, and permissions. The live Django CRUD and managed gateway health checks both succeeded. |
| 3 | Migrate application data to PostgreSQL on Google Cloud SQL | **Cutover and migrated rows verified.** All 1,603 source rows across 11 tables matched Cloud SQL staging field for field across the migrated columns. Production contained every source row, with 778 updated rows and 579 additional rows after the backup. The pre-cutover dump restored successfully in an isolated MySQL instance. The earlier application rollback rehearsal remains unverified in the available records. [Migration runbook](../postgres_cloud_sql_migration.md) |
| 4 | Configure Redis Streams and scale Cloud Tasks workers | **Verified.** Tests covered response correlation, write redelivery, and worker retry behavior. The staging report records concurrent requests against live Redis and Cloud Tasks rate limits, authentication, and a forced retry. [Staging results](../v5_redis_streams_and_cloud_tasks.md#5-observed-staging-verification-baseline-jobalerts-vm--cloud-sql--redis-7) |
| 5 | Implement the backend Agent Service | **Verified with a fake Gemini provider.** The propose and verify endpoints share the server-side API key and have input and provider error coverage. Live Gemini calls remain unverified. [Agent Service](../../backend/services/agent/README.md) |
| 6 | Add Workday support to the Crawling Service | **Verified with fixtures and public listings.** Tests cover board resolution, pagination, rate limits, and partial failures. Titles, locations, and posting paths matched samples from Adobe, NVIDIA, and Salesforce. [Workday adapter](../../backend/services/crawler/README.md#workday) |
| 7 | Read Career Site records and reconcile inactive postings | **Verified.** Tests confirm scheduled crawls include active sites without subscriptions and only deactivate missing postings after a complete, successful crawl. |
| 8 | Build one digest per user on odd hours | **Verified.** Tests cover subscriber grouping, active jobs, company, title and location matching, first digests, and retry behavior. A job discovered during delivery stays eligible for the next digest. |
| 9 | Add company search and update user and career-site CRUD | **Verified in the backend.** Tests cover case-insensitive search, developer edits, follow selections, subscription preservation, and access rules. |
| 10 | Schedule crawls on even hours and digests on odd hours | **Verified.** Scheduler tests cover midnight, daylight-saving transitions, and deduplication after restart. |
| 11 | Fix the 500-listing cutoff before index tuning | **Verified.** Tests cover matches beyond the first 500 listings and stable pagination across tied values. The repo includes a pre-index Cloud SQL and Cloud Tasks timing baseline. [Digest baseline](../v5_digest_query_baseline.md) |
| 12 | Normalize company names, locations, and URLs | **Verified in the backend.** Tests cover shared normalization across CRUD, discovery, crawling, and digest matching, including records saved before normalization. |

## Teammate B

1. Frontend. Add company search with the 200 ms retry, result selection, and manual and automatic discovery with confirmation.
2. Google Cloud API Gateway. Maintain the OpenAPI routes and HTTPS forwarding to the Django application gateway. Verify the browser's same-origin proxy path.
3. Browser authentication and authorization. Wire Google OAuth sign-in and sign-up, user and session storage in the Auth database, and sign-out. Preserve same-origin session and CSRF checks and coordinate backend permissions with Teammate A. [Open design question](Issues.md#issue-6--google-sign-in-and-session-storage)
4. Database indexing. Use the digest and queue baseline to tune and measure the V5 queries. [Digest baseline](../v5_digest_query_baseline.md)

## Left for next round

1. Implement the non-outsourcing crawling flow with script generation, isolated execution, output validation, and a human-review flag after three failed attempts. Store versions and failure counts in the Scripts database.
2. Optimize the workflow.
3. Add database sharding.
