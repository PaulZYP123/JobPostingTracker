# JobPostingTracker

Monorepo containing both the **backend** services and **frontend** web application for JobPostingTracker (V5).

## Repository Layout

- **`backend/`** — Python backend services & database layer:
  - `backend/services/crud-api/` — Django + DRF CRUD API & V5 Google Cloud API Gateway HTTP adapter (Redis 7 Request/Response Streams)
  - `backend/services/crawler/` — Career site crawler (Greenhouse, Lever, Ashby, SmartRecruiters, Workday, JSON-LD, HTML)
  - `backend/services/notification/` — Digest matching & email delivery service (Resend / SMTP / file outbox)
  - `backend/services/scheduler/` — Timezone-aware even/odd hour scheduler & Google Cloud Tasks push workers
  - `backend/services/agent/` — Company discovery Agent A (propose) & Agent B (verify + existing-site check)
  - `backend/services/api-gateway/` — Google Cloud API Gateway OpenAPI 2.0 specification
  - `backend/databases/` — Dual-engine PostgreSQL (Cloud SQL) / MySQL repositories, schemas, migrations & shared normalization
  - `backend/scripts/` — Staging Cloud Tasks configuration & PostgreSQL pre-index benchmark scripts
  - See [backend/README.md](backend/README.md) for backend details.
- **`frontend/`** — React + TypeScript + Vite web application (migrated from `jobalerts-frontend-vm`), including Nginx same-origin `/api/*` proxy config (`frontend/nginx/jobalerts-frontend.conf`). See [frontend/README.md](frontend/README.md) and [frontend/API.md](frontend/API.md).
- https://34-70-78-78.sslip.io/
- **`docs/`** — Architecture specs, migration runbooks, staging configuration, and pre-index query baselines.
