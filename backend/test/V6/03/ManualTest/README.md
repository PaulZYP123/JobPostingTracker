# Task 3 manual checks

Partially executed on 2026-12-27 (offline Greenhouse `ats_api` + invalid-rule 4x failure threshold on PostgreSQL 16.16 passed; controlled public HTTPS host cases remain pending — see Execution log below). Use disposable PostgreSQL stores, a test company co and a controlled HTTPS host in place of example.org. Disable dispatch and model credentials. Install crawler requirements and run `python -m playwright install --with-deps chromium`. Seed one active job and record its ID, timestamps and active flag.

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

- **Date / Operator:** 2026-12-27 UTC / automated verification run (`administrator`)
- **Environment:** PostgreSQL 16.16 (`Ubuntu 16.16-0ubuntu0.24.04.1`), Playwright Chromium 161.0.8219.4 (`chromium-1260` + `chromium_headless_shell-1260`)
- **Automated suite:** `backend/test/V6/03/test_blueprints.py` — 39/39 passed (including Playwright Chromium rendering, Workday + redirected Greenhouse `ats_api`, optional fields, missing `next`/`total`, `empty_only`, hidden empty-text, and Atom `rel="alternate"`).
- **Executed locally via FastAPI `POST /crawl` + SQL inspection:**
  - Invalid rule (`max_pages: 0`) repeated 4 times with `use_llm: true`: zero network requests, `blueprints` progressed `fail_count=1/active`, `2/active`, `3/active`, `4/failed`; seeded active job `seed1` remained untouched (`is_active=t`, `last_seen_at=2`).
  - `ats_api` Greenhouse offline replay (`boards.greenhouse.io` + `boards-api.greenhouse.io`): resolved `/v1/boards/co/jobs?content=true`, extracted ID `42`, `reported_total=1`, seeded active job untouched.
- **Remaining pending manual checks (require a controlled public HTTPS host in place of `example.org`):**
  - Live `POST /crawl` against controlled HTTPS fixtures for `html_list`, `html_list` (`render: true`), `json_ld`, `feed`, `json_api`, `embedded_json`, `empty_only` (valid, loading, contradictory card), and redirect to an unapproved host.
