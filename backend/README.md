# JobPostingTracker

JobPostingTracker is a group project that tracks job postings on company career websites and emails users about new opportunities.

The [Django CRUD API](services/crud-api/README.md) manages user profiles, company search, career sites, and subscriptions. It crawls known career sites and sends digests based on user preferences.

## V5 launch plan

- **API and database** — Migrate to Django REST Framework and PostgreSQL on Google Cloud SQL. Normalize company names, locations, and URLs wherever they are stored or compared.
- **API Gateway** — Use Google Cloud API Gateway with OpenAPI to route HTTPS requests to Django. Django uses separate Redis Streams to send queued requests to workers and receive their responses.
- **Frontend and access** — Build a React frontend with case-insensitive company search, Google sign-in, Django sessions, and permissions for users and staff.
- **Company Discovery** — Let users enter a careers URL or request an automatic suggestion. Verify the site and ask the user to confirm the company before saving the selection.
- **Crawling** — Scheduled crawls use active Career Site records and supported ATS adapters, including Workday. Missing listings become inactive only after a complete, successful crawl. Even-hour scheduling remains planned.
- **Email digests** — Every odd hour, queue one digest per active subscriber. Match active listings across all pages by company, job title, and location. Track delivered jobs individually.

The next round covers custom crawler scripts, workflow optimization, and database sharding.

## V5 documentation

- [Architecture](../docs/V5%20%28second%20sprint%29/architecture.md) — Workflow diagrams, services, data model, and planned tech stack.
- [To Do](../docs/V5%20%28second%20sprint%29/ToDo.md) — Teammate assignments, prototype status, and next-round work.
- [Budget](../docs/V5%20%28second%20sprint%29/Budget.md) — Prototype, launch, and next-round cost estimates.
- [Issues](../docs/V5%20%28second%20sprint%29/Issues.md) — Open design questions.
- [Teammate A prompt reference](../docs/V5%20%28second%20sprint%29/Teammate%20A%20prompt%20-%20for%20reference.md) — Example prompts and verification steps.
