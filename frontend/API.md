# Frontend integration

The frontend host proxies same-origin `/api/` traffic over HTTPS through Google Cloud API Gateway (`frontend/nginx/jobalerts-frontend.conf`) to the Django HTTP adapter (`/gateway/api/v1/*`) on `jobalerts-vm`. Google Cloud API Gateway authenticates to Django with its service-account OIDC ID token. Keep service credentials out of browser code.

During local development, Vite (`frontend/vite.config.js`) proxies `/api` to `VITE_DEV_PROXY_TARGET` (default `http://127.0.0.1`).

## Account and authentication integration

By default, the frontend targets same-origin `/api/v1` (overridable via `VITE_GATEWAY_BASE_URL`; set to `""` only for browse-only catalog mode). Configure the public Google OAuth client ID in `VITE_GOOGLE_OAUTH_CLIENT_ID` (matching `GOOGLE_OAUTH_CLIENT_ID` on the Django CRUD/gateway service).

- **Session inspection:** `GET /api/v1/auth/session` returns `{ authenticated, user_id, email, is_staff, auth_method }` backed by Django's `AuthenticationMiddleware` and PostgreSQL-backed `django_session` table.
- **Google OAuth sign-in / sign-up:** The UI fetches `GET /api/v1/auth/csrf` to receive `{ csrf_token, nonce }` and the `csrftoken` cookie, renders the Google Identity Services button bound to `nonce`, and posts `{ credential }` to `POST /api/v1/auth/session` with `X-CSRFToken`. Django verifies the Google ID token via `auth_backends.GoogleBackend`, links/creates the subscriber profile and Django user atomically, and issues an `HttpOnly`, `Secure`, `SameSite=Lax` `jobalerts_session` cookie.
- **Sign-out:** `DELETE /api/v1/auth/session` with `X-CSRFToken` calls Django `logout()`, revoking the server-side session row and clearing session and CSRF cookies.

## Subscriptions, search, and company discovery

- **Company search:** `GET /api/v1/companies?active_only=true&q=...` runs with a 200 ms debounce and returns `{ id, name, career_url, is_active }`.
- **Subscriptions:** `GET /api/v1/subscriptions?active_only=true&limit=500&user_id=...` is filtered to the signed-in user on the server. `POST /api/v1/subscriptions` and `DELETE /api/v1/subscriptions/{id}` require the Django session cookie, `X-CSRFToken`, and a per-action UUIDv4 `X-Idempotency-Key` (reused across retries on retryable `500`/`503`/`504`/`409 idempotency_in_progress`).
- **Company discovery:** Authenticated subscribers submit manual or automatic discovery tasks via `POST /api/v1/discovery/tasks`, poll `GET /api/v1/discovery/tasks/{task_id}`, and confirm verified matches via `POST /api/v1/discovery/tasks/{task_id}/confirm` to reuse or create the career site and subscribe atomically.
- Django routes resource and discovery operations through Redis Request/Response Streams and returns the correlated worker response over HTTP. The browser never connects directly to Redis, crawlers, or notification workers. Staff manage company records and auth users via Django Admin (`/admin/`) or privileged developer credentials.
