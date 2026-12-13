# MySQL to PostgreSQL on Google Cloud SQL — Migration & Cutover Runbook

This runbook documents the schema inventory, type/constraint mappings, connection setup, staging rehearsal, production cutover (with write-window handling), and rollback procedure for migrating JobPostingTracker from local MySQL 8 to **PostgreSQL 16 on Google Cloud SQL** (`jobalerts-pg` in `us-central1`).

---

## 1. Schema Inventory & Type Mappings

All 4 logical databases (`jobalerts_jobs`, `jobalerts_users`, `jobalerts_subscriptions`, `jobalerts_queues`) and 11 tables live inside a single Cloud SQL for PostgreSQL instance (`jobalerts-vm-7429:us-central1:jobalerts-pg`), alongside isolated `*_staging` and `*_test` logical databases.

| Database | Table | Primary Key | Uniqueness & Foreign Keys |
| :--- | :--- | :--- | :--- |
| `jobalerts_jobs` | `crawl_runs` | `id VARCHAR(36)` | Index `(company_id, started_at)` |
| `jobalerts_jobs` | `raw_snapshots` | `id BIGSERIAL` | `UNIQUE (company_id, unique_key)`, `FK last_crawl_run_id -> crawl_runs(id) ON DELETE SET NULL` |
| `jobalerts_jobs` | `jobs` | `id BIGSERIAL` | `UNIQUE (company_id, unique_key)`, `FK last_crawl_run_id -> crawl_runs(id) ON DELETE SET NULL` |
| `jobalerts_users` | `users` | `id VARCHAR(64)` | `UNIQUE (email)` |
| `jobalerts_users` | `notification_digests` | `id VARCHAR(64)` | `FK user_id -> users(id) ON DELETE CASCADE` |
| `jobalerts_users` | `notification_digest_jobs` | `(digest_id, company_id, job_unique_key)` | `FK digest_id -> notification_digests(id) ON DELETE CASCADE` |
| `jobalerts_subscriptions` | `companies` | `id VARCHAR(120)` | Index `(is_active)`, functional index `LOWER(name)` for case-insensitive search |
| `jobalerts_subscriptions` | `subscriptions` | `id VARCHAR(64)` | `UNIQUE (user_id, company_id)`, `FK company_id -> companies(id) ON DELETE CASCADE` |
| `jobalerts_queues` | `crawl_tasks` | `id BIGSERIAL` | `UNIQUE (task_key)` |
| `jobalerts_queues` | `notification_tasks` | `id BIGSERIAL` | `UNIQUE (task_key)` |
| `jobalerts_queues` | `schedule_triggers` | `trigger_key VARCHAR(128)` | — |

### MySQL → PostgreSQL Type & Query Behavior Differences

| Feature | MySQL 8 | PostgreSQL 16 (Cloud SQL) | Application Handling |
| :--- | :--- | :--- | :--- |
| Auto-increment IDs | `BIGINT AUTO_INCREMENT` | `BIGSERIAL` | Migration script runs `setval(pg_get_serial_sequence(...), MAX(id))` after explicit-ID load. |
| Booleans | `TINYINT(1)` (`0`/`1`) | `BOOLEAN` (`FALSE`/`TRUE`) | Repositories use portable `TRUE`/`FALSE` SQL literals and Python `bool` bind params. |
| Enumerated status fields | `ENUM(...)` | `VARCHAR(...) CHECK (col IN (...))` | Enforces identical allowed values without custom Postgres enum DDL locks. |
| Small integer | `TINYINT` (`digest_hour`) | `SMALLINT CHECK (0..23)` | Identical range enforced at DB + DRF serializer layer. |
| Large text & JSON strings | `MEDIUMTEXT` / `LONGTEXT` | `TEXT` (UTF-8 up to 1 GB) | Preserves exact JSON serialization and full UTF-8 (`UTF8` server encoding). |
| Unix timestamps | `BIGINT` | `BIGINT` | Identical integer Unix epoch seconds across all 27 timestamp columns. |
| Idempotent inserts | `INSERT IGNORE INTO ...` | `INSERT INTO ... ON CONFLICT (...) DO NOTHING` | Engine-aware SQL in `databases/users/repository.py` and `services/scheduler/queue_repository.py`. |
| Upserts | `ON DUPLICATE KEY UPDATE` | `ON CONFLICT (...) DO UPDATE SET ... EXCLUDED.*` | Engine-aware SQL in `databases/jobs/repository.py` and `databases/subscriptions/repository.py`. |
| Case-insensitive search | `LOWER(name) LIKE LOWER(%s)` | `name ILIKE %s` | Supported via `SubscriptionRepository.search_companies()` and `GET /companies?q=...`. |
| Queue claiming | `FOR UPDATE SKIP LOCKED` | `FOR UPDATE SKIP LOCKED` | Supported natively in both MySQL 8 and PostgreSQL 16. |

---

## 2. Connection Configuration (Zero Credentials in Git)

Connections from `jobalerts-vm` to Cloud SQL use **Cloud SQL Auth Proxy** running as a local systemd daemon (`cloud-sql-proxy.service`) bound to `127.0.0.1:5432`. Cloud SQL enforces `--ssl-mode=ENCRYPTED_ONLY` and requires IAM authentication via the VM's service account—no public database firewall exceptions and no static JSON key files.

Set these keys in `/home/Lenovo/JobPostingTracker/.env` (excluded via `.gitignore`, `chmod 600`):

```env
DB_ENGINE=postgres
PGHOST=127.0.0.1
PGPORT=5432
PGUSER=jobalerts
PGPASSWORD=<stored-only-in-vm-.env>
POSTGRES_JOBS_DATABASE=jobalerts_jobs
POSTGRES_USERS_DATABASE=jobalerts_users
POSTGRES_SUBSCRIPTIONS_DATABASE=jobalerts_subscriptions
POSTGRES_QUEUES_DATABASE=jobalerts_queues
```

Existing `MYSQL_*` keys remain in `.env` so rollback is a single-line toggle (`DB_ENGINE=mysql`).

---

## 3. Staging Rehearsal & Validation Procedure

1. Ensure `cloud-sql-proxy.service` is running on `127.0.0.1:5432` and `*_staging` databases exist on `jobalerts-pg`.
2. Export a pre-migration snapshot backup and migrate live MySQL data into `*_staging`:
   ```bash
   cd /home/Lenovo/JobPostingTracker
   ./.venv/bin/python databases/migration/migrate_mysql_to_postgres.py \
     --target-suffix _staging \
     --truncate-target \
     --backup-dir /home/Lenovo/backups/pre_pg_migration
   ```
3. Run automated validation (row counts, field-by-field sampling, UTF-8 encoding, FK/unique constraints, `BIGSERIAL` sequences, and functional CRUD + `ILIKE` + crawl + digest smoke tests):
   ```bash
   ./.venv/bin/python databases/migration/validate_migration.py \
     --target-suffix _staging \
     --sample-limit 0 \
     --functional-smoke
   ```
4. Rehearse rollback by switching `DB_ENGINE=mysql` temporarily, verifying services read/write MySQL cleanly, and verifying the backup archive can restore cleanly.

---

## 4. Production Cutover Procedure (Handling Writes During Cutover)

To prevent split-brain writes or lost mutations during cutover, perform a short **controlled write freeze** (~30–60 seconds):

1. **Take a fresh MySQL dump** before stopping services:
   ```bash
   mysqldump -u jobalerts -p --single-transaction --no-tablespaces --databases \
     jobalerts_jobs jobalerts_users jobalerts_subscriptions jobalerts_queues \
     > /home/Lenovo/backups/mysql_pre_cutover_$(date +%s).sql
   ```
2. **Freeze all writers** (stop the 4 services and pause Cloud Tasks queues so no push retries arrive mid-cutover):
   ```bash
   sudo systemctl stop jobalerts-crawler jobalerts-notification jobalerts-crud-api jobalerts-scheduler
   gcloud tasks queues pause jobalerts-crawl-queue --location=us-central1 --project=jobalerts-vm-7429
   gcloud tasks queues pause jobalerts-notification-queue --location=us-central1 --project=jobalerts-vm-7429
   ```
   *(Any HTTP client calls during this ~30 s window receive fast connection-refused errors and can safely retry; Cloud Tasks holds queued tasks durably until resumed.)*
3. **Run final delta migration** into production PostgreSQL databases (`--target-suffix ""` uses upsert `ON CONFLICT DO UPDATE` + sequence sync):
   ```bash
   ./.venv/bin/python databases/migration/migrate_mysql_to_postgres.py --truncate-target
   ./.venv/bin/python databases/migration/validate_migration.py --sample-limit 0
   ```
4. **Flip `.env` to PostgreSQL:** set `DB_ENGINE=postgres` in `/home/Lenovo/JobPostingTracker/.env`.
5. **Start all 4 services and resume Cloud Tasks queues:**
   ```bash
   sudo systemctl start jobalerts-crawler jobalerts-notification jobalerts-crud-api jobalerts-scheduler
   gcloud tasks queues resume jobalerts-crawl-queue --location=us-central1 --project=jobalerts-vm-7429
   gcloud tasks queues resume jobalerts-notification-queue --location=us-central1 --project=jobalerts-vm-7429
   ```
6. **Verify live health & endpoints:** confirm `GET :8000/health` and `GET :8002/health` report `"database_engine": "postgres"` and verify reads across `/users`, `/companies?q=google`, `/subscriptions`, `/crawl-plan`, `/jobs`, and `/digests`.
7. **Keep local MySQL stopped-but-intact (or read-only backup)** for at least 7 days before decommissioning.

---

## 5. Rollback Procedure

### Fast Rollback (Immediate — < 15 seconds)
If an issue is discovered immediately after cutover (before significant new production writes accumulate on PostgreSQL):
1. Set `DB_ENGINE=mysql` in `/home/Lenovo/JobPostingTracker/.env`.
2. Restart services:
   ```bash
   sudo systemctl restart jobalerts-crawler jobalerts-notification jobalerts-crud-api jobalerts-scheduler
   ```
3. Verify `GET :8002/health` reports `"database_engine": "mysql"`.

### Full Backup Restore (If MySQL Source Must Be Restored)
If you also need to restore MySQL to the exact pre-cutover snapshot:
```bash
mysql -u jobalerts -p < /home/Lenovo/backups/mysql_pre_cutover_<timestamp>.sql
```
If new writes occurred on PostgreSQL before rolling back, export recent rows (`WHERE updated_at >= <cutover_unix>` / `WHERE first_seen_at >= <cutover_unix>`) via `pg_dump` or JSON before flipping `DB_ENGINE=mysql`, and replay them into MySQL so zero post-cutover mutations are lost.
