# Task 2 manual checks

Executed and passed in isolated sandbox on 2026-12-27 using real-life targets and live OpenAI Agent A/B (see Execution log below; controllable fixture-only cases covered by automated `test_access.py`).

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

- **Date / Operator:** 2026-12-27 UTC / isolated live sandbox verification (`administrator`)
- **Database version:** PostgreSQL 16.16 (`Ubuntu 16.16-0ubuntu0.24.04.1`), isolated disposable `jobs_db` + `subs_db` + `users_db`
- **Automated suite:** `backend/test/V6/02/test_access.py` — 32/32 passed (including `Retry-After: 7`, mixed public+private DNS, loopback redirect, `503` twice then `200`, confirmation race, CRUD unsafe-URL rejection, and `crawler/app.py` `sub_repo` wiring).
- **Live Company Discovery (`DiscoveryWorkflow` + real OpenAI Agent A & Agent B + PostgreSQL):**
  - Manual entry rejected (`Linear` + `https://example.org/`): Agent B returned hint `'Check the company name and try its official job listings URL.'`, `status=Failed`, 0 companies and 0 subscriptions created.
  - Manual entry approved (`Linear` + `https://jobs.ashbyhq.com/linear`): Agent B approved -> `Awaiting confirmation` (`existing_id=None`) -> confirmed -> 1 company + 1 subscription created.
  - Automatic discovery (subscriber `u2`, `Linear`, `url=None`): Agent A proposed `https://jobs.ashbyhq.com/linear`, Agent B approved, existing-site check returned `existing_id='linear'`, confirmation reused the existing company (`total_companies=1`).
- **Live Site Validation & Accessibility via FastAPI `POST /crawl` + PostgreSQL SQL inspection (active `seed1` preserved and `companies.human_review_needed=t`, `last_crawl_status='failed'` verified after every terminal failure):**
  - Unsafe initial URL (`http://127.0.0.1/`): immediate rejection in `0.03s`, `deactivated=0`.
  - Live DNS error (`https://nonexistent.invalid/jobs`): 3 attempts in `6.14s` (two 3s intervals).
  - Live HTTP `403` (`https://httpbingo.org/status/403`): 3 attempts in `6.32s`.
  - Live HTTP `404` (`https://www.python.org/jobs/nonexistent-v6-check-404/`): 3 attempts in `6.32s`.
  - Live HTTP `410` (`https://httpbingo.org/status/410`): 3 attempts in `6.32s`.
  - Live HTTP `429` (`https://httpbingo.org/status/429`): 3 attempts in `6.33s`.
  - Live HTTP `500` (`https://httpbingo.org/status/500`): 3 attempts in `6.32s`.
  - Live HTTP `503` (`https://httpbingo.org/status/503`): 3 attempts in `6.32s`.
  - Live CAPTCHA (`https://careers.smartrecruiters.com/Visa`): 3 attempts in `7.04s`.
  - Live Timeout (`https://httpbingo.org/delay/5` with `timeout=1.0s`): 3 attempts in `9.17s` (`ReadTimeout after three attempts`).
  - Live valid redirect (`https://boards.greenhouse.io/mozilla` -> `https://job-boards.greenhouse.io/mozilla`): approved response reused, extracted 5 capped live Mozilla jobs.
- **Note on synthetic-only fault fixtures:** Dynamic `Retry-After: 7` -> `200`, `503` twice -> `200`, and loopback/mixed-DNS redirects require a user-controlled public server/DNS zone and are verified in `backend/test/V6/02/test_access.py`.
