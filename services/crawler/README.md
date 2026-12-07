# Crawler Service (V2 Step 1)

Implements Step 1 of the V2 Roadmap backed by **MySQL**:
- Crawls a company career website via structured ATS APIs (Greenhouse, Lever, Ashby, SmartRecruiters — direct or auto-discovered), embedded Schema.org `JobPosting` JSON-LD, deterministic HTML link/page parsing, and optional external LLM fallback (`GEMINI_API_KEY` or `OPENAI_API_KEY`).
- Preserves raw fetched content in MySQL (`raw_snapshots`) so failed extractions can be retried without re-downloading.
- Enforces job uniqueness per company, skips repeated extraction when content is unchanged, tracks `first_seen_at`, `last_seen_at`, `content_updated_at`, and employer `posted_at` separately, and only marks missing jobs inactive after a complete, successful crawl.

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
