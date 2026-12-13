# JobPostingTracker

JobPostingTracker is a group project that tracks job postings on company career websites and emails users about new opportunities.

The current prototype uses FastAPI to manage users, companies, and subscriptions. It crawls known career sites and sends digests based on user preferences.

## V5 launch plan

- **API and database** — Migrate to Django REST Framework and PostgreSQL on Google Cloud SQL. Normalize company names, locations, and URLs wherever they are stored or compared.
- **API Gateway** — Use Google Cloud API Gateway with OpenAPI to route HTTPS requests to Django. Django uses separate Redis Streams to send queued requests to workers and receive their responses.
- **Frontend and access** — Build a React frontend with case-insensitive company search, Google sign-in, Django sessions, and permissions for users and staff.
- **Company Discovery** — Let users enter a careers URL or request an automatic suggestion. Verify the site and ask the user to confirm the company before saving the selection.
- **Crawling** — Add Workday support and queue crawls through Cloud Tasks on even hours. Mark missing listings inactive after a complete crawl.
- **Email digests** — Check for new active jobs on odd hours. Send from a verified business address when jobs match the user's companies, titles, and locations. Fix the 500-listing cutoff before tuning database indexes.

The next round covers custom crawler scripts, workflow optimization, and database sharding.

## V5 documentation

- [Architecture](docs/V5/architecture.md) — Workflow diagrams, services, data model, and planned tech stack.
- [To Do](docs/V5/ToDo.md) — Teammate assignments, prototype status, and next-round work.
- [Budget](docs/V5/Budget.md) — Prototype, launch, and next-round cost estimates.
- [Issues](docs/V5/Issues.md) — Open design questions.
- [Teammate A prompt reference](docs/V5/Teammate%20A%20prompt%20-%20for%20reference.md) — Example prompts and verification steps.
