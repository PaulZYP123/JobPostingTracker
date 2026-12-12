# JobPostingTracker

JobPostingTracker is a group project that tracks job postings on company career websites and emails users about new opportunities.

The current prototype uses FastAPI to manage users, companies, and subscriptions. It crawls known career sites and sends digests based on user preferences.

## V4 launch plan

- **API and database** — Migrate the API to Django REST Framework and the application database to Google Cloud SQL. Align user preferences and career-site records with the V4 data model.
- **Frontend and access** — Build a React frontend with Google sign-in, Django sessions, and permissions for subscribers and staff.
- **Company discovery** — Queue discovery when a new company is added. Verify its career-site URL or flag the company for human review after four failed attempts.
- **Crawling and scheduling** — Add Workday support, configure Cloud Tasks for the expected workload, and crawl on the hour except at 9 a.m.
- **Email digests** — Send daily at 9 a.m. from a verified business address and match active jobs by company, title, and location. Fix the 500-listing cutoff before tuning database indexes.

The next round covers the non-outsourcing crawler for sites that require custom scripts, workflow optimization, and database sharding.

## V4 documentation

- [Architecture](docs/V4/architecture.md) — Workflow diagrams, services, database model, and planned tech stack.
- [To Do](docs/V4/ToDo.md) — Teammate assignments, implementation status, and next-round work.
- [Budget](docs/V4/Budget.md) — Prototype, production launch, and next-round cost estimates.
- [Teammate A prompt reference](docs/V4/Teammate%20A%20prompt%20-%20for%20reference.md) — Example prompts and verification steps for each assigned task.
