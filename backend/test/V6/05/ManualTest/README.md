# Task 5 manual checks

Executed and passed in isolated sandbox on 2026-12-27 (see Execution log below).

## Setup

Use disposable PostgreSQL 16 stores (`jobs_db`, `subs_db`) with scheduled dispatch and model credentials disabled. Do not use production/staging databases. Seed one active job (`seed1`) in `jobs_db` for each test company and record its `id`, `is_active`, and `last_seen_at` before running crawls to prove Verification performs **zero inventory writes**.

## 1. Real-life verification outcomes

Save each blueprint against `jobs_db`, trigger `POST /crawl`, and inspect `verification_outcome`, `verification_reason`, `crawl_runs.verification_status`, and active `jobs`.

| Target outcome | Real-life target & setup | Expected evidence |
| --- | --- | --- |
| `COMPLETE` | (a) Live Mozilla Greenhouse board (`https://boards.greenhouse.io/mozilla`, `type: "ats_api"`, `allowed_hosts: ["boards.greenhouse.io", "job-boards.greenhouse.io", "boards-api.greenhouse.io"]`, `max_pages: 1`). (b) Live multi-page Ubisoft SmartRecruiters API (`https://api.smartrecruiters.com/v1/companies/Ubisoft2/postings?limit=20`, `max_pages: 15`, offset pagination) exhausted to the final page. | `stop_reason: "exhausted"`, unique staged count equals `meta.total` / `totalFound`, `verification_outcome: "COMPLETE"`, `verification_reason: "exhausted_matching_total"`. |
| `PARTIAL` (incomplete pagination & total) | Live Ubisoft SmartRecruiters API (`https://api.smartrecruiters.com/v1/companies/Ubisoft2/postings?limit=20`, `type: "json_api"`, `items: "content"`, `total: "totalFound"`, `pagination: {"mode": "offset", "param": "offset", "start": 0, "step": 20}`, `max_pages: 2`). | Extracts 40 of `totalFound` (> 40), `stop_reason: "max_pages_reached"`, `verification_outcome: "PARTIAL"`, reason cites `max_pages_reached` / `incomplete_total`. |
| `PARTIAL` (recent feed without full-board proof) | Live Python.org Jobs RSS feed (`https://www.python.org/jobs/feed/rss/`, `type: "feed"`, `allowed_hosts: ["www.python.org"]`, `max_pages: 1`). | Extracts valid feed rows, `verification_outcome: "PARTIAL"`, reason cites unproven feed coverage. |
| `CONFIRMED_EMPTY` | Live career site explicitly reporting no openings with no listing cards (e.g. `https://37signals.com/jobs/` when displaying `"we don’t have any job openings right now"`, configured as `type: "empty_only"`). | `staged_jobs: []`, `source_evidence.empty_text` recorded, `verification_outcome: "CONFIRMED_EMPTY"`, active `seed1` preserved. |
| `INVALID` (unexplained zero results) | Live JS loading shell without rendering or explicit empty text (e.g. `https://www.lifeatspotify.com/jobs` configured as `type: "html_list"`, `render: false`, `selector: "a[href*='/jobs/']"`, `fields: {"title": "span", "url": "@href"}`). | `staged_jobs: []` with no `empty_text`, `verification_outcome: "INVALID"`, reason cites unexplained zero results. |
| `INVALID` (off-scope regional hosts) | Live Arbeitnow API (`https://www.arbeitnow.com/api/job-board-api`) verified against a single-host allowlist `["www.arbeitnow.com"]` only. | Rejects regional `.co.uk`/`.fr`/`.ch`/`.nl` listings as `INVALID` (`wrong_board_host`). |
| `INVALID` (unexpected count drop) | Live small board (e.g. `https://www.python.org/jobs/`, ~17 active listings) after setting `UPDATE companies SET last_successful_job_count = 200 WHERE id = '<COMPANY_ID>';` in `subs_db`. | Board exhausts with ~17 valid rows (< 50% of 200), `verification_outcome: "INVALID"`, reason cites `unexpected_count_drop`, active `seed1` preserved. |

## 2. Fault & contradiction checks

Run against a controlled HTTPS test endpoint (or sandboxed replay) because live boards do not reliably emit conflicting totals, malformed rows, or loops on demand:

| Fault case | Fixture behavior | Expected `verification_outcome` & reason |
| --- | --- | --- |
| Repeated cursor | Page 1 returns cursor `c2`; `?cursor=c2` returns `c2` again. | `PARTIAL` (`repeated_cursor`). |
| Duplicate page | Page 2 repeats page 1 job IDs. | `PARTIAL` (`duplicate_page`). |
| Conflicting duplicate rows | Two staged rows share one `canonical_url` with different titles. | `INVALID` (`conflicting_duplicate_data`). |
| Missing required field | Staged row has blank/missing `title` or `canonical_url`. | `INVALID` (`missing_required_field`). |
| Invalid or off-board URL | Staged row points to `http://127.0.0.1/1`, an unapproved host, or a different Greenhouse board slug. | `INVALID` (`invalid_job_url` / `wrong_board_host` / `wrong_board_listing`). |
| Conflicting total (`total < count`) | Source reports `total: 1` while returning 2 distinct valid jobs. | `INVALID` (`conflicting_total`). |
| Contradictory empty evidence | `empty_text` present alongside 1+ valid job listings. | `INVALID` (`contradictory_empty_evidence`). |

## 3. SQL verification (zero inventory writes)

After every run in sections 1 and 2, run against `jobs_db`:
```sql
SELECT id, company_id, status, verification_status, error_message
FROM crawl_runs ORDER BY started_at DESC LIMIT 10;
SELECT company_id, unique_key, is_active, last_seen_at FROM jobs ORDER BY company_id;
```
Confirm `crawl_runs.verification_status` matches the expected outcome (`COMPLETE`, `PARTIAL`, `CONFIRMED_EMPTY`, `INVALID`) for each run, and every company's `jobs` table still contains only its unchanged seeded `seed1` row (`is_active = t`, `last_seen_at = 2`).

## Cleanup

Drop disposable `jobs_db` and `subs_db` databases, stop any local fixture server, and do not mark Task 5 complete until both automated and manual suites pass.

## Execution log

- **Date / Operator:** 2026-12-27 UTC / isolated sandbox verification (`administrator`)
- **Environment:** PostgreSQL 16.16 (`Ubuntu 16.16-0ubuntu0.24.04.1`), disposable `jobs_db` + `subs_db` in `/tmp`
- **Automated suite:** `backend/test/V6/05/test_verification.py` — 43/43 passed (part of 243/243 full backend suite).
- **Live real-life verification outcomes:**
  - `COMPLETE` (single-page ATS): `https://boards.greenhouse.io/mozilla` -> 129/129 matching `meta.total`, `reason=exhausted_matching_total`.
  - `COMPLETE` (multi-page offset): `https://api.smartrecruiters.com/v1/companies/Ubisoft2/postings?limit=50` -> 5 pages exhausted, 235/235 matching `totalFound`, `reason=exhausted_matching_total`.
  - `PARTIAL` (capped pagination & total): Ubisoft SmartRecruiters (`limit=20`, `max_pages=2`) -> 40 of 235, `reasons=['pagination_max_pages_reached', 'incomplete_total: 40 of 235']`.
  - `PARTIAL` (recent feed): `https://www.python.org/jobs/feed/rss/` -> 20 jobs, `reason=unproven_feed_coverage`.
  - `CONFIRMED_EMPTY`: `https://37signals.com/jobs/` -> 0 jobs, `empty_text="don’t have any job openings right now"`, `reason=confirmed_empty_evidence`.
  - `INVALID` (unexplained zero results): `https://www.lifeatspotify.com/jobs` (`render=false`) -> 0 jobs, `reason=unexplained_zero_results: no explicit empty-state evidence`.
  - `INVALID` (off-scope regional host): `https://www.arbeitnow.com/api/job-board-api` verified against `["www.arbeitnow.com"]` -> `reason=wrong_board_host: www.arbeitnow.co.uk outside allowed_hosts`.
  - `INVALID` (unexpected count drop): `https://www.python.org/jobs/` (17 jobs vs seeded `last_successful_job_count=200`) -> `reason=unexpected_count_drop: 17 vs previous 200`.
- **Controlled fault & contradiction checks:** Repeated cursor (`PARTIAL`), duplicate page (`PARTIAL`), conflicting total `1 < 2` (`INVALID`), conflicting duplicate titles (`INVALID`), blank title (`INVALID`), loopback URL (`INVALID`), off-scope host (`INVALID`), wrong Greenhouse board slug (`INVALID`), contradictory empty text + listings (`INVALID`).
- **SQL verification (zero inventory writes):** `crawl_runs.verification_status` recorded all 10 PostgreSQL run outcomes accurately; `jobs` across all 10 companies retained only each company's untouched `seed1` row (`is_active=t`, `last_seen_at=2`). Temporary cluster stopped and discarded.
