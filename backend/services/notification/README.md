# Notification Service

At the first scheduler tick of each odd hour in `SCHEDULER_TIMEZONE`, active subscriptions are grouped by user ID. Each active subscriber with alerts enabled gets one Cloud Task. The worker checks consent again immediately before delivery.

## V6 configuration

Set both variables in the notification worker and scheduler. Django needs the same signing secret.

| Variable | Value |
| --- | --- |
| `EMAIL_UNSUBSCRIBE_SECRET` | A dedicated random secret of at least 32 bytes, shared through the deployment’s secret store. |
| `EMAIL_UNSUBSCRIBE_URL` | Public HTTPS confirmation endpoint, for example `https://alerts.example.org/api/v1/unsubscribe` through the updated gateway or `https://alerts.example.org/unsubscribe` directly through Django. |

Deploy the updated gateway spec and configure Django’s trusted CSRF origins for the public dashboard origin. Forward cookies and redact query strings from logs. The link is signed for the recipient and expires 30 days after digest creation. GET displays the confirmation form. A CSRF-protected POST turns off all alerts and keeps subscriptions. Users can re-enable alerts from the dashboard profile menu.

SMTP and Resend require signed links. The local outbox uses the same V6 posting-date filters with or without signed links. Configure both variables to include unsubscribe links locally.

## Preferences and delivery

Use the profile PATCH endpoint to change alerts and employment preferences.

```json
{"notification_turned_on":true,"target_employment_type":["Internship","Full-time"]}
```

Per-company title and location filters override profile defaults when populated. Jobs must be active, belong to a subscribed company and match each populated filter. Co-op, coop, intern and internship are equivalent. Empty employment preferences include all types, including unspecified types. A specific filter excludes listings without a type.

V6 selects postings from the last 30 days for the first digest and strictly after the previous delivery cutoff thereafter. It excludes missing and future posting dates. Sent and ambiguous jobs are excluded from new digests. Empty results leave the cutoff untouched. Each message groups jobs by company in expandable HTML sections and a plain-text alternative.

Replay the original task with the same digest key to finish bookkeeping after a recorded provider acceptance. A stored receipt lets the worker update the cutoff without sending again. Resend uses the digest ID as its idempotency key. SMTP has no corresponding guarantee. If interrupted during transmission without a receipt, the worker leaves the digest ambiguous for review and suppresses automatic resending.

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
