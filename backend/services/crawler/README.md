# Crawler Service

## V6 PostgreSQL crawls

Scheduled crawls use the career-site catalog. The worker claims the company lease, reads the inventory baseline and site metadata, validates the URL and runs or discovers a blueprint. A continuation resumes the pinned version. Workers release their own lease on exit, including unexpected failures.

Only verified reconciliation writes inventory. A complete crawl may deactivate missing jobs. Partial coverage preserves unseen jobs. Confirmed empty and invalid results preserve the inventory. When discovery is disabled and there is no active blueprint, the crawl fails without writing jobs.

Scheduled partial crawls caused by failed pages, duplicate pages or repeated requests and cursors restart at page one up to twice. The retry budget follows continuations. A feed without proven coverage, a configured page limit or a human review flag does not by itself trigger a retry.

For manual PostgreSQL requests, set `discover_blueprint` and `reconcile` to true to discover rules and apply verified results. Without reconciliation the worker stages results only. The notification service's manual pipeline requests both. PostgreSQL jobs retain the full `locations` array and optional `qualifications` text alongside the legacy display field.

## Workday

Supply a public board URL such as `https://acme.wd5.myworkdayjobs.com/en-US/External` or `https://wd5.myworkdaysite.com/recruiting/acme/External`. The adapter requests the full board without search filters. It uses the first page's total and advances by the number of rows returned. It retries HTTP 429 twice, respecting `Retry-After` up to 30 seconds. Longer delays end the attempt. An early empty page, a repeated page, a count mismatch or a possible 2,000-result ceiling makes the run partial.

Run the fixture suite without a database or network connection using `python -m pytest services/crawler/tests/test_workday.py`.

## Legacy MySQL environment variables

```env
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=jobalerts
MYSQL_PASSWORD=your_password
MYSQL_DATABASE=jobalerts_jobs
MYSQL_TEST_DATABASE=jobalerts_jobs_test
```

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r services/crawler/requirements.txt
uvicorn services.crawler.app:app --host 0.0.0.0 --port 8000
```

## Example Requests

Crawl a company career board on PostgreSQL:

```bash
curl -X POST http://localhost:8000/crawl \
  -H "Content-Type: application/json" \
  -d '{"company_name": "Stripe", "discover_blueprint": true, "reconcile": true, "website": "https://boards.greenhouse.io/stripe"}'
```

Query stored jobs:

```bash
curl "http://localhost:8000/jobs?company_id=stripe&active_only=true&limit=20"
```

For legacy MySQL only, retry failed extractions from preserved snapshots:

```bash
curl -X POST http://localhost:8000/extractions/retry \
  -H "Content-Type: application/json" \
  -d '{}'
```
