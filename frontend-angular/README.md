# JobPostingTracker V6 Angular Dashboard

Rebuilds the dashboard in **Angular 19, TypeScript, RxJS, Angular Material, and Reactive Forms** while keeping the existing React frontend (`../frontend`) intact for independent rollback.

## Local development

```bash
cd frontend-angular
npm install
npm start
```

`npm start` proxies same-origin `/api/*` requests to `http://127.0.0.1:8002` via `proxy.conf.json`.

Configure runtime values before app bootstrap (for example in an injected `/config.js` or `<script>` block):

```html
<script>
  window.__JPT_CONFIG__ = {
    apiBaseUrl: "/api/v1",
    googleClientId: "<your-google-oauth-web-client-id>.apps.googleusercontent.com"
  };
</script>
```

## Automated checks & production build

```bash
cd frontend-angular
npm run typecheck
npm test
npm run build
```

Production build output goes to `dist/job-posting-tracker/browser`.

## Architecture highlights

- **Parallel returning-user startup (`docs/V6/LaggingSolution.md`):** `DashboardStore.bootstrap()` starts exactly one `GET /api/v1/auth/session` lookup alongside `GET /api/v1/companies?active_only=true`, shared with `authGuard` via `shareReplay(1)`. User identity renders immediately upon session resolution, `/subscriptions` loads only after authentication, and Discover filtering runs once both lists arrive in either order.
- **200 ms RxJS company search:** `DashboardComponent` pipes `searchControl.valueChanges` through `debounceTime(200)`, `distinctUntilChanged()`, and `switchMap()` so stale out-of-order responses are cancelled automatically.
- **Same-origin API, CSRF & idempotency:** `ApiClientService` enforces same-origin requests, sends `X-CSRFToken` from `GET /api/v1/auth/csrf`, and reuses one UUIDv4 `X-Idempotency-Key` across retryable `500`/`503`/`504`/`409 idempotency_in_progress` responses.
- **Google Sign-In with explicit owner confirmation:** Existing pre-OAuth accounts returning `409 account_link_confirmation_required` are never linked automatically; `SignInDialogComponent` displays an explicit confirmation step before posting `{ confirm_link: true, link_token }`.
- **Deep links & independent React rollback:** `nginx/jobalerts-angular.conf` routes Angular routes (`/`, `/subscriptions`, `/discover`, `/preferences`, `/add`, `/unsubscribe`) to `/index.html` while keeping `/api/*` and missing static assets excluded. To roll back independently without reverting backend services, serve `../frontend/dist` with `../frontend/nginx/jobalerts-frontend.conf`.
