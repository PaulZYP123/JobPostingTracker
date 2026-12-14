# V5 CRUD API

Django REST Framework uses the same PostgreSQL repositories as the crawler and digest worker. MySQL remains supported. Both the direct routes and the Redis gateway worker execute the same CRUD operations.

## Run locally

Use an isolated development database. Set the database variables and a server-side `GATEWAY_DEVELOPER_API_KEY` before starting the service. Set a stable, private `DJANGO_SECRET_KEY` for multiple workers or persistent sessions. Otherwise the signing key changes on restart.

```bash
PYTHONPATH=. .venv/bin/python services/crud-api/manage.py runserver 127.0.0.1:8002
```

## Routes and access

The examples use `/api/v1`. Root aliases work too. The backend's `/gateway/api/v1` routes also verify the gateway's OIDC token.

| Request | Access |
| --- | --- |
| GET /health, /companies, /companies/{id} | Public. Only active companies and catalog fields are visible to non-staff callers. |
| GET /auth/csrf, GET/POST/DELETE /auth/session (under `/gateway/api/v1`) | Browser authentication via Google OAuth ID token + CSRF + nonce, backed by Django `auth_user` and `django_session` tables. |
| POST /discovery/tasks, GET /discovery/tasks/{id}, POST /discovery/tasks/{id}/confirm | Authenticated subscribers (owner-scoped) or staff. Runs Agent A/B verification, checks Career Site DB, and creates/reuses and subscribes on confirmation. |
| GET /users, /users/{id}, PATCH or DELETE /users/{id} | Subscribers can only see and manage their own profile. Staff can manage all profiles. |
| POST /users, GET /crawl-plan | Staff or developer |
| POST /companies, PATCH or DELETE /companies/{id} | Staff or developer |
| GET or POST /subscriptions, GET, PATCH or DELETE /subscriptions/{id} | Own subscriptions or staff. Subscriber ownership is assigned on the server. |
| /admin/ | Django Admin for staff users. |

Use the developer key only from a trusted client or server. Never embed it in browser code. Browser sign-in uses Django's `auth_backends.GoogleBackend` and DRF `SessionAuthentication` with PostgreSQL-backed sessions (`jobalerts_session`), `CsrfViewMiddleware`, and `X-CSRFToken` enforcement. Run `PYTHONPATH=. .venv/bin/python services/crud-api/manage.py migrate` to initialize Django's auth, session, and admin tables in the Auth database (`DJANGO_AUTH_DATABASE` / `POSTGRES_USERS_DATABASE`).

## Try the API

Run these in a shell with the same developer key as the local service. Use a fresh test database for the create requests.

```bash
base=http://127.0.0.1:8002/api/v1
auth="X-Developer-Key: $GATEWAY_DEVELOPER_API_KEY"

curl -sS "$base/companies" -H "$auth" --json \
  '{"company_id":"acme","name":"Acme Labs","career_url":"https://jobs.example.org/acme","human_review_needed":true}'
curl -sS "$base/companies?q=cMe&active_only=true"

curl -sS "$base/users" -H "$auth" --json \
  '{"user_id":"usr_demo","email":"demo@example.org","followed_company_ids":["acme"],"target_titles":["Backend","Data"],"locations":["Toronto","Remote"]}'
curl -sS -X PATCH "$base/users/usr_demo" -H "$auth" --json '{"locations":["London"]}'
curl -sS "$base/users/usr_demo" -H "$auth"
curl -sS -X PATCH "$base/companies/acme" -H "$auth" --json '{"human_review_needed":false}'
```

- Search with q or search. PostgreSQL ILIKE matches part of a name or ID. Percent signs and underscores match literally. Search returns up to 50 results by default, with a limit of 1–500. Each catalog entry contains id, name, career_url and is_active.
- Pass selected IDs as followed_company_ids (also accepted as company_ids or followed_companies). Selections add or reactivate subscriptions. Repeated selections keep the original subscription ID, filters and dates. Omitted IDs and an empty list leave existing subscriptions intact. To unfollow, PATCH the subscription with `{"is_active":false}` or DELETE it. Unknown and inactive selections return 422 without saving profile changes.
- target_titles and locations are user defaults. Omission preserves values and an empty array clears a filter. Nonempty per-company target_jobs and target_locations take priority independently. last_notified_at is a read-only Unix timestamp or null before a successful send.
- Staff can set human_review_needed (default false). career_url accepts the website_url, website and url aliases. Duplicate IDs and case-insensitive company names return 409. Deleting a company with subscriptions also returns 409. Set is_active to false to archive it.

## Upgrade

Repository initialization adds the columns and unique index. Before upgrading PostgreSQL, check for existing duplicate names with the query below. Resolve any collisions by correcting names while retaining company IDs and subscriptions. The unique index will reject unresolved collisions.

```sql
SELECT lower(btrim(name)), array_agg(id)
FROM companies GROUP BY lower(btrim(name)) HAVING count(*) > 1;
```

Profile and subscription writes use separate databases. A failed selection rolls back the profile write. There is no distributed commit across databases. If the user database fails during the final commit, verify the subscriptions for that user ID before retrying.
