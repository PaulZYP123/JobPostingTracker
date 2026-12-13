# Google Cloud API Gateway & Django HTTP Adapter (V5)

Implements the V5 API Gateway & Django HTTP Adapter architecture (`docs/V5/architecture.md`):

1. **Frontend Same-Origin Proxy (`jobalerts-frontend-vm`, Nginx):**
   - Forwards same-origin `/api/*` requests over HTTPS (`proxy_ssl_server_name on`) to **Google Cloud API Gateway** (`us-central1`), preserving `Cookie`, `X-CSRFToken`, `X-Idempotency-Key`, and developer headers.
2. **Google Cloud API Gateway (`services/api-gateway/openapi.yaml`):**
   - OpenAPI 2.0 configuration (`jobalerts-api`, `jobalerts-gateway` in `us-central1`).
   - Uses `x-google-backend` (`APPEND_PATH_TO_ADDRESS`, `deadline: 30.0`) targeting `https://34-42-168-179.sslip.io/gateway`.
   - Mints Google-signed OIDC ID tokens for the dedicated gateway service account (`jobalerts-gateway-sa@jobalerts-vm-7429.iam.gserviceaccount.com`).
3. **Django HTTP Adapter (`services/crud-api/gateway_auth.py`, `gateway_views.py`):**
   - Cryptographically verifies the gateway service account's Google OIDC ID token (`iss`, `aud`, `email`, `email_verified`) — rejecting direct unauthenticated requests on `/gateway/*` with `401 Unauthorized`.
   - Applies Django signed session authentication (`jobalerts_session`), CSRF protection (`csrftoken` + `X-CSRFToken`), and V5 user/staff permissions (subscribers restricted to their own records; company mutations restricted to staff/developers).
4. **Redis Request & Response Streams (`services/crud-api/redis_streams.py`):**
   - Publishes queued operations with `request_id` to `jobalerts:adapter:requests` (bound strictly to backend loopback `127.0.0.1:6379`).
   - Concurrent `AdapterStreamWorker` consumers (`XREADGROUP` + `XAUTOCLAIM` crash recovery) execute operations out of order, enforce distributed write idempotency (`SET NX EX` + SHA-256 request fingerprinting via `X-Idempotency-Key`), and publish correlated responses to `jobalerts:adapter:responses`.
   - Adapter stops waiting at `ADAPTER_WAIT_TIMEOUT_SECONDS=25.0` (enforced strictly below API Gateway's `30.0s` deadline), returning coordinated `504`/`503`/`409` error contracts (`error_code`, `retryable`, `X-Request-ID`, `X-Retryable`, `Retry-After`) documented in [docs/v5_redis_streams_and_cloud_tasks.md](../../docs/v5_redis_streams_and_cloud_tasks.md).
   - Additional backend stream consumers can be scaled horizontally via `PYTHONPATH=. .venv/bin/python services/crud-api/stream_worker.py`.
