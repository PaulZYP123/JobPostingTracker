# How much data did the test process?

[Scale test](../distributed.py) · [Recorded counts](results.json)

Each of nine trials processes 200 synthetic companies with a fresh run ID per company. Each run submits 50 distinct job URLs and repeats the first 10. The test checks completed run counts, total rows and the minimum row count per run using a left join, so a run with no staged records cannot disappear from the checks.

Across 1,800 runs, PostgreSQL received 108,000 input records and retained 90,000 rows. The 18,000 repeats share a run ID and canonical URL with an earlier input. The upsert keeps one row per pair. The workload reuses the same 10,000 distinct URLs across trials. Describe this as processing volume, never as 90,000 distinct vacancies or live users.
