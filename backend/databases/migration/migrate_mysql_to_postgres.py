"""Migrate all 4 JobPostingTracker MySQL databases to PostgreSQL on Google Cloud SQL.

Features:
- Preserves exact primary keys, foreign keys, Unix timestamps, UTF-8 text, and JSON payloads.
- Converts MySQL TINYINT(1) flags to PostgreSQL BOOLEAN cleanly.
- Resets PostgreSQL BIGSERIAL sequences after explicit-ID inserts so new writes never collide.
- Supports --target-suffix _staging for safe staging rehearsal without touching production.
- Optionally exports a timestamped JSON snapshot backup before writing to target.

Never hardcodes credentials; reads source MYSQL_* and target PG* / POSTGRES_* variables from .env.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from databases.db import DatabaseConfig, db_connection, execute_schema_file
from databases.jobs.repository import normalize_string_list


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: tuple[str, ...]
    pk_columns: tuple[str, ...]
    bool_columns: tuple[str, ...] = ()
    serial_column: Optional[str] = None

    def source_columns(self, cur: Any) -> str:
        """Supply defaults for columns missing from pre-V5 MySQL databases."""
        defaults = {
            "subscriptions": {"target_locations": "NULL"},
            "users": {"target_titles": "NULL", "locations": "NULL",
                      "notification_turned_on": "is_active", "target_employment_type": "NULL"},
            "jobs": {"employment_type": "NULL"},
            "companies": {"human_review_needed": "0", "last_crawled_at": "NULL",
                          "last_successful_job_count": "NULL", "last_crawl_status": "NULL"},
        }.get(self.name)
        if not defaults:
            return ", ".join(self.columns)
        cur.execute(f"SHOW COLUMNS FROM {self.name}")
        present = {row["Field"] for row in cur.fetchall()}
        return ", ".join(
            f"{defaults[col]} AS {col}" if col in defaults and col not in present else col
            for col in self.columns
        )


@dataclass(frozen=True)
class DatabaseMigrationSpec:
    logical_name: str
    mysql_env_var: str
    postgres_env_var: str
    default_db: str
    postgres_schema_path: Path
    tables: tuple[TableSpec, ...]


MIGRATION_SPECS: tuple[DatabaseMigrationSpec, ...] = (
    DatabaseMigrationSpec(
        logical_name="jobs",
        mysql_env_var="MYSQL_DATABASE",
        postgres_env_var="POSTGRES_JOBS_DATABASE",
        default_db="jobalerts_jobs",
        postgres_schema_path=REPO_ROOT / "databases" / "jobs" / "schema.postgres.sql",
        tables=(
            TableSpec(
                name="crawl_runs",
                columns=(
                    "id",
                    "company_id",
                    "company_name",
                    "career_url",
                    "strategy_used",
                    "status",
                    "started_at",
                    "finished_at",
                    "discovered_count",
                    "created_count",
                    "updated_count",
                    "unchanged_count",
                    "deactivated_count",
                    "extraction_failed_count",
                    "error_message",
                ),
                pk_columns=("id",),
            ),
            TableSpec(
                name="raw_snapshots",
                columns=(
                    "id",
                    "company_id",
                    "company_name",
                    "unique_key",
                    "source_job_id",
                    "canonical_url",
                    "content_type",
                    "content_hash",
                    "raw_content",
                    "fetched_at",
                    "extraction_status",
                    "extraction_method",
                    "extraction_error",
                    "last_crawl_run_id",
                ),
                pk_columns=("id",),
                serial_column="id",
            ),
            TableSpec(
                name="jobs",
                columns=(
                    "id",
                    "company_id",
                    "company_name",
                    "target_job",
                    "unique_key",
                    "source_job_id",
                    "canonical_url",
                    "title",
                    "location",
                    "department",
                    "employment_type",
                    "description_snippet",
                    "details_json",
                    "content_hash",
                    "extraction_method",
                    "is_active",
                    "posted_at",
                    "first_seen_at",
                    "last_seen_at",
                    "content_updated_at",
                    "last_crawl_run_id",
                ),
                pk_columns=("id",),
                bool_columns=("is_active",),
                serial_column="id",
            ),
        ),
    ),
    DatabaseMigrationSpec(
        logical_name="users",
        mysql_env_var="MYSQL_USERS_DATABASE",
        postgres_env_var="POSTGRES_USERS_DATABASE",
        default_db="jobalerts_users",
        postgres_schema_path=REPO_ROOT / "databases" / "users" / "schema.postgres.sql",
        tables=(
            TableSpec(
                name="users",
                columns=(
                    "id",
                    "email",
                    "display_name",
                    "timezone",
                    "digest_hour",
                    "new_subscriber_policy",
                    "is_active",
                    "last_notified_at",
                    "target_titles",
                    "target_employment_type",
                    "notification_turned_on",
                    "locations",
                    "created_at",
                    "updated_at",
                ),
                pk_columns=("id",),
                bool_columns=("is_active", "notification_turned_on"),
            ),
            TableSpec(
                name="notification_digests",
                columns=(
                    "id",
                    "user_id",
                    "scheduled_for",
                    "status",
                    "provider_message_id",
                    "error_message",
                    "created_at",
                    "sent_at",
                ),
                pk_columns=("id",),
            ),
            TableSpec(
                name="notification_digest_jobs",
                columns=("digest_id", "company_id", "job_unique_key"),
                pk_columns=("digest_id", "company_id", "job_unique_key"),
            ),
        ),
    ),
    DatabaseMigrationSpec(
        logical_name="subscriptions",
        mysql_env_var="MYSQL_SUBSCRIPTIONS_DATABASE",
        postgres_env_var="POSTGRES_SUBSCRIPTIONS_DATABASE",
        default_db="jobalerts_subscriptions",
        postgres_schema_path=REPO_ROOT
        / "databases"
        / "subscriptions"
        / "schema.postgres.sql",
        tables=(
            TableSpec(
                name="companies",
                columns=(
                    "id",
                    "name",
                    "career_url",
                    "human_review_needed",
                    "last_crawled_at",
                    "last_successful_job_count",
                    "last_crawl_status",
                    "is_active",
                    "created_at",
                    "updated_at",
                ),
                pk_columns=("id",),
                bool_columns=("is_active", "human_review_needed"),
            ),
            TableSpec(
                name="subscriptions",
                columns=(
                    "id",
                    "user_id",
                    "company_id",
                    "target_jobs",
                    "target_locations",
                    "include_existing_jobs",
                    "is_active",
                    "subscribed_at",
                    "updated_at",
                ),
                pk_columns=("id",),
                bool_columns=("include_existing_jobs", "is_active"),
            ),
        ),
    ),
    DatabaseMigrationSpec(
        logical_name="queues",
        mysql_env_var="MYSQL_QUEUES_DATABASE",
        postgres_env_var="POSTGRES_QUEUES_DATABASE",
        default_db="jobalerts_queues",
        postgres_schema_path=REPO_ROOT
        / "services"
        / "scheduler"
        / "schema.postgres.sql",
        tables=(
            TableSpec(
                name="schedule_triggers",
                columns=(
                    "trigger_key",
                    "trigger_type",
                    "schedule_date",
                    "timezone",
                    "enqueued_count",
                    "triggered_at",
                ),
                pk_columns=("trigger_key",),
            ),
            TableSpec(
                name="crawl_tasks",
                columns=(
                    "id",
                    "task_key",
                    "company_id",
                    "schedule_date",
                    "payload_json",
                    "status",
                    "attempts",
                    "max_attempts",
                    "available_at",
                    "lease_until",
                    "worker_id",
                    "crawl_run_id",
                    "crawl_status",
                    "last_error",
                    "created_at",
                    "updated_at",
                    "completed_at",
                ),
                pk_columns=("id",),
                serial_column="id",
            ),
            TableSpec(
                name="notification_tasks",
                columns=(
                    "id",
                    "task_key",
                    "user_id",
                    "digest_key",
                    "digest_id",
                    "payload_json",
                    "status",
                    "attempts",
                    "max_attempts",
                    "available_at",
                    "lease_until",
                    "worker_id",
                    "delivery_status",
                    "last_error",
                    "created_at",
                    "updated_at",
                    "completed_at",
                ),
                pk_columns=("id",),
                serial_column="id",
            ),
        ),
    ),
)


def _convert_row(row: dict[str, Any], table: TableSpec) -> tuple[Any, ...]:
    bool_set = set(table.bool_columns)
    values: list[Any] = []
    for col in table.columns:
        val = row[col]
        if col == "target_employment_type":
            val = normalize_string_list(val)
        if col in bool_set and val is not None:
            val = bool(val)
        values.append(val)
    return tuple(values)


def _source_config(spec: DatabaseMigrationSpec) -> DatabaseConfig:
    return DatabaseConfig.from_env(
        database_env_var=spec.mysql_env_var,
        default_database=spec.default_db,
        engine_override="mysql",
    )


def _target_config(
    spec: DatabaseMigrationSpec, *, target_suffix: str = ""
) -> DatabaseConfig:
    base_cfg = DatabaseConfig.from_env(
        database_env_var=spec.mysql_env_var,
        postgres_database_env_var=spec.postgres_env_var,
        default_database=spec.default_db,
        engine_override="postgres",
    )
    if target_suffix:
        return DatabaseConfig(
            host=base_cfg.host,
            port=base_cfg.port,
            user=base_cfg.user,
            password=base_cfg.password,
            database=f"{base_cfg.database}{target_suffix}",
            engine="postgres",
            sslmode=base_cfg.sslmode,
        )
    return base_cfg


def migrate_all(
    *,
    target_suffix: str = "",
    truncate_target: bool = False,
    backup_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Copy all rows from source MySQL databases into target Cloud SQL PostgreSQL databases."""
    summary: dict[str, Any] = {
        "started_at_unix": int(time.time()),
        "target_suffix": target_suffix,
        "databases": {},
    }

    if backup_dir is not None:
        backup_dir.mkdir(parents=True, exist_ok=True)

    for spec in MIGRATION_SPECS:
        src_cfg = _source_config(spec)
        dst_cfg = _target_config(spec, target_suffix=target_suffix)
        db_report: dict[str, Any] = {
            "source_db": src_cfg.database,
            "target_db": dst_cfg.database,
            "tables": {},
        }

        exported_tables: dict[str, list[dict[str, Any]]] = {}
        with db_connection(src_cfg) as src_conn:
            with src_conn.cursor() as src_cur:
                for table in spec.tables:
                    order_by = ", ".join(table.pk_columns)
                    col_list = table.source_columns(src_cur)
                    src_cur.execute(
                        f"SELECT {col_list} FROM {table.name} ORDER BY {order_by}"
                    )
                    exported_tables[table.name] = list(src_cur.fetchall())

        if backup_dir is not None:
            backup_path = backup_dir / f"{spec.default_db}.json"
            backup_path.write_text(
                json.dumps(exported_tables, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            db_report["backup_file"] = str(backup_path)

        with db_connection(dst_cfg) as dst_conn:
            with dst_conn.cursor() as dst_cur:
                execute_schema_file(dst_cur, spec.postgres_schema_path)
                if spec.logical_name in {"users", "subscriptions", "jobs"}:
                    execute_schema_file(dst_cur, spec.postgres_schema_path.with_name("v6.postgres.sql"))

                if truncate_target:
                    for table in reversed(spec.tables):
                        dst_cur.execute(f"DELETE FROM {table.name}")

                for table in spec.tables:
                    rows = exported_tables[table.name]
                    col_list = ", ".join(table.columns)
                    placeholders = ", ".join("%s" for _ in table.columns)
                    pk_list = ", ".join(table.pk_columns)
                    non_pk = [c for c in table.columns if c not in table.pk_columns]
                    if non_pk:
                        update_sql = ", ".join(f"{c} = EXCLUDED.{c}" for c in non_pk)
                        upsert_sql = (
                            f"INSERT INTO {table.name} ({col_list}) VALUES ({placeholders}) "
                            f"ON CONFLICT ({pk_list}) DO UPDATE SET {update_sql}"
                        )
                    else:
                        upsert_sql = (
                            f"INSERT INTO {table.name} ({col_list}) VALUES ({placeholders}) "
                            f"ON CONFLICT ({pk_list}) DO NOTHING"
                        )

                    for row in rows:
                        dst_cur.execute(upsert_sql, _convert_row(row, table))

                    if table.serial_column:
                        dst_cur.execute(
                            f"""
                            SELECT setval(
                                pg_get_serial_sequence(%s, %s),
                                COALESCE((SELECT MAX({table.serial_column}) FROM {table.name}), 1),
                                (SELECT COUNT(*) > 0 FROM {table.name})
                            )
                            """,
                            (table.name, table.serial_column),
                        )

                    dst_cur.execute(f"SELECT COUNT(*) AS cnt FROM {table.name}")
                    target_count = int(dst_cur.fetchone()["cnt"])
                    db_report["tables"][table.name] = {
                        "source_rows": len(rows),
                        "target_rows": target_count,
                    }

        summary["databases"][spec.logical_name] = db_report

    summary["finished_at_unix"] = int(time.time())
    return summary


def main() -> None:
    load_dotenv(REPO_ROOT / ".env")
    parser = argparse.ArgumentParser(
        description="Migrate JobPostingTracker MySQL databases to PostgreSQL on Cloud SQL."
    )
    parser.add_argument(
        "--target-suffix",
        default="",
        help="Optional database suffix for rehearsal (e.g. '_staging').",
    )
    parser.add_argument(
        "--truncate-target",
        action="store_true",
        help="Clear target PostgreSQL tables before loading rows.",
    )
    parser.add_argument(
        "--backup-dir",
        default="",
        help="Optional directory to save a pre-migration JSON snapshot backup.",
    )
    args = parser.parse_args()

    backup_path = Path(args.backup_dir) if args.backup_dir else None
    report = migrate_all(
        target_suffix=args.target_suffix,
        truncate_target=args.truncate_target,
        backup_dir=backup_path,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
