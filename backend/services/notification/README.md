# Notification Service

At the first scheduler tick of each odd hour in `SCHEDULER_TIMEZONE`, active company subscriptions are grouped by user ID. Each active subscriber gets one Cloud Task. The worker reloads preferences before sending.

## Preferences and delivery

Set title and location filters per company with the subscription API. For example, a subscription can include these fields.

```json
{"user_id":"alice","company_id":"acme","target_jobs":["Engineer","Architect"],"target_locations":["Remote","Toronto"]}
```

The job must match the company, at least one title term and at least one location term. Empty lists allow any value. Matching ignores case and repeated whitespace. The API also accepts `locations` for `target_locations`. Existing subscriptions without locations remain unrestricted.

The first digest includes every matching active job, even those found before subscription. The legacy `include_existing_jobs` setting remains readable but does not limit V5 digests. The worker reads all pages and saves the selected job keys in `notification_digest_jobs` before delivery. A successful send updates the digest and `last_notified_at` in one transaction. No email or timestamp update occurs for an empty match.

Later digests exclude jobs from sent or ambiguous deliveries. This keeps a listing discovered during a send eligible even if it predates the final send timestamp. Retries only include still-eligible jobs from the original selection.

## Providers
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
