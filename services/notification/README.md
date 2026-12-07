# Notification Service (V2 Step 3)

Implements Step 3 of the V2 Roadmap:
- Matches active jobs in MySQL (`jobalerts_jobs`) to user subscriptions (`jobalerts_subscriptions`) using discovery timestamps (`first_seen_at` vs `subscribed_at`), target job roles, and persisted delivery history (`jobalerts_users.notification_digest_jobs`).
- Persists each digest (`notification_digests`) and its exact included jobs (`notification_digest_jobs`) BEFORE attempting delivery, using stable digest IDs (`digest:{user_id}:{digest_key}`).
- Prevents resending completed (`sent`) digests, allows retrying `failed` digests without re-selecting, and flags crash-after-send or post-transmit timeouts as `ambiguous` so uncertain deliveries are never blindly double-sent.
- Supports **Resend** (`RESEND_API_KEY`, with native `Idempotency-Key`), **SMTP** (`SMTP_HOST`/`SMTP_PORT`/`SMTP_USER`/`SMTP_PASSWORD`), or the zero-config **Console + `.eml` Outbox** (`services/notification/outbox/`) by default.

## Example Requests (Port 8001)

Run full manual flow (crawl -> extract -> store -> match -> email) with line-by-line output:
```bash
curl -sS -X POST "http://localhost:8001/pipeline/run?output=text" \
  -H "Content-Type: application/json" \
  -d '{"crawl_companies": false, "digest_key": "2026-12-06"}'
```

Retry failed digests:
```bash
curl -sS -X POST "http://localhost:8001/digests/retry?output=text" \
  -H "Content-Type: application/json" \
  -d '{}'
```

Inspect persisted digests:
```bash
curl -sS "http://localhost:8001/digests"
```
