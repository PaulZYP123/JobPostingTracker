# Task 11 production verification

Updated 2026-12-28 03:16:00 UTC.

This one-time check finished.

The old VM scheduler was disabled before the three production schedules were enabled. The first recovery returned HTTP 200 at 01:30 UTC. Gmail TLS login succeeded. This report checks delivery records, not inbox receipt.

VM scheduler — ActiveState=inactive, UnitFileState=disabled

- v6-prod-digest-odd — ENABLED, last attempt 2026-12-28T02:00:00.856123Z, status code 0
- v6-prod-pending-recovery — ENABLED, last attempt 2026-12-28T03:15:15.503851Z, status code 0
- v6-prod-crawl-even — ENABLED, last attempt 2026-12-28T03:00:00.574871Z, status code 0

Status code 0 indicates success. A code of -1 before the first attempt means the job has yet to run.

## Digest at 02:00 UTC

Trigger completed. Considered 5, enqueued 5, recorded 5.

| Task state | Outcome | Attempts | Count |
|---|---|---:|---:|
| completed | no_new_jobs | 1 | 5 |

All planned tasks completed.


## Crawl at 03:00 UTC

Trigger completed. Considered 7, enqueued 7, recorded 7.

| Task state | Outcome | Attempts | Count |
|---|---|---:|---:|
| completed | completed | 1 | 2 |
| completed | handed_off_browser | 1 | 1 |
| failed | needs_human_review | 1 | 4 |

Review incomplete or failed tasks.

- 2 runs marked completed, 27 listings discovered and 27 created.
- 5 runs marked failed, 0 listings discovered and 0 created.
- 1 runs marked partial, 140 listings discovered and 0 created.

0 leases and 0 unsubmitted work items.

