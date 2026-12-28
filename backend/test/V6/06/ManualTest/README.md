# Task 6 manual checks

Executed in isolated sandbox on 2026-12-27 (see Execution log below).

## Setup

Use disposable PostgreSQL 16 databases (`jobs_db`, `subs_db`) and a local Redis 7 instance (never production or staging). Run the real crawler service (`POST /crawl` with `"discover_blueprint": true` or `CRAWLER_AUTO_DISCOVER_BLUEPRINTS=1`) with Playwright Chromium available.

- Keep `OPENAI_API_KEY` and `GEMINI_API_KEY` **unset** during Section 1 to prove deterministic discovery runs with zero LLM calls.
- Enable a real `OPENAI_API_KEY` (or `GEMINI_API_KEY`) for Sections 2–5.
- Before starting, create each company in `subs_db` and seed one active job (`seed1`) in `jobs_db` (recording `id`, `is_active`, and `last_seen_at`) to confirm Task 6 performs **zero inventory writes** to `jobs`.

## 1. Deterministic discovery with no active blueprint (LLM disabled)

Ensure `blueprints` has **no** rows for each company, then send `POST /crawl` with `"discover_blueprint": true`. Confirm every candidate passes schema/scope validation, dry-runs through Execution + Pagination + Verification without re-fetching pages, activates as `version = 1` (`status = 'active'`), and stages verified jobs.

| Discovery path | Live real-life career site | Expected blueprint & outcome |
| --- | --- | --- |
| Supported ATS (direct) | `https://boards.greenhouse.io/mozilla`, `https://jobs.ashbyhq.com/linear` | `type: "ats_api"`, `blueprint_discovered: true`, `verification_outcome: "COMPLETE"`, staged count matches `meta.total`, `version = 1` active. |
| Supported ATS (embedded on company domain) | `https://supabase.com/careers`, `https://www.cloudflare.com/careers/jobs/` | Discovers embedded Ashby/Greenhouse board (`type: "ats_api"`), `verification_outcome: "COMPLETE"`, `version = 1` active with 0 LLM calls. |
| `JobPosting` JSON-LD | Live job posting detail URL from `https://www.arbeitnow.com/api/job-board-api` (HTML page containing `<script type="application/ld+json">` `@type: "JobPosting"`) | `type: "json_ld"`, `verification_outcome: "COMPLETE"`, 1 staged job, single HTTP fetch. |
| RSS / Atom link | `https://www.python.org/jobs/` (publishes `<link rel="alternate" type="application/rss+xml" href="/jobs/feed/rss/">`) | `type: "feed"`, `endpoint: "https://www.python.org/jobs/feed/rss/"`, `verification_outcome: "PARTIAL"` (`unproven_feed_coverage`), `version = 1` active. |
| Public JSON API | `https://api.smartrecruiters.com/v1/companies/Ubisoft2/postings?limit=50` | `type: "json_api"`, inferred `items: "content"` and `total: "totalFound"`, dry-runs pagination, `version = 1` active without re-fetching page 1. |
| Embedded JSON | Live page with embedded JSON job data (e.g., Next.js `__NEXT_DATA__` career board or `window.__appData` page without ATS URL match) | `type: "embedded_json"`, `verification_outcome: "COMPLETE"`, single HTTP fetch, `version = 1` active. |
| Explicit empty site | `https://37signals.com/jobs/` (while displaying `"we don’t have any job openings right now"`) | `type: "empty_only"`, `staged_jobs: []`, `verification_outcome: "CONFIRMED_EMPTY"`, `version = 1` active, seeded `seed1` untouched. |

## 2. Custom HTML discovery via real LLM (sanitized source, sample rows & paging controls)

Enable `OPENAI_API_KEY` (or `GEMINI_API_KEY`) and crawl a live single-company custom HTML job board that has no ATS provider, JSON-LD, RSS/Atom feed, embedded JSON, or public API (for example, `https://fly.io/jobs/`):

1. Trigger `POST /crawl` with `"discover_blueprint": true` and no saved blueprint.
2. Confirm the sanitizer strips `<style>`, `<svg>`, inline non-data `<script>`, and comments while retaining sample job rows and pagination links within the prompt budget.
3. Confirm the LLM returns a valid declarative `html_list` blueprint matching `Blueprint.model_json_schema()` and restricted to the site's `allowed_hosts`.
4. Confirm dry-run executes Execution + Pagination + Verification without re-fetching page 1, activates `version = 1`, and stages all extracted jobs.
5. Re-run `POST /crawl` immediately afterwards with LLM credentials unset to prove the newly activated blueprint now runs deterministically with zero LLM calls.

## 3. Automatic repair of an invalid active blueprint & broken selector recovery

Using `https://fly.io/jobs/` and `https://www.python.org/jobs/` (with `OPENAI_API_KEY` / `GEMINI_API_KEY` enabled):

1. **Broken container selector:** Insert an active `version = 1` `html_list` blueprint with a broken container selector (`".deliberately-broken-job-container"` on `https://fly.io/jobs/` or `"ol.nonexistent-jobs li"` on `https://www.python.org/jobs/`).
   - Trigger `POST /crawl` with `"discover_blueprint": true`.
   - Confirm `v1` produces `INVALID` (`unexplained_zero_results`), is deactivated to `status = 'inactive'` (retained for rollback), and discovery/repair activates `version = 2` (`status = 'active'`) with verified live jobs staged (`blueprint_repaired: true`).
2. **Broken field selector with error feedback:** Insert an active `version = 1` `html_list` blueprint on `https://fly.io/jobs/` using the working card selector but `"fields.title": "span.deliberately-broken-title"`.
   - Trigger `POST /crawl` with `"discover_blueprint": true`.
   - Confirm the validation/extraction error (`Missing mapped element span.deliberately-broken-title`) is passed into LLM repair, `v1` becomes `'inactive'`, and repaired `v2` activates as `'active'` with valid staged jobs.

## 4. Rediscovery when an `empty_only` blueprint encounters listings

1. Save an active `version = 1` blueprint for `https://www.python.org/jobs/` with:
   ```json
   {
     "type": "empty_only",
     "allowed_hosts": ["www.python.org"],
     "max_pages": 1,
     "selector": "ol.list-recent-jobs li",
     "empty_text": "No openings right now"
   }
   ```
2. Trigger `POST /crawl` with `"discover_blueprint": true`.
3. Confirm `empty_only` detects the live listing cards, deactivates `version = 1` (`status = 'inactive'`), reruns discovery, activates `version = 2` (`status = 'active'`), and returns verified staged jobs.

## 5. Three unsuccessful attempts preserve inventory and flag for human review

1. Create a test company pointing to a live non-job page with no listings and no explicit empty-openings message (e.g., `https://example.com/`), seed active job `seed1` in `jobs_db`, and trigger `POST /crawl` with `"discover_blueprint": true`.
2. Confirm discovery/repair makes at most **3 attempts** (`discovery_attempts: 3`), activates **no** candidate in `blueprints`, returns `status: "failed"` and `needs_human_review: true`.
3. Confirm in `subs_db` that `companies.human_review_needed = t` and `last_crawl_status = 'failed'`, and confirm in `jobs_db` that `seed1` remains active and unmodified.

## 6. SQL verification (versioning, rollback retention, staged jobs, zero inventory writes)

Run against `jobs_db` and `subs_db`:

```sql
-- jobs_db: check blueprint version history (previous versions retained as 'inactive', at most one 'active')
SELECT company_id, version, status, fail_count, blueprint_json->>'type' AS bp_type
FROM blueprints ORDER BY company_id, version;

-- jobs_db: check crawl runs & staged counts
SELECT r.id, r.company_id, r.blueprint_version, r.status, r.verification_status,
       count(s.canonical_url) AS staged_count
FROM crawl_runs r LEFT JOIN staged_jobs s ON s.run_id = r.id
GROUP BY r.id ORDER BY r.started_at DESC LIMIT 20;

-- jobs_db: confirm zero writes to active jobs inventory
SELECT company_id, unique_key, is_active, last_seen_at FROM jobs ORDER BY company_id;

-- subs_db: confirm review flags
SELECT id, human_review_needed, last_crawl_status FROM companies ORDER BY id;
```

Confirm:
- Every repaired/rediscovered company retains `version = 1` as `inactive` and has `version = 2` as `active`.
- The 3-attempt failure company has zero `active` blueprints and `human_review_needed = t`.
- Every company's `jobs` table still contains only its untouched `seed1` row.

## Cleanup

Drop disposable `jobs_db` and `subs_db` databases, flush/stop local Redis, and do not check off Task 6 in `docs/V6/ToDo.md` until both automated and manual checks pass.

## Execution log

- **Date / Operator:** 2026-12-27 UTC / isolated sandbox verification (`administrator`)
- **Environment:** PostgreSQL 16.16, Redis 7.0.15 (unix socket), Playwright Chromium, disposable `jobs_db` + `subs_db` in `/tmp`, real OpenAI `gpt-4o-mini` for Sections 2–5 (unset in Section 1).
- **Automated suite:** `backend/test/V6/06/test_blueprint_discovery.py` — 34/34 passed (part of 278/278 full backend suite).
- **Section 1 — Deterministic discovery (0 LLM calls):**
  - Direct ATS (Greenhouse): `https://boards.greenhouse.io/mozilla` -> `ats_api` v1 active, `COMPLETE`, 129/129 staged, 3 HTTP calls (redirect + API once).
  - Direct ATS (Ashby): `https://jobs.ashbyhq.com/linear` -> `ats_api` v1 active, `COMPLETE`, 30 staged, 2 HTTP calls.
  - Embedded ATS on company domain: `https://supabase.com/careers` -> `ats_api` (Ashby) v1 active, `COMPLETE`, 77 staged, 2 HTTP calls; `https://www.cloudflare.com/careers/jobs/` -> `ats_api` (Greenhouse) v1 active, `COMPLETE`, 540 staged.
  - `JobPosting` JSON-LD: live Arbeitnow posting URL (`planetlabs/...`) -> `json_ld` v1 active, `COMPLETE`, 1 staged, 2 HTTP calls.
  - RSS link discovery: `https://www.python.org/jobs/` -> `feed` (`https://www.python.org/jobs/feed/rss/`) v1 active, `PARTIAL`, 20 staged, 2 HTTP calls.
  - Embedded JSON (non-ATS): `https://www.shopify.com/careers` -> `embedded_json` (`#rmx-data`, `items: "h.h38ad8215.props.roles"`) v1 active, `COMPLETE`, **123 live Shopify jobs** staged, 1 HTTP call.
  - Public JSON API + offset pagination discovery: `https://api.smartrecruiters.com/v1/companies/Ubisoft2/postings?limit=50` -> `json_api` v1 active, auto-discovered `offset` pagination (`step=50`), 5 pages, 235/235 `COMPLETE`, 6 HTTP calls (page 1 reused).
  - JavaScript-rendered SPA discovery (Playwright Chromium -> XHR API + auto-discovered `start` offset pagination): `https://www.twilio.com/en-us/company/jobs` -> rendered Eightfold SPA (`jobs.twilio.com` + `static.vscdn.net`), skipped `blogs` array, discovered `json_api` (`data.positions`, `positionUrl`, `locations.0`) + `offset` pagination (`param: "start"`, `step: 10`), paginated 11 pages to **110/110 live Twilio jobs** (`COMPLETE`, `exhausted_matching_total`), v1 active, 0 LLM calls.
  - Explicit empty board: `https://37signals.com/jobs/` -> `empty_only` (`don’t have any job openings right now`) v1 active, `CONFIRMED_EMPTY`, 0 staged, 2 HTTP calls.
  - False-positive guards verified live: `https://tailscale.com/careers` no longer selected `/blog/index.xml` or `__NEXT_DATA__` `footer.legalNav`; `https://news.ycombinator.com/jobs` no longer hijacked to a single outbound startup ATS link. Note also that `https://careers.smartrecruiters.com/Ubisoft2` returned a live CAPTCHA challenge and properly triggered Task 2 access failure review flagging.
- **Section 2 — Custom HTML discovery via real OpenAI LLM:**
  - `https://fly.io/jobs/` -> `html_list` v1 active on attempt 1 (`COMPLETE`, 1 staged: `Platform Security Engineer`, 1 HTTP call); immediate replay with LLM unset succeeded deterministically (`COMPLETE`, 1 staged, 1 HTTP call).
  - Scope enforcement confirmed live on `https://www.eff.org/about/opportunities/jobs`: dry-run rejected off-host Paycom URLs (`URL outside blueprint scope`) and activated 0 blueprints.
- **Section 3 — Automatic repair & broken selector recovery:**
  - Broken container selector on `https://fly.io/jobs/`: v1 deactivated (`inactive`), repaired v2 activated (`active`) on attempt 1 (`COMPLETE`, 1 staged, 1 HTTP call).
  - Broken field selector (`span.deliberately-broken-title`) on `https://fly.io/jobs/`: v1 deactivated (`inactive`), validation error passed to real LLM, repaired v2 activated (`active`) on attempt 2 (`COMPLETE`, 1 staged, 1 HTTP call).
  - Broken container selector on `https://www.python.org/jobs/`: v1 deactivated (`inactive`), v2 (`feed`) activated (`active`, `PARTIAL`, 20 staged, 2 HTTP calls).
- **Section 4 — `empty_only` rediscovery:**
  - `https://fly.io/jobs/` (`empty_only` v1) -> v1 deactivated (`inactive`), real LLM discovered `html_list` v2 (`active`, `COMPLETE`, 1 staged, 1 HTTP call).
  - `https://www.python.org/jobs/` (`empty_only` v1) -> v1 deactivated (`inactive`), deterministic `feed` v2 activated (`active`, `PARTIAL`, 20 staged, 2 HTTP calls).
- **Section 5 — 3-attempt failure cap:**
  - `https://example.com/` -> stopped after 3 attempts (`discovery_attempts=3`), 0 blueprints activated, `needs_human_review=True`, `companies.human_review_needed=t`, `last_crawl_status='failed'`, 1 HTTP call.
- **Section 6 — SQL verification:**
  - All 15 sandbox companies retained only their untouched `seed1` row in `jobs` (`ALL_SEED1_UNTOUCHED=True`); blueprint history preserved every prior version as `inactive` with at most one `active` version per company. Disposable PostgreSQL 16 and Redis 7 instances stopped and removed.
