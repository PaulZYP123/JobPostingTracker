# V2 Roadmap

Implement in order of importance and urgency. Add the minimal database access needed at each stage, and introduce queues after the manually triggered flow works.

1. **Crawler + job database + extraction.** Start with one real company website. Fetch and preserve job content, extract structured fields, and persist listings. Prefer structured website data or deterministic parsing; test LLM-assisted extraction where needed and validate its output. Enforce job uniqueness and track discovery, observation, and update times separately from posting dates. Verify that repeated crawls create no duplicates, changed listings are updated, failed extraction can be retried, and failed crawls do not deactivate existing jobs.

2. **User + subscription databases.** Establish users, company sources, and user-to-company subscription relationships using stable identifiers. Seed test users and subscriptions through a script. Confirm that multiple users can follow the same company and that each company needs only one crawl per run. Decide whether new subscribers receive existing listings or only newly discovered jobs.

3. **Notifications.** Prove the complete manual flow: crawl → extract → store → match subscriptions → email. Persist digest contents and delivery status in the user database. Verify that completed digests are not resent, failed deliveries can be retried, and jobs discovered after digest selection remain eligible for the next digest. Use stable digest identifiers and provider deduplication where supported; account for uncertain outcomes if sending succeeds but recording success fails.

4. **CRUD API.** Add endpoints to manage users, company sources, and subscriptions on top of the data access already used by the crawler and notification service. Validate inputs and references, and prevent duplicate subscriptions. Verify that subscription changes affect subsequent digests.

5. **Independent queues + scheduling.** Add separate crawl and notification queues, with one task per company crawl and one task per user digest. Configure the scheduler's timezone and the proposed 9 a.m. crawl and 10 a.m. digest schedules. Use available results at digest time and carry late discoveries into the next digest. Add bounded retries, failed-task handling, and crawl-run status tracking. Verify that duplicate task delivery, slow crawls, and worker restarts do not lose jobs or recreate completed digests.
