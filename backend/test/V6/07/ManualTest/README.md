# Task 7 manual checks

Executed and passed in isolated sandbox on 2026-12-27 (see Execution log below).

## Setup

Use disposable PostgreSQL 16 databases (`jobs_db`, `subs_db`) and a local Redis 7 instance (never production or staging). Start the real crawler service (`POST /crawl` with `"reconcile": true` and `"discover_blueprint": true` where noted, or `CRAWLER_AUTO_RECONCILE=1`).

Before running each test, create the company in `subs_db` and seed realistic existing rows in `jobs_db` (including an active job that is NOT on the live board, e.g., `stale_seed`, and a known `last_successful_job_count` baseline) so every outcome's effect on `jobs`, `blueprints`, `crawl_runs`, and `companies` can be observed directly in SQL.

## 1. Outcome matrix against live public career sites

| Verification outcome | Live real-life target & setup | Expected DB changes in `jobs_db` & `subs_db` |
| --- | --- | --- |
| **`COMPLETE`** (insert, update, unchanged, deactivate missing) | Live Mozilla Greenhouse (`https://boards.greenhouse.io/mozilla`, `discover_blueprint: true, reconcile: true`). Run 1 seeds `stale_seed` (`is_active = TRUE`). Before Run 2, modify one active Mozilla row's `title` in `jobs_db` to `"Outdated Title"` and re-crawl with a fresh `run_id`. | Run 1: inserts all live Mozilla roles, marks `stale_seed` `is_active = FALSE` (`deactivated_count = 1`), sets `companies.last_successful_job_count = <live count>` and `last_crawl_status = 'completed'`. Run 2: updates the modified role (`updated_count = 1`), leaves remaining roles unchanged (`content_updated_at` preserved), `deactivated_count = 0`. |
| **`PARTIAL`** (upsert verified rows, preserve unseen jobs & baseline) | (a) Live Ubisoft SmartRecruiters API capped at `max_pages = 2` (`https://api.smartrecruiters.com/v1/companies/Ubisoft2/postings?limit=20`), seeded with `stale_seed` (`is_active = TRUE`) and `last_successful_job_count = 235`. (b) Live Python.org RSS (`https://www.python.org/jobs/feed/rss/`), seeded with `stale_seed` and `last_successful_job_count = 40`. | Upserts the fetched live rows (`created_count > 0`), **preserves `stale_seed` as `is_active = TRUE`** (`deactivated_count = 0`), **preserves `last_successful_job_count`** (`235` / `40`), and records `last_crawl_status = 'partial'`. |
| **`CONFIRMED_EMPTY`** (require explicit empty evidence, preserve active jobs) | Live 37signals jobs page (`https://37signals.com/jobs/` while showing `"we don’t have any job openings right now"`), seeded with `stale_seed` (`is_active = TRUE`) and `last_successful_job_count = 5`. | Records `verification_status = 'CONFIRMED_EMPTY'` and `last_crawl_status = 'confirmed_empty'`, **preserves `stale_seed` as `is_active = TRUE`** (`deactivated_count = 0`), preserves `last_successful_job_count = 5`. |
| **`INVALID`** (preserve inventory & baseline) | Live `https://www.python.org/jobs/` (~17 roles) with active `html_list` blueprint and seeded `last_successful_job_count = 200` (triggers `unexpected_count_drop`) and `discover_blueprint: false, reconcile: true`. | Records `verification_status = 'INVALID'` and `last_crawl_status = 'invalid'`, performs **zero writes to `jobs`** (`stale_seed` untouched), preserves `last_successful_job_count = 200`. |

## 2. Verified replacement promotion & rollback retention

1. **Healthy replacement promotion (single-batch & multi-batch):**
   - Save an active `version = 1` broken `html_list` blueprint for `https://www.shopify.com/careers` (or `https://www.twilio.com/en-us/company/jobs` with `batch_page_limit = 4` so multi-batch continuation runs).
   - Trigger `POST /crawl` with `"discover_blueprint": true, "reconcile": true` and complete any queued continuation batches.
   - Confirm intermediate continuation batches hold the new blueprint as `status = 'candidate'` without mutating `jobs` or retiring `version = 1`.
   - Confirm the final verified batch atomically promotes `version = 2` to `status = 'active'`, retains `version = 1` as `status = 'inactive'` for rollback, reconciles all live jobs, and sets `crawl_runs.reconciled_at`.
2. **Failed paging/scope blocks candidate promotion:**
   - Using a controlled local HTTPS fixture (since live boards do not emit cursor loops on demand), stage a `version = 2` candidate that hits `repeated_cursor` on page 2 while `version = 1` is active.
   - Confirm valid page-1/2 rows are upserted as `PARTIAL` with unseen jobs preserved, and **`version = 2` is NOT promoted** (`version = 1` remains `active`).

## 3. Idempotent replay of the same `run_id`

1. Take the exact `run_id` from the completed Mozilla `COMPLETE` crawl (and from the promoted replacement crawl above).
2. Snapshot `jobs`, `blueprints`, `crawl_runs`, and `companies` rows in SQL.
3. Replay the exact same `POST /crawl` payload with the identical `run_id` (and verify the final continuation batch replay on a multi-batch crawl).
4. Confirm:
   - Response returns `"deduplicated": true, "reconciled": false`.
   - Zero outbound HTTP requests are made to Mozilla / Shopify / Twilio on replay.
   - `jobs` inventory (including `last_seen_at`, `content_updated_at`, `is_active`), active `blueprints` version, `crawl_runs` counts/`reconciled_at`, and `companies` (`last_crawled_at`, `last_successful_job_count`, `last_crawl_status`) are **bit-for-bit identical** before and after replay.

## 4. SQL audit queries

```sql
-- jobs_db: active vs inactive counts and run linkage
SELECT company_id, is_active, count(*) AS cnt
FROM jobs GROUP BY company_id, is_active ORDER BY company_id, is_active;

-- jobs_db: crawl_runs reconciliation metadata
SELECT id, company_id, blueprint_version, status, verification_status,
       created_count, updated_count, unchanged_count, deactivated_count, reconciled_at
FROM crawl_runs ORDER BY started_at DESC LIMIT 15;

-- jobs_db: blueprint promotion & rollback history
SELECT company_id, version, status, blueprint_json->>'type' AS bp_type
FROM blueprints ORDER BY company_id, version;

-- subs_db: career site crawl metadata & baselines
SELECT id, last_crawled_at, last_successful_job_count, last_crawl_status, human_review_needed
FROM companies ORDER BY id;
```

## Cleanup

Drop disposable `jobs_db` and `subs_db` databases, stop local Redis, and do not check off Task 7 in `docs/V6/ToDo.md` until both automated and manual checks pass.

## Execution log

- **Date / Operator:** 2026-12-27 UTC / isolated sandbox verification (`administrator`)
- **Environment:** PostgreSQL 16.16, Redis 7.0.15 (unix socket), Playwright Chromium, disposable `jobs_db` + `subs_db` in `/tmp`, model credentials unset (0 LLM calls).
- **Automated suite:** `backend/test/V6/07/test_reconciliation.py` — 10/10 passed (part of 288/288 full backend suite).
- **Section 1 — Live outcome matrix (`POST /crawl`, `reconcile: true`):**
  - `COMPLETE` Run 1 (`https://boards.greenhouse.io/mozilla`, `run_id=t7-moz-1`): `created=129`, `deactivated=1` (`stale_seed` marked `is_active=FALSE`), `last_successful_job_count=129`, `last_crawl_status='completed'`, `human_review_needed` cleared (`TRUE -> FALSE`), 3 HTTP calls.
  - `COMPLETE` Run 2 (`https://boards.greenhouse.io/mozilla`, 1 title modified in DB): `updated=1`, `unchanged=128`, `deactivated=0`; unchanged row preserved `first_seen_at` & `content_updated_at` while advancing `last_seen_at`; modified row restored title and updated `content_updated_at`.
  - `PARTIAL` (Ubisoft SmartRecruiters `limit=20`, `max_pages=2`): `created=40`, `deactivated=0`, `stale_seed` preserved `is_active=TRUE`, baseline `235` preserved, `last_crawl_status='partial'`.
  - `PARTIAL` (`https://www.python.org/jobs/feed/rss/`): `created=20`, `deactivated=0`, `stale_seed` preserved `is_active=TRUE`, baseline `40` preserved, `last_crawl_status='partial'`.
  - `CONFIRMED_EMPTY` (`https://37signals.com/jobs/`): `deactivated=0`, `stale_seed` preserved `is_active=TRUE`, baseline `5` preserved, `last_crawl_status='confirmed_empty'`.
  - `INVALID` (`https://www.python.org/jobs/`, 17 live vs seeded baseline `200`): `unexpected_count_drop: 17 vs previous 200`, zero writes to `jobs` (`stale_seed` unchanged), baseline `200` preserved, `last_crawl_status='invalid'`.
- **Section 2 — Verified replacement promotion & rollback retention:**
  - Single-batch live replacement (`https://www.shopify.com/careers`): broken v1 (`html_list`) retired to `inactive` for rollback, v2 (`embedded_json`) promoted to `active`, `created=123`, `deactivated=1`, `COMPLETE`, 1 HTTP call.
  - Multi-batch live replacement (`https://www.twilio.com/en-us/company/jobs`, `batch_page_limit=6`): batch 0 (`status='running'`, 60 staged) held v1 as `candidate` with `stale_seed` still active; batch 1 final promoted v1 to `active`, reconciled 110/110 (`created=110`, `deactivated=1`, `COMPLETE`), set `last_successful_job_count=110`.
  - Controlled `repeated_cursor` paging loop fault: upserted valid partial row (`created=1`, `deactivated=0`), blocked candidate v2 promotion (`promoted=None`), retained v1 as `active`, preserved baseline `10`.
- **Section 3 — Idempotent same-`run_id` replay:**
  - Replayed Mozilla `t7-moz-1` and Twilio `t7-tw-mb-1` final batch: both returned `deduplicated=True, reconciled=False` with **0 HTTP calls** and bit-for-bit identical `jobs`, `blueprints`, `crawl_runs`, and `companies` rows.
- **Section 4 — SQL audit:** Verified active/inactive counts, blueprint rollback history, and career-site metadata across all 8 sandbox companies. Temporary PostgreSQL 16 and Redis 7 instances stopped and removed.

## Recovery checks after the V6 audit

The Jobs migration adds `pending_site_metadata`. The Career Site migration adds `companies.last_metadata_run_id`. Apply both V6 PostgreSQL migrations before rolling out workers. The scheduler defaults to discovery and reconciliation on PostgreSQL. Explicit `CRAWLER_AUTO_DISCOVER_BLUEPRINTS` and `CRAWLER_AUTO_RECONCILE` settings override those defaults.

1. In a disposable environment, interrupt a verified run after the Jobs commit and before the Career Site update. Check that the run has a pending metadata row.
2. Replay the same run ID. Verify that the site baseline reflects the committed count, the pending row disappears and the job snapshot remains identical.
3. Repeat with an interruption after the Career Site commit and before acknowledgment. Set a human-review flag before replay. Verify that the receipt prevents replay from clearing the flag.
4. Repeat a capped, multi-batch crawl after evicting the Redis checkpoint. Verify that the run stays `PARTIAL`, the cap applies across all batches and unseen jobs remain active.

The automated cases in `test_reconciliation.py` exercise both interruption points. Task 4 covers Redis eviction and conflicting evidence across batches.

### Closure run on 2026-12-27

All four checks passed with the live [Benji Careers API](https://careers.withbenji.com/api/v1/jobs?limit=1), separate disposable PostgreSQL Jobs and Career Site databases, and a private Redis socket. Temporary PostgreSQL triggers interrupted writes at each transaction boundary. Each replay used a fresh crawler instance.

- `close-before` interrupted the Career Site update. Three jobs committed, one metadata row remained pending and the baseline was null. Replay restored the baseline to 3, recorded the run ID and cleared the pending row. All job columns matched the pre-replay snapshot.
- `close-after` interrupted deletion of the pending row after the Career Site commit. Replay recognized the receipt, preserved the newly set human-review flag and baseline of 3, and cleared the pending row. All job columns remained unchanged.
- `close-cap` used one page per batch and a one-job limit across three batches. Redis checkpoints were deleted after batches 0 and 1. PostgreSQL recovery retained one staged job. Verification returned `PARTIAL` with `capped_by_max_jobs` and `incomplete_total: 1 of 3`. Both the new job and unseen seed remained active. The baseline remained null.

Both replayed runs returned `deduplicated=True` and `reconciled=False`. The temporary database and Redis servers were stopped.
