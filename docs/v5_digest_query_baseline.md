# V5 Digest Query & Queue Timing Baseline (Pre-Index Tuning — Task 11)

Captured against live **Cloud SQL PostgreSQL 16** (`jobalerts-pg`, `db-f1-micro`, via `cloud-sql-proxy` on `jobalerts-vm`) **before** any index changes so Teammate B has a clean before/after comparison for Task 4 (Database Indexing).

Reproduce at any time against isolated `*_test` databases:
```bash
PYTHONPATH=. .venv/bin/python scripts/benchmark_digest_baseline.py
```

---

## 1. Fix Applied to Eliminate the 500-Listing Cutoff

- `NotificationService.select_eligible_jobs_for_user()` iterates through active listings per followed company using keyset pagination (`JobRepository.iter_active_jobs(company_id, page_size=DIGEST_JOB_PAGE_SIZE)`), defaulting to **200 rows per page** (`DIGEST_JOB_PAGE_SIZE`, configurable).
- Pagination uses an immutable strictly unique cursor (`WHERE company_id = %s AND is_active = TRUE AND id > %s ORDER BY id LIMIT %s`), guaranteeing **zero duplicate or skipped rows** even when hundreds of listings share tied `first_seen_at` timestamps across page boundaries.
- Verified by unit tests:
  - `test_digest_reaches_matching_job_beyond_500_listings`: 550 non-matching rows + 1 matching row at #551 → delivered across 3 pages (`rows_scanned=551`).
  - `test_digest_pagination_tied_timestamps_across_page_boundaries_no_dupes_or_skips`: 250 eligible rows in 3 tied `first_seen_at` blocks across 7 pages (`page_size=40`) → all 250 returned exactly once.

---

## 2. Representative Benchmark Dataset

- **2,000 total rows** in `jobs` across 4 companies:
  - `megaco`: 1,000 active + 200 inactive (tied `first_seen_at` clusters of 250 rows; matching row at `#0999` beyond 500)
  - `midco`: 400 active | `smallco`: 250 active | `otherco`: 150 active
- Target user (`bench_usr_00`) follows `megaco` + `midco` (1,400 active rows scanned across 9 bounded 200-row pages) with 150 previously delivered jobs excluded via `user_delivered_jobs`.

### Existing Pre-Tuning Indexes on `public.jobs`

| Index | Definition |
| --- | --- |
| `jobs_pkey` | `UNIQUE btree (id)` |
| `uq_jobs_company_key` | `UNIQUE btree (company_id, unique_key)` |
| `idx_jobs_company_active` | `btree (company_id, is_active)` |
| `idx_jobs_first_seen` | `btree (first_seen_at)` |

---

## 3. Measured Pre-Index Query Timings & `EXPLAIN (ANALYZE, BUFFERS)`

### End-to-End `select_eligible_jobs_for_user` (10 runs, `page_size=200`, 1,400 rows scanned, 136 matched)

| Metric | Value |
| --- | --- |
| `min` | `296.17 ms` |
| `p50` | `301.98 ms` |
| `p95` | `308.31 ms` |
| `max` | `321.87 ms` |
| `pages_fetched` / `rows_scanned` / `rows_matched` | `9` pages / `1,400` scanned / `136` matched |
| Verification check | Row `megaco-job-0999` (beyond 500) reached digest |

### PostgreSQL Query Plans (Before Index Tuning)

1. **`iter_active_jobs` — Page 1 (`company_id = 'megaco' AND is_active = TRUE AND id > 0 ORDER BY id LIMIT 200`)**
   ```text
   Limit  (cost=0.28..73.06 rows=200 width=1021) (actual time=0.340..0.451 rows=200 loops=1)
     Buffers: shared hit=122
     ->  Index Scan using jobs_pkey on jobs  (cost=0.28..393.28 rows=1080 width=1021) (actual time=0.339..0.435 rows=200 loops=1)
           Index Cond: (id > '0'::smallint)
           Filter: (is_active AND ((company_id)::text = 'megaco'::text))
           Buffers: shared hit=122
   Planning Time: 1.136 ms | Execution Time: 0.498 ms
   ```
   > **Finding:** PostgreSQL ignores `idx_jobs_company_active (company_id, is_active)` to avoid sorting by `id`, and instead walks `jobs_pkey` while filtering out other companies in the heap. At high multi-company scale, this scan cost grows with total table size rather than per-company active rows.

2. **`iter_active_jobs` — Page 5 (`id > 6210 LIMIT 200`)**
   ```text
   Limit  (cost=0.28..74.66 rows=200 width=1021) (actual time=0.034..0.155 rows=200 loops=1)
     ->  Index Scan using jobs_pkey on jobs  (actual time=0.033..0.139 rows=200 loops=1)
           Index Cond: (id > '6210'::smallint)
           Filter: (is_active AND ((company_id)::text = 'megaco'::text))
           Buffers: shared hit=11
   Planning Time: 0.136 ms | Execution Time: 0.203 ms
   ```

3. **Crawler URL Reconciliation (`SELECT unique_key, canonical_url FROM jobs WHERE company_id = 'megaco'`)**
   ```text
   Seq Scan on jobs  (cost=0.00..287.00 rows=1200 width=60) (actual time=0.167..0.816 rows=1200 loops=1)
     Filter: ((company_id)::text = 'megaco'::text)
     Rows Removed by Filter: 800
     Buffers: shared hit=262
   Planning Time: 0.136 ms | Execution Time: 0.902 ms
   ```

---

## 4. Queue Delay Baseline (Live Cloud Tasks Staging)

Measured on `jobalerts-vm` against `jobalerts-crawl-queue` (`1.0/s`, concurrency `2`) and `jobalerts-notification-queue` (`2.0/s`, concurrency `3`):

- **Healthy task queue delay**: `0 s` – `2 s`
- **Digest worker execution (no-new-jobs)**: `< 1 s`
- **Crawl worker execution (5-job ATS sample)**: `651 ms` – `3,383 ms`
- **Forced transient `503` retry backoff**: `10 s` exact (`minBackoff=10s`, `12 s` total queue delay)

---

## 5. Index Recommendations for Teammate B (Task 4: Database Indexing)

1. **Digest active-job keyset pagination**:
   ```sql
   CREATE INDEX CONCURRENTLY idx_jobs_active_company_id
       ON jobs (company_id, id)
       WHERE is_active = TRUE;
   ```
   Eliminates `jobs_pkey` heap filtering and enables direct ordered keyset seeks per company.
2. **Scheduled crawl URL reconciliation**:
   ```sql
   CREATE INDEX CONCURRENTLY idx_jobs_company_url_lookup
       ON jobs (company_id)
       INCLUDE (unique_key, canonical_url);
   ```
   Eliminates the `Seq Scan` on `job_urls_by_key` via an `Index Only Scan`.
