# Roadmap

1. **Crawler + job database.** Start with one real company website. Extract and persist jobs, then run the crawler again to verify it doesn’t create duplicates. Track newly discovered jobs separately from updates. A failed crawl must not mark existing jobs inactive.

2. **User + subscription databases.** Establish users, companies, and the relationship between them. Seed a test user and subscriptions through a script; a full API isn’t necessary yet.

3. **Notifications.** Prove the complete flow: crawl → store → match subscriptions → email. Record which jobs were included in each notification, and verify that rerunning it doesn’t resend already completed notifications.

4. **CRUD API.** Add the endpoints needed to manage users, company sources, and subscriptions. Database reads and writes needed by earlier steps will already exist; this step exposes the management interface.

5. **Message queue + scheduling.** Once the manually triggered flow works, automate it and add asynchronous processing, retries, and failure handling.
