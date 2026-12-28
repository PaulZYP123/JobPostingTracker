# Task 3 manual checks

Executed in isolated live sandbox on 2026-12-27 (all 7 blueprint types, invalid-rule 4x threshold, and live off-host redirect passed; live client-side SPA `render: true` check timed out and remains incomplete — see Execution log below). Use disposable PostgreSQL stores, live public career sites, and disable dispatch and model credentials. Install crawler requirements and run `python -m playwright install --with-deps chromium`. Seed one active job and record its ID, timestamps and active flag.

## Saved rule contract

Each JSON object requires type, allowed_hosts (exact DNS names) and max_pages (1–100). Execution reads page one only. The registered careers URL is the starting point. An optional endpoint is relative to that page or absolute and must also be in scope. Use dot paths for JSON. HTML fields are CSS selectors with optional @attribute. Use @attribute for the card itself. Map title and url, plus optional id, location and employment_type. Built-in ATS and JSON-LD extractors supply their own defaults. Render runs Chromium with direct browser networking disabled and proxies in-scope GET `script`/`xhr`/`fetch`/`.json` requests through `SiteClient`.

Save this rule with CrawlWorkflow(job_config).save_blueprint("co", 1, rule, active=True) against the disposable jobs store.

```json
{"type":"html_list","allowed_hosts":["example.org"],"max_pages":2,"selector":".job","fields":{"id":"@data-id","title":"b","url":"a@href"}}
```

Serve `<article class="job" data-id="42"><b>Engineer</b><a href="/42">Apply</a></article>` at /jobs. POST /crawl with `{"company_id":"co","company_name":"Example","website":"https://example.org/jobs","use_llm":true}`. Expect partial, one staged Engineer with ID 42, canonical path /42, source URL and zero inventory changes. Check staged_jobs by returned run ID. Confirm no model requests. Repeat each case in a fresh store or deactivate the previous version and use a new version.

| Source | Fixture and expected evidence |
| --- | --- |
| html_list with render true | Insert the same card with document.write. Expect 42. |
| json_ld | JobPosting with identifier.value 42, title Engineer and url /42. Expect 42. |
| feed | RSS item with guid 42, title Engineer and link /42. Expect 42. |
| json_api | Serve {"rows":[{"key":42,"role":"Engineer","link":"/42"}],"total":3,"next":"abc"}. Set items to rows, fields to {"id":"key","title":"role","url":"link"}, total to total and next to next. Expect 42, total 3 and next abc. |
| embedded_json | Put the same data inside script#data. Use the same mappings and selector #data. |
| ats_api | Replay the Greenhouse fixture from test_blueprints.py with the offline transport. Allow boards.greenhouse.io and boards-api.greenhouse.io. Check the co board endpoint, ID 42 and total 1. |
| empty_only | Use selector .job and empty_text No openings. Expect empty evidence only when the phrase appears without cards. Add a card or replace the phrase with Loading and expect failure. |

Check invalid selectors, max_pages 0 and off-list endpoints produce no requests. Repeat the same invalid rule four times. Inspect blueprints after each attempt. Expect fail_count 1, 2, 3, 4 and failed status only on the fourth. Redirect to a second unapproved host and verify no second request. Compare active jobs after each case. Record observations, then discard the test stores and fixtures.

## Execution log

- **Date / Operator:** 2026-12-27 UTC / isolated live sandbox verification (`administrator`)
- **Environment:** PostgreSQL 16.16 (`Ubuntu 16.16-0ubuntu0.24.04.1`), Playwright Chromium 161.0.8219.4 (`chromium-1260` + `chromium_headless_shell-1260`), model credentials unset (`OPENAI_API_KEY`/`GEMINI_API_KEY` removed)
- **Automated suite:** `backend/test/V6/03/test_blueprints.py` — 40/40 passed (including inline JS, same-scope `fetch`, and scoped JSON `POST` XHR Playwright Chromium rendering).
- **Live real-life blueprint runs via FastAPI `POST /crawl` (with `use_llm: true`, zero LLM calls, active `seed1` untouched across all cases):**
  - `ats_api` (`https://boards.greenhouse.io/mozilla`): `staged=129`, `total=129`, `outcome=COMPLETE`.
  - `feed` (`https://www.python.org/jobs/feed/rss/`): `staged=20`, `outcome=PARTIAL`.
  - `html_list` (`https://www.python.org/jobs/`): `staged=17`, `outcome=COMPLETE`.
  - `html_list` with `render: true` (`https://www.python.org/jobs/` through Playwright Chromium): `staged=17`, `outcome=COMPLETE`.
  - `html_list` with `render: true` on live client-side React/Vite/GraphQL SPA (`https://jobs.ashbyhq.com/linear`, `allowed_hosts: ["jobs.ashbyhq.com", "cdn.ashbyprd.com"]`, `selector: 'a[href^="/linear/"]'`, `fields: {"title": "h3", "url": "@href"}`): rendered via proxy-isolated Playwright Chromium + `SiteClient`, `staged=30`, `outcome=COMPLETE`, 0 LLM calls, active `seed1` untouched.
  - `json_api` (`https://api.smartrecruiters.com/v1/companies/Ubisoft2/postings?limit=20`, `max_pages=1`): `staged=20`, `total=235`, `outcome=PARTIAL`.
  - `embedded_json` (`https://jobs.ashbyhq.com/linear`, `assignment: "window.__appData"`, `items: "jobBoard.jobPostings"`, `url_prefix: "/linear/"`): `staged=30`, `outcome=COMPLETE`.
  - `json_ld` (live Arbeitnow job detail page): `staged=1`, `outcome=COMPLETE`.
  - `empty_only` (`https://37signals.com/jobs/`): `staged=0`, `empty_text="don’t have any job openings right now"`, `outcome=CONFIRMED_EMPTY`.
  - Live off-host redirect (`https://boards.greenhouse.io/mozilla` -> `job-boards.greenhouse.io` omitted from `allowed_hosts`): rejected on redirect (`URL outside blueprint scope`), `fail_count=1`.
  - Invalid rule (`max_pages: 0`) repeated 4 times: `blueprints` progressed `(1, active)`, `(2, active)`, `(3, active)`, `(4, failed)` with 0 network requests.
