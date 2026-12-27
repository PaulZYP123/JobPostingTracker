# Task 2 manual checks

Partially executed on 2026-12-27 (local/isolated PostgreSQL + real DNS checks passed; live controlled public HTTPS fixture host and dashboard UI checks remain pending — see Execution log below).

## Setup

Use an isolated development deployment with empty test databases, a test subscriber, a local mail outbox and scheduled dispatch disabled. Use a public HTTPS fixture host you control. In the examples, replace BOARD with that hostname. Use its request log to measure intervals. Do not use customer accounts or send requests to unrelated websites.

Create a company called Example with a known working board. Seed one active job and record its ID, last_seen_at, and the company's last_successful_job_count. Start each failure case with the review flag off. Run one crawl at a time using the crawler's POST /crawl endpoint with JSON like
`{"company_id":"example","company_name":"Example","website":"https://BOARD/jobs"}`.
Use the actual company ID and registered URL. Change the fixture response between cases.

## Add New

1. In the dashboard search for a missing company, choose Add New and enter the company name and careers URL. Have the test Agent B return a correction hint first. Check the hint appears, and no company or subscription is created.
2. Retry with Agent B approving a page that identifies the employer and its openings. Check the review screen before confirmation. Confirm and verify exactly one company and one subscription.
3. Use a second subscriber and automatic discovery. Configure test Agent A to propose the same URL and Agent B to approve it. Confirm the existing company is offered and reused. Verify two subscriptions refer to the same company ID. Also try an empty proposal and check manual entry is offered.
4. Repeat with a new employer. Create its matching company record from the admin screen between review and confirmation. Confirm that the existing record is reused.

## Crawl and inspect

| Fixture response | Expected evidence |
| --- | --- |
| Redirect to a valid /openings page with JobPosting JSON-LD | One request per hop. Extraction uses the returned page and final URL. |
| Redirect to a loopback URL or a test domain with both public and private address records | Stop after the first response. No request to the rejected destination and no retry. |
| Unsafe initial URL, e.g. http://127.0.0.1/ in the isolated crawl request | Immediate failure with no outgoing request. |
| DNS lookup failure or response timeout | Three attempts with three seconds between each failure and the next attempt. Inspect resolver or worker logs for DNS failures. |
| 403, 404, 410, 429, 500, 503, or 200 with a CAPTCHA challenge | Test separately. Three attempts, with a three-second wait after the first two failures. |
| 429 with Retry-After of 7 seconds, then a valid page | Wait at least seven seconds. Use the second response and stop retrying. |
| 503 twice, then a valid page | Two three-second waits, then normal extraction. |

After every terminal failure, check the response reports failed and zero deactivations. In the jobs database compare the active job to the baseline and inspect the failed run. In the subscriptions database confirm human_review_needed (the existing review flag) is true, last_crawl_status is failed and the successful count is unchanged.

```sql
SELECT id,is_active,last_seen_at FROM jobs WHERE company_id='example';
SELECT id,status,error_message FROM crawl_runs WHERE company_id='example' ORDER BY started_at DESC LIMIT 1;
SELECT human_review_needed,last_crawl_status,last_successful_job_count FROM companies WHERE id='example';
```

## Cleanup

Remove fixture responses and test DNS records, discard the disposable databases and outbox, and stop the isolated deployment. Do not mark the task complete until both suites pass.

## Execution log

- **Date / Operator:** 2026-12-27 UTC / automated verification run (`administrator`)
- **Database version:** PostgreSQL 16.16 (`Ubuntu 16.16-0ubuntu0.24.04.1`), isolated disposable `jobs_db` + `subs_db`
- **Automated suite:** `backend/test/V6/02/test_access.py` — 32/32 passed (including CRUD unsafe-URL rejection and `crawler/app.py` `sub_repo` wiring).
- **Executed locally via FastAPI `POST /crawl` + SQL inspection:**
  - Unsafe initial URL (`http://127.0.0.1/`): immediate failure in `0.03s` (no retries), `deactivated_count=0`, `needs_human_review=true`, seeded job preserved (`is_active=t`, `last_seen_at=2`), `companies.human_review_needed=t`, `last_crawl_status='failed'`.
  - Real DNS lookup failure (`https://nonexistent.invalid/jobs`): 3 attempts over `6.19s` (two 3s intervals), `deactivated_count=0`, `needs_human_review=true`, seeded job preserved, failed `crawl_runs` recorded, `companies.human_review_needed=t`, `last_crawl_status='failed'`.
- **Remaining pending manual checks (require a controlled public HTTPS host + running dashboard UI):**
  - Dashboard **Add New** walkthrough (items 1–4) with live Agent A/B and admin confirmation race.
  - Controlled public HTTPS host (`https://BOARD/jobs`) cases: redirect to valid `/openings` with JSON-LD, redirect to loopback/mixed-DNS, timeout, 403/404/410/429/500/503/CAPTCHA, 429 with `Retry-After: 7`, and 503 twice then 200.
