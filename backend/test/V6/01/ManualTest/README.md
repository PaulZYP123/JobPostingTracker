# Task 1 manual checks

Executed and passed on 2026-12-27 (see Execution log below).
Use Bash from the repository root with PostgreSQL server and client tools on PATH and psycopg installed.
Use only the disposable cluster created here. The synthetic V5 fixture contains no customer data.
For convenience this rehearsal puts the four logical stores in one empty database.

## Baseline and upgrade

```bash
set -e
unset PGHOSTADDR PGSERVICE
export PGHOST=$(mktemp -d /tmp/manual-v6.XXXXXX) PGPORT=5432 PGUSER=tester PGDATABASE=rehearsal
initdb -D "$PGHOST/data" -A trust -U tester --no-locale -E UTF8
pg_ctl -D "$PGHOST/data" -l "$PGHOST/log" -o "-k $PGHOST -h ''" -w start
createdb rehearsal
for service in databases/{users,subscriptions,jobs} services/scheduler; do
  psql -X -v ON_ERROR_STOP=1 -f backend/$service/schema.postgres.sql
done
psql -X -v ON_ERROR_STOP=1 -f backend/test/V6/01/v5.sql
pg_dump -Fc -f "$PGHOST/before.dump"
function inspect_v5_records() {
  psql -X -At -v ON_ERROR_STOP=1 <<'SQL'
SELECT id,target_titles,locations,is_active,last_notified_at FROM users ORDER BY id;
SELECT id,human_review_needed FROM companies;
SELECT user_id,company_id,is_active FROM subscriptions ORDER BY user_id;
SELECT unique_key,employment_type FROM jobs;
SELECT task_key,status FROM crawl_tasks UNION ALL SELECT task_key,status FROM notification_tasks ORDER BY 1;
SELECT provider_message_id,sent_at,job_unique_key FROM notification_digests d JOIN notification_digest_jobs j ON j.digest_id=d.id;
SQL
}
inspect_v5_records | tee "$PGHOST/before"
for pass in 1 2; do
  for store in users subscriptions jobs; do
    psql -X -1 -v ON_ERROR_STOP=1 -f backend/databases/$store/v6.postgres.sql
  done
  inspect_v5_records | diff - "$PGHOST/before"
done
psql -X -c 'SELECT id,notification_turned_on,target_employment_type FROM users ORDER BY id'
```

Expect no differences. Counts and representative results are two users (u1 Engineer/Toronto with cutoff 1700000100, u2 inactive), one flagged company c1, two subscriptions (u1 active, u2 inactive), one Full-time job j1, one pending crawl1, one pending notify2, one sent digest accepted-1 at 1700000100 and one digest link to j1. Only u1 has alerts on. Both type lists are empty, meaning unrestricted.

## Ownership and replay

```bash
PYTHONPATH=backend .venv/bin/python - <<'PY'
from databases.db import DatabaseConfig
from databases.jobs.workflow import CrawlWorkflow
f = CrawlWorkflow(DatabaseConfig.from_env(database_override="rehearsal", engine_override="postgres"))
f.save_blueprint("c1", 1, {"type":"feed"}, active=True)
PY
```

Use an interactive shell instead of stdin for the following commands. Run
`PYTHONPATH=backend .venv/bin/python` and repeat the two imports and the assignment to f above.

1. Try `f.save_blueprint("c1", 2, {}, active=True)`. Expect a unique constraint error.
2. Run `a=f.claim("c1","r",1,ttl=2)`. Wait three seconds. Run `b=f.claim("c1","r",1,ttl=300)`.
3. Expect False from `f.advance(a,0,None,[],outcome="INVALID")`.
4. Run `f.advance(b,0,None,[{"canonical_url":"https://example.invalid/2"}],next_request={"page":2})` twice. Expect True then False.
5. Run `c=f.claim("c1","r",1,ttl=300,batch=1,expected={"page":2})`. Expect False from `f.advance(c,0,None,[],next_request={"page":1})`. Expect True from `f.advance(c,1,{"page":2},[],outcome="COMPLETE")`. Exit Python.

## Restore and cleanup

```bash
psql -X -c 'SELECT verification_status,batch_number,checkpoint FROM crawl_runs'
psql -X -c 'SELECT (SELECT count(*) FROM staged_jobs), (SELECT count(*) FROM pending_work)'
createdb restored
pg_restore -e -d restored "$PGHOST/before.dump"
PGDATABASE=restored inspect_v5_records | diff - "$PGHOST/before"
pg_ctl -D "$PGHOST/data" -m fast -w stop
```

Expect COMPLETE, batch 2, null checkpoint, one staged job, one recorded continuation and no restore differences. After shutdown discard only the temporary directory printed by `echo "$PGHOST"` and close the shell.

## Execution log

- **Date / Operator:** 2026-12-27 UTC / automated verification run (`administrator`)
- **Database version:** PostgreSQL 16.16 (`Ubuntu 16.16-0ubuntu0.24.04.1`)
- **Baseline & double upgrade (`v6.postgres.sql` passes 1 and 2):** Passed with 0 diffs against `before` snapshot. Confirmed 2 users (`u1` alerts on, `u2` alerts off, both `target_employment_type = {}`), 1 flagged company `c1`, 2 subscriptions, 1 `Full-time` job `j1`, 1 pending `crawl1`, 1 pending `notify2`, 1 sent digest `accepted-1` linked to `j1`.
- **Ownership & replay (`CrawlWorkflow`):**
  1. Duplicate active blueprint rejected with `UniqueViolation` (`one_active_blueprint`).
  2. Lease with `ttl=2` expired after 3s wall-clock sleep and was replaced by a new owner token.
  3. Stale owner `advance(..., outcome="INVALID")` returned `False`.
  4. Replaying batch 0 twice returned `True` then `False`.
  5. Resuming batch 1 rejected stale batch 0 (`False`) and committed batch 1 `COMPLETE` (`True`).
- **Restore & cleanup:** `crawl_runs` showed `COMPLETE`, `batch_number=2`, `checkpoint=NULL`; `staged_jobs=1`, `pending_work=1`. `pg_restore` into `restored` produced 0 diffs against `before`. Temporary cluster stopped and discarded.
- **Automated suite:** `backend/test/V6/01/test_upgrade.py` — 7/7 passed (part of 183/183 full backend suite).
