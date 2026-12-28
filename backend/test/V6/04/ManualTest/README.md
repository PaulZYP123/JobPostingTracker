# Task 4 manual checks

The original sandbox run left two live pagination checks open. Both passed in the [follow-up](#live-pagination-follow-up) on 2026-12-27.

## Setup

Use disposable PostgreSQL 16 stores (`jobs_db`, `subs_db`, `queues_db`) and a live local Redis instance (never touch production/staging stores). Disable scheduled dispatch and model credentials. Use real, live public career sites for pagination, discovery, checkpointing, interruption, resume, and replay checks. Seed one active job (`seed1`) for the test company before each run and record its ID, `is_active`, and `last_seen_at` to verify active jobs are never modified by pagination.

Start a disposable Redis instance:
```bash
TMP_REDIS=$(mktemp -d /tmp/manual-v6-redis.XXXXXX)
redis-server --port 0 --unixsocket "$TMP_REDIS/redis.sock" --unixsocketperm 700 --save "" --appendonly no --dir "$TMP_REDIS" --daemonize yes
export REDIS_URL="unix://$TMP_REDIS/redis.sock"
```

## 1. Real-life pagination modes

Save each blueprint against disposable `jobs_db` (using a separate company ID or bumping the blueprint version between cases), trigger `POST /crawl` (or `/tasks/crawl` via the scheduler worker), and verify `stop_reason`, `pages_fetched`, unique `staged_jobs`, and zero changes to active `jobs`. Keep `max_pages` bounded (e.g. `3`–`5`) to avoid unnecessary load on live sites.

| Mode | Real-life target & blueprint | Expected evidence |
| --- | --- | --- |
| Page numbers | Live [Arbeitnow Job Board API](https://www.arbeitnow.com/api/job-board-api) (`type: "json_api"`, `items: "data"`, `fields: {"id": "slug", "title": "title", "url": "url", "location": "location"}`, `allowed_hosts: ["www.arbeitnow.com", "www.arbeitnow.co.uk", "www.arbeitnow.fr", "www.arbeitnow.ch", "www.arbeitnow.nl"]`, `max_pages: 3`, `pagination: {"mode": "page", "param": "page", "start": 1, "step": 1}`). | Fetches pages 1–3 (`pages_fetched: 3`), collects distinct slugs across pages (`stop_reason: "max_pages_reached"` if page 4 exists or `"exhausted"` if ended), zero active-job changes. |
| Next links (JSON & HTML) | (a) Live Arbeitnow API with `next: "links.next"` and `pagination: {"mode": "next_link"}` (`max_pages: 3`). (b) Live [Python.org Job Board](https://www.python.org/jobs/) (`type: "html_list"`, `selector: ".list-recent-jobs li"`, `fields: {"title": "h2 a", "url": "h2 a@href", "location": ".listing-location"}`, `next: "li.next a"`, `allowed_hosts: ["www.python.org"]`, `max_pages: 3`). | Follows live `links.next` / `li.next a` URLs across pages, stages unique job URLs from each page, stops cleanly at exhaustion or `max_pages_reached`. |
| Offsets (ATS API) | Live multi-page Workday board (e.g. `https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite` with `type: "ats_api"`, `allowed_hosts: ["nvidia.wd5.myworkdayjobs.com"]`, `max_pages: 3`) or a live SmartRecruiters board (`https://careers.smartrecruiters.com/Visa`, `allowed_hosts: ["careers.smartrecruiters.com", "api.smartrecruiters.com", "jobs.smartrecruiters.com"]`, `max_pages: 3`). | Advances POST/query `offset` across real pages (`0`, `20`, `40` for Workday or `0`, `100`, `200` for SmartRecruiters), records `reported_total`, merges distinct postings without duplicates. |
| Cursors | Live public cursor-paginated career API (e.g. a real company board returning a `next_cursor` / `after` token in JSON) configured with `pagination: {"mode": "cursor", "param": "<param>"}` and `next: "<cursor_path>"` (`max_pages: 3`). | Advances using live cursor tokens from each response, records visited cursors, stops cleanly at exhaustion or `max_pages_reached`. |

## 2. Missing paging rule discovery & 3-retry review flag (real-life sites)

1. **Successful discovery:** Save the live Arbeitnow API blueprint **without** a `pagination` block and **without** `next` (`max_pages: 3`), using a response/rule where total exceeds page 1 (or with `pagination: {"mode": "discover"}`). Trigger `POST /crawl`. Confirm pagination discovery probes `?page=2`, verifies page 2 returns new job slugs not on page 1, records `discovered_rule` in `source_evidence.pagination`, fetches through page 3, and leaves `companies.human_review_needed = false`.
2. **Failed discovery (3 retries -> human review):** Save a `json_api` blueprint against a real single-page JSON endpoint that ignores `?page=2`, `?offset=...`, and `?p=2` (for example, a live Greenhouse board API such as `https://boards-api.greenhouse.io/v1/boards/mozilla/jobs` where `total` is mapped to a field larger than a capped page or returns identical jobs for all 3 candidate params, or a controlled HTTPS mirror of that response). Trigger `POST /crawl`:
   - Confirm 1 initial fetch + 3 discovery attempts.
   - Confirm `stop_reason: "pagination_discovery_failed"`, `needs_human_review: true`, and page-1 staged rows are preserved.
   - Confirm in `subs_db`:
     ```sql
     SELECT id, human_review_needed, last_crawl_status, last_successful_job_count FROM companies WHERE id='<COMPANY_ID>';
     ```
     Expect `human_review_needed = t`, `last_crawl_status = 'partial'`, and `last_successful_job_count` unchanged.

## 3. Loop detection and failure stops

Live sites rarely inject deterministic loops or mid-crawl 503s on demand, so exercise these fault scenarios against a controlled HTTPS endpoint (or a local reverse proxy in front of a real board snapshot):

| Fault scenario | Setup | Expected `stop_reason` & evidence |
| --- | --- | --- |
| Repeated cursor | Page 1 returns a cursor token; page 2 returns the exact same cursor token. | `"repeated_cursor"`; stops before sending a 3rd request; stages pages 1–2. |
| Repeated next link | Page 2's next link points back to page 1's URL. | `"repeated_request"`; stops before refetching page 1; stages pages 1–2. |
| Duplicate page | Page 2 returns the exact same live job listings as page 1 (0 new IDs). | `"duplicate_page"`; stops immediately without fetching page 3; stages page 1. |
| Failed fetch | Page 1 returns live listings; page 2 returns HTTP 503 three times (or off-host `next` link). | `"failed_fetch"`; preserves page-1 rows in `staged_jobs`; active `jobs` untouched. |

## 4. Real-life checkpointing, interruption, resume, replay & Redis recovery

Use a real multi-page board with at least 4 live pages (e.g., [Arbeitnow API](https://www.arbeitnow.com/api/job-board-api) or a live Workday board with `max_pages: 4`):

1. **Uninterrupted baseline:** Run a crawl with `batch_page_limit=4` (`max_pages: 4`) and record the sorted list of unique job IDs and canonical URLs staged for that run.
2. **Batched run with interruption:** Start a new run against the same live board with `batch_page_limit=2` (`max_pages: 4`). After batch 0 completes:
   - Confirm response has `status: "running"`, `continuation_queued: true`, `stop_reason: "batch_limit_reached"`, `batch_number: 0`, `blueprint_version: 1`.
   - Inspect live Redis:
     ```bash
     redis-cli -s "$TMP_REDIS/redis.sock" GET "jobalerts:crawl:checkpoint:<RUN_ID>"
     redis-cli -s "$TMP_REDIS/redis.sock" TTL "jobalerts:crawl:checkpoint:<RUN_ID>"
     ```
     Confirm `next_request` targets page 3, `seen_ids`/`seen_urls` hold pages 1–2, `blueprint_version` is `1`, and `TTL > 0`.
   - Inspect PostgreSQL:
     ```sql
     SELECT id, status, blueprint_version, batch_number, checkpoint FROM crawl_runs WHERE id='<RUN_ID>';
     SELECT operation_id, batch_number, submitted_at FROM pending_work WHERE operation_id='<RUN_ID>';
     SELECT count(*) FROM staged_jobs WHERE run_id='<RUN_ID>';
     ```
     Expect `running`, `blueprint_version=1`, `batch_number=1`, 1 `pending_work` row, and staged rows from pages 1–2.
3. **Simulate worker crash & blueprint change:** Stop the running worker process and start a fresh one. Save a new candidate blueprint v2 for the same company.
4. **Resume with pinned version:** Deliver the queued batch-1 continuation (`run_id`, `blueprint_version=1`, `batch_number=1`, `expected_checkpoint`) to `/tasks/crawl`. Confirm it uses v1 (and that sending `blueprint_version=2` is rejected), fetches pages 3–4, finishes (`continuation_queued: false`), and deletes the Redis key (`redis-cli ... GET` returns `(nil)`).
5. **Replay continuation:** Re-deliver the exact same batch-1 continuation payload. Confirm `deduplicated: true`, zero extra outbound requests to the live site, and `staged_jobs` row count unchanged.
6. **Compare with uninterrupted crawl:** Compare unique job IDs and canonical URLs in `staged_jobs` for `<RUN_ID>` against step 1's baseline (accounting for any live postings added/removed during the few seconds between runs) and confirm zero changes to active `jobs`.
7. **Redis checkpoint expiry recovery:** Start another `batch_page_limit=2` run, delete the Redis key manually (`redis-cli -s "$TMP_REDIS/redis.sock" DEL "jobalerts:crawl:checkpoint:<RUN_ID>"`) before delivering batch 1, resume batch 1, and confirm PostgreSQL `staged_jobs` + `crawl_runs.checkpoint` still complete pages 3–4 cleanly with no duplicate `staged_jobs` rows.

## Cleanup

Stop the disposable Redis server (`redis-cli -s "$TMP_REDIS/redis.sock" SHUTDOWN NOSAVE`), discard `$TMP_REDIS`, drop the disposable PostgreSQL databases, and stop any local worker or fault proxy. Do not mark Task 4 complete until both automated and manual suites pass.

## Execution log

- **Date / Operator:** 2026-12-27 UTC / isolated sandbox verification (`administrator`)
- **Environment:** PostgreSQL 16.16 (`Ubuntu 16.16-0ubuntu0.24.04.1`) + Redis `7.0.15` (disposable socket-only instances in `/tmp`)
- **Automated suite:** `backend/test/V6/04/test_pagination.py` — 17/17 passed (part of 243/243 full backend suite).
- **Live real-life pagination modes:**
  - Page numbers (`https://www.arbeitnow.com/api/job-board-api`, `max_pages=3`): 3 pages, 849 unique staged jobs, `stop_reason=max_pages_reached`, active `seed1` untouched.
  - JSON next links (`https://www.arbeitnow.com/api/job-board-api`, `links.next`, `max_pages=3`): 3 pages, 849 unique staged jobs, active `seed1` untouched.
  - HTML board (`https://www.python.org/jobs/`): 1 page, 17 staged jobs, `stop_reason=exhausted`, active `seed1` untouched.
  - Offsets (`https://api.smartrecruiters.com/v1/companies/Ubisoft2/postings?limit=20`, `max_pages=3`): 3 pages, `reported_total=235`, 60 unique staged jobs, active `seed1` untouched.
  - *(Note: live Workday CXS endpoints returned HTTP 429 to this cloud IP and were cleanly stopped after 3 retries by `SiteClient`; `careers.smartrecruiters.com` HTML fronts returned a CAPTCHA caught by `SiteClient`.)*
- **Live missing paging rule discovery & 3-retry flag:**
  - Live Ubisoft SmartRecruiters without a `pagination` block: detected `totalFound=235 > 20`, rejected `?page=2` (0 new IDs), verified `?offset=20` (20 new IDs), adopted `{"mode": "offset", "param": "offset", "step": 20}`, staged 60 jobs across 3 pages, `human_review_needed=false`.
  - 3-retry discovery failure (controlled fault on real PostgreSQL): 4 total requests (1 initial + 3 retries), `stop_reason=pagination_discovery_failed`, `needs_human_review=true`, page-1 staged rows preserved, `companies.human_review_needed=t`, `last_crawl_status='partial'`.
- **Controlled fault & cursor cases (real Postgres + real Redis):**
  - Cursor exhaustion (`exhausted`, 5 IDs), repeated cursor (`repeated_cursor`, 2 requests, 4 staged), duplicate page (`duplicate_page`, 2 requests, 2 staged), HTTP 503 on page 2 (`failed_fetch`, 2 page-1 rows preserved).
- **Live checkpointing, worker interruption, resume, replay & Redis recovery (Ubisoft, 4 live pages):**
  - Uninterrupted baseline (`batch_page_limit=4`): 80 unique job IDs.
  - Batched run (`batch_page_limit=2` via `/tasks/crawl`): Batch 0 checkpointed to Redis (`TTL=600s`, `seen_ids=40`, `next_url=...offset=40`) and PostgreSQL (`crawl_runs.status='running'`, `blueprint_version=1`, `batch_number=1`, `pending_work` submitted=1, `staged_jobs=40`).
  - Worker restarted + candidate blueprint v2 saved: wrong `blueprint_version=2` rejected (`failed`); fresh worker resumed batch 1 pinned to v1, finished 80 staged jobs, and deleted Redis checkpoint (`GET` -> empty).
  - Replaying batch 1 returned `deduplicated=true` (`skipped_already_completed`) with 0 extra fetches.
  - Exact 80/80 job ID and canonical URL match with uninterrupted baseline; active `seed1` untouched.
  - Redis eviction recovery (`redis-cli DEL` before batch 1): resumed from PostgreSQL `staged_jobs` + `crawl_runs.checkpoint` and matched all 80/80 baseline IDs cleanly.

## Live pagination follow-up

On 2026-12-27, both checks passed in three runs using saved blueprints, the real crawler and a disposable PostgreSQL 16 cluster. Each company started with one active job, `seed1`. Reconciliation was disabled. The complete inventory snapshot matched before and after each crawl. Each blueprint allowed only the host in its website URL.

| Board | Settings | Observed result |
| --- | --- | --- |
| [Benji Careers](https://careers.withbenji.com/api/v1/jobs?limit=1) | `json_api`, `items=data`, `fields={"id":"id","title":"title","url":"canonicalUrl"}`, `total=total`, `next=nextCursor`, `pagination={"mode":"cursor","param":"cursor"}`, `max_pages=3` | 3 pages, 3 distinct IDs, reported total 3, `exhausted`, verification `COMPLETE` |
| [Salesforce Workday](https://salesforce.wd12.myworkdayjobs.com/External_Career_Site) | `ats_api`, `max_pages=3`, Workday CXS POST offsets 0, 20 and 40 | 3 pages, 60 distinct IDs, reported total 1,157, `max_pages_reached`, verification `PARTIAL` |

The page limit intentionally stopped the Salesforce crawl before exhaustion. Counts can change between runs. Verify that IDs advance on each page and the verification outcome reflects coverage. NVIDIA and Mastercard returned HTTP 429 after three attempts each. Both runs preserved the seeded job. Salesforce provided the successful Workday CXS check.
