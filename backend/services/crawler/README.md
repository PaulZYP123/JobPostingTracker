# Crawler Service

Scheduled crawls use every active Career Site record in the `companies` table, including sites with no active subscriptions. The worker checks the supplied URL, redirects and page links for Greenhouse, Lever, Ashby, SmartRecruiters and Workday boards. Unsupported sites return a partial result. Manual crawls can also use JSON-LD, HTML and optional LLM extraction.

Scheduled runs compare distinct normalized posting URLs with all jobs for that company, including inactive ones. A known URL refreshes the observation time and reactivates the job without extraction. Manual crawls still refresh changed content. Both paths save raw snapshots for extraction retries.

Only a successful, uncapped, complete crawl can deactivate missing jobs. An explicit empty board can retire all the company's active jobs. Failed pages and extraction errors preserve previous jobs while allowing valid new listings to be saved.

## Workday

Supply a public board URL such as `https://acme.wd5.myworkdayjobs.com/en-US/External` or `https://wd5.myworkdaysite.com/recruiting/acme/External`. The adapter requests the full board without search filters. It uses the first page's total and advances by the number of rows returned. It retries HTTP 429 twice, respecting `Retry-After` up to 30 seconds. Longer delays end the attempt. An early empty page, a repeated page, a count mismatch or a possible 2,000-result ceiling makes the run partial.

Run the fixture suite without a database or network connection using `python -m pytest services/crawler/tests/test_workday.py`.

## Environment Variables (`.env`)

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

Crawl a company career board:

```bash
curl -X POST http://localhost:8000/crawl \
  -H "Content-Type: application/json" \
  -d '{"company_name": "Stripe", "website": "https://boards.greenhouse.io/stripe"}'
```

Query stored jobs:

```bash
curl "http://localhost:8000/jobs?company_id=stripe&active_only=true&limit=20"
```

Retry failed extractions from preserved snapshots (no re-download):

```bash
curl -X POST http://localhost:8000/extractions/retry \
  -H "Content-Type: application/json" \
  -d '{}'
```
