"""Database repository for JobPostingTracker's Job database (PostgreSQL & MySQL, Unix timestamps)."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from databases.db import (
    DatabaseConfig,
    execute_schema_file,
    open_db_connection,
)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
POSTGRES_SCHEMA_PATH = Path(__file__).with_name("schema.postgres.sql")
MAX_UNIQUE_KEY_LEN = 512
MySQLConfig = DatabaseConfig


def utc_now_unix() -> int:
    """Return current UTC timestamp as integer Unix epoch seconds."""
    return int(time.time())


def to_unix_timestamp(value: Any) -> Optional[int]:
    """Convert int/float/datetime/ISO-8601 string into integer Unix epoch seconds."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = int(value)
        if num > 100_000_000_000:  # milliseconds -> seconds
            num //= 1000
        return num
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            num = int(float(cleaned))
            if num > 100_000_000_000:
                num //= 1000
            return num
        except ValueError:
            pass
        iso = cleaned.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            pass
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
            try:
                dt = datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
            except ValueError:
                continue
    return None


def migrate_timestamp_columns(
    cur: Any,
    table: str,
    pk_col: str,
    column_specs: dict[str, bool],
) -> None:
    """Convert legacy VARCHAR timestamp columns to BIGINT Unix epoch seconds in place.

    column_specs maps column_name -> is_nullable (True for NULL, False for NOT NULL).
    """
    cur.execute(
        """
        SELECT COLUMN_NAME, DATA_TYPE
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
        """,
        (table,),
    )
    types = {row["COLUMN_NAME"]: row["DATA_TYPE"].lower() for row in cur.fetchall()}

    cols_to_migrate = [
        col for col in column_specs if col in types and types[col] != "bigint"
    ]
    if not cols_to_migrate:
        return

    select_cols = ", ".join([pk_col, *cols_to_migrate])
    cur.execute(f"SELECT {select_cols} FROM {table}")
    rows = cur.fetchall()
    now_ts = utc_now_unix()

    for row in rows:
        updates: list[str] = []
        params: list[Any] = []
        for col in cols_to_migrate:
            converted = to_unix_timestamp(row[col])
            if converted is None and not column_specs[col]:
                converted = now_ts
            updates.append(f"{col} = %s")
            params.append(str(converted) if converted is not None else None)
        params.append(row[pk_col])
        cur.execute(
            f"UPDATE {table} SET {', '.join(updates)} WHERE {pk_col} = %s",
            params,
        )

    for col in cols_to_migrate:
        null_sql = "NULL" if column_specs[col] else "NOT NULL"
        cur.execute(f"ALTER TABLE {table} MODIFY COLUMN {col} BIGINT {null_sql}")


def normalize_unique_key(unique_key: str) -> str:
    """Ensure unique_key fits within MySQL utf8mb4 composite index limits."""
    if len(unique_key) <= MAX_UNIQUE_KEY_LEN:
        return unique_key
    digest = hashlib.sha256(unique_key.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def normalize_string_list(value: Optional[str | Sequence[str]]) -> list[str]:
    """Normalize a string, JSON-encoded list, or sequence of strings into a deduplicated list[str]."""
    if value is None:
        return []
    items: list[str] = []
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    items = [str(x).strip() for x in parsed if str(x).strip()]
                else:
                    items = [stripped]
            except json.JSONDecodeError:
                items = [stripped]
        else:
            items = [stripped]
    else:
        for entry in value:
            cleaned = str(entry).strip()
            if cleaned:
                items.append(cleaned)

    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def serialize_string_list(value: Optional[str | Sequence[str]]) -> str:
    """Serialize a list of strings to deterministic JSON."""
    return json.dumps(normalize_string_list(value), ensure_ascii=False)


class JobRepository:
    """PostgreSQL / MySQL persistence layer for jobs, raw page snapshots, and crawl runs."""

    def __init__(self, config: Optional[DatabaseConfig] = None) -> None:
        self.config = config or DatabaseConfig.from_env(
            database_env_var="MYSQL_DATABASE",
            postgres_database_env_var="POSTGRES_JOBS_DATABASE",
            default_database="jobalerts_jobs",
        )
        self._local = threading.local()
        self._init_schema()

    def _open_connection(self) -> Any:
        return open_db_connection(self.config)

    @contextmanager
    def session(self) -> Iterator[Any]:
        """Reuse a single DB connection and transaction across a batch of operations."""
        existing = getattr(self._local, "conn", None)
        if existing is not None:
            yield existing
            return

        conn = self._open_connection()
        self._local.conn = conn
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._local.conn = None
            conn.close()

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        existing = getattr(self._local, "conn", None)
        if existing is not None:
            yield existing
            return

        conn = self._open_connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        schema_file = POSTGRES_SCHEMA_PATH if self.config.is_postgres else SCHEMA_PATH
        with self._connect() as conn:
            with conn.cursor() as cur:
                execute_schema_file(cur, schema_file)
                if self.config.is_postgres:
                    execute_schema_file(cur, schema_file.with_name("v6.postgres.sql"))
                else:
                    self._migrate_columns(cur)

    def _migrate_columns(self, cur: Any) -> None:
        """Ensure list columns and Unix BIGINT timestamps on existing tables."""
        cur.execute(
            """
            SELECT COLUMN_NAME, DATA_TYPE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'jobs'
            """
        )
        cols = {row["COLUMN_NAME"]: row["DATA_TYPE"].lower() for row in cur.fetchall()}

        if "employment_type" not in cols:
            cur.execute("ALTER TABLE jobs ADD COLUMN employment_type VARCHAR(100) NULL")
        if "target_job" not in cols:
            cur.execute("ALTER TABLE jobs ADD COLUMN target_job TEXT NOT NULL AFTER company_name")
            cur.execute("UPDATE jobs SET target_job = '[]' WHERE target_job = '' OR target_job IS NULL")

        if cols.get("company_name") == "varchar":
            cur.execute("ALTER TABLE jobs MODIFY COLUMN company_name TEXT NOT NULL")

        cur.execute("SELECT id, company_name, target_job FROM jobs")
        for row in cur.fetchall():
            new_company = serialize_string_list(row["company_name"])
            new_target = serialize_string_list(row["target_job"])
            if new_company != row["company_name"] or new_target != row["target_job"]:
                cur.execute(
                    "UPDATE jobs SET company_name = %s, target_job = %s WHERE id = %s",
                    (new_company, new_target, row["id"]),
                )

        for tbl in ("crawl_runs", "raw_snapshots"):
            cur.execute(
                """
                SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = 'company_name'
                """,
                (tbl,),
            )
            col_row = cur.fetchone()
            if col_row and col_row["DATA_TYPE"].lower() == "varchar":
                cur.execute(f"ALTER TABLE {tbl} MODIFY COLUMN company_name TEXT NOT NULL")

        migrate_timestamp_columns(
            cur, "crawl_runs", "id", {"started_at": False, "finished_at": True}
        )
        migrate_timestamp_columns(cur, "raw_snapshots", "id", {"fetched_at": False})
        migrate_timestamp_columns(
            cur,
            "jobs",
            "id",
            {
                "posted_at": True,
                "first_seen_at": False,
                "last_seen_at": False,
                "content_updated_at": False,
            },
        )

    def reset_tables(self) -> None:
        """Delete all rows (intended for isolated test databases)."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM jobs")
                cur.execute("DELETE FROM raw_snapshots")
                cur.execute("DELETE FROM crawl_runs")
                if self.config.is_postgres:
                    cur.execute("DELETE FROM blueprints")

    def start_crawl_run(
        self,
        *,
        company_id: str,
        company_name: str | Sequence[str],
        career_url: str,
        started_at: Optional[int | str | datetime] = None,
    ) -> str:
        run_id = str(uuid.uuid4())
        ts = to_unix_timestamp(started_at) if started_at is not None else utc_now_unix()
        company_name_json = serialize_string_list(company_name)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crawl_runs (
                        id, company_id, company_name, career_url, status, started_at
                    ) VALUES (%s, %s, %s, %s, 'running', %s)
                    """,
                    (run_id, company_id, company_name_json, career_url, ts),
                )
        return run_id

    def finish_crawl_run(
        self,
        *,
        run_id: str,
        status: str,
        strategy_used: Optional[str] = None,
        discovered_count: int = 0,
        created_count: int = 0,
        updated_count: int = 0,
        unchanged_count: int = 0,
        deactivated_count: int = 0,
        extraction_failed_count: int = 0,
        error_message: Optional[str] = None,
        finished_at: Optional[int | str | datetime] = None,
    ) -> None:
        ts = to_unix_timestamp(finished_at) if finished_at is not None else utc_now_unix()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE crawl_runs
                    SET status = %s,
                        strategy_used = %s,
                        finished_at = %s,
                        discovered_count = %s,
                        created_count = %s,
                        updated_count = %s,
                        unchanged_count = %s,
                        deactivated_count = %s,
                        extraction_failed_count = %s,
                        error_message = %s
                    WHERE id = %s
                    """ + (" AND blueprint_version IS NULL" if self.config.is_postgres else ""),
                    (
                        status,
                        strategy_used,
                        ts,
                        discovered_count,
                        created_count,
                        updated_count,
                        unchanged_count,
                        deactivated_count,
                        extraction_failed_count,
                        error_message,
                        run_id,
                    ),
                )

    def job_urls_by_key(self, company_id: str) -> dict[str, str]:
        """Load every posting identity, including inactive jobs that may reappear."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT unique_key, canonical_url FROM jobs WHERE company_id = %s",
                    (company_id,),
                )
                return {row["unique_key"]: row["canonical_url"] for row in cur.fetchall()}

    def get_job_by_unique_key(
        self, company_id: str, unique_key: str
    ) -> Optional[dict[str, Any]]:
        norm_key = normalize_unique_key(unique_key)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM jobs
                    WHERE company_id = %s AND unique_key = %s
                    """,
                    (company_id, norm_key),
                )
                row = cur.fetchone()
        return self._deserialize_job(row) if row else None

    def touch_unchanged_job(
        self,
        *,
        company_id: str,
        unique_key: str,
        crawl_run_id: str,
        company_name: Optional[str | Sequence[str]] = None,
        target_job: Optional[str | Sequence[str]] = None,
        observed_at: Optional[int | str | datetime] = None,
    ) -> None:
        """Update observation Unix timestamp without altering content_updated_at."""
        ts = to_unix_timestamp(observed_at) if observed_at is not None else utc_now_unix()
        norm_key = normalize_unique_key(unique_key)
        with self._connect() as conn:
            with conn.cursor() as cur:
                if company_name is not None or target_job is not None:
                    cur.execute(
                        "SELECT company_name, target_job FROM jobs WHERE company_id = %s AND unique_key = %s",
                        (company_id, norm_key),
                    )
                    row = cur.fetchone()
                    if row is not None:
                        merged_company = normalize_string_list(row["company_name"])
                        if company_name is not None:
                            merged_company = normalize_string_list(
                                [*merged_company, *normalize_string_list(company_name)]
                            )
                        merged_target = normalize_string_list(row["target_job"])
                        if target_job is not None:
                            merged_target = normalize_string_list(
                                [*merged_target, *normalize_string_list(target_job)]
                            )
                        cur.execute(
                            """
                            UPDATE jobs
                            SET company_name = %s,
                                target_job = %s,
                                last_seen_at = %s,
                                is_active = TRUE,
                                last_crawl_run_id = %s
                            WHERE company_id = %s AND unique_key = %s
                            """,
                            (
                                json.dumps(merged_company, ensure_ascii=False),
                                json.dumps(merged_target, ensure_ascii=False),
                                ts,
                                crawl_run_id,
                                company_id,
                                norm_key,
                            ),
                        )
                        return

                cur.execute(
                    """
                    UPDATE jobs
                    SET last_seen_at = %s,
                        is_active = TRUE,
                        last_crawl_run_id = %s
                    WHERE company_id = %s AND unique_key = %s
                    """,
                    (ts, crawl_run_id, company_id, norm_key),
                )

    def upsert_raw_snapshot(
        self,
        *,
        company_id: str,
        company_name: str | Sequence[str],
        unique_key: str,
        source_job_id: Optional[str],
        canonical_url: str,
        content_type: str,
        content_hash: str,
        raw_content: str,
        extraction_status: str,
        extraction_method: Optional[str] = None,
        extraction_error: Optional[str] = None,
        crawl_run_id: Optional[str] = None,
        fetched_at: Optional[int | str | datetime] = None,
    ) -> None:
        ts = to_unix_timestamp(fetched_at) if fetched_at is not None else utc_now_unix()
        norm_key = normalize_unique_key(unique_key)
        company_name_json = serialize_string_list(company_name)
        with self._connect() as conn:
            with conn.cursor() as cur:
                if self.config.is_postgres:
                    sql = """
                    INSERT INTO raw_snapshots (
                        company_id, company_name, unique_key, source_job_id,
                        canonical_url, content_type, content_hash, raw_content,
                        fetched_at, extraction_status, extraction_method,
                        extraction_error, last_crawl_run_id
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (company_id, unique_key) DO UPDATE SET
                        company_name = EXCLUDED.company_name,
                        source_job_id = COALESCE(EXCLUDED.source_job_id, raw_snapshots.source_job_id),
                        canonical_url = EXCLUDED.canonical_url,
                        content_type = EXCLUDED.content_type,
                        content_hash = EXCLUDED.content_hash,
                        raw_content = EXCLUDED.raw_content,
                        fetched_at = EXCLUDED.fetched_at,
                        extraction_status = EXCLUDED.extraction_status,
                        extraction_method = EXCLUDED.extraction_method,
                        extraction_error = EXCLUDED.extraction_error,
                        last_crawl_run_id = COALESCE(EXCLUDED.last_crawl_run_id, raw_snapshots.last_crawl_run_id)
                    """
                else:
                    sql = """
                    INSERT INTO raw_snapshots (
                        company_id, company_name, unique_key, source_job_id,
                        canonical_url, content_type, content_hash, raw_content,
                        fetched_at, extraction_status, extraction_method,
                        extraction_error, last_crawl_run_id
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        company_name = VALUES(company_name),
                        source_job_id = COALESCE(VALUES(source_job_id), source_job_id),
                        canonical_url = VALUES(canonical_url),
                        content_type = VALUES(content_type),
                        content_hash = VALUES(content_hash),
                        raw_content = VALUES(raw_content),
                        fetched_at = VALUES(fetched_at),
                        extraction_status = VALUES(extraction_status),
                        extraction_method = VALUES(extraction_method),
                        extraction_error = VALUES(extraction_error),
                        last_crawl_run_id = COALESCE(VALUES(last_crawl_run_id), last_crawl_run_id)
                    """
                cur.execute(
                    sql,
                    (
                        company_id,
                        company_name_json,
                        norm_key,
                        source_job_id,
                        canonical_url,
                        content_type,
                        content_hash,
                        raw_content,
                        ts,
                        extraction_status,
                        extraction_method,
                        extraction_error,
                        crawl_run_id,
                    ),
                )

    def update_snapshot_extraction(
        self,
        *,
        snapshot_id: int,
        extraction_status: str,
        extraction_method: Optional[str] = None,
        extraction_error: Optional[str] = None,
    ) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE raw_snapshots
                    SET extraction_status = %s,
                        extraction_method = %s,
                        extraction_error = %s
                    WHERE id = %s
                    """,
                    (extraction_status, extraction_method, extraction_error, snapshot_id),
                )

    def upsert_job(
        self,
        *,
        company_id: str,
        company_name: str | Sequence[str],
        unique_key: str,
        source_job_id: Optional[str],
        canonical_url: str,
        title: str,
        location: Optional[str],
        department: Optional[str],
        employment_type: Optional[str],
        description_snippet: Optional[str],
        details: dict[str, Any],
        content_hash: str,
        extraction_method: str,
        posted_at: Optional[int | str | datetime],
        crawl_run_id: Optional[str],
        target_job: Optional[str | Sequence[str]] = None,
        observed_at: Optional[int | str | datetime] = None,
    ) -> tuple[str, dict[str, Any]]:
        """Insert or update a job. All timestamps are stored as integer Unix epoch seconds."""
        ts = to_unix_timestamp(observed_at) if observed_at is not None else utc_now_unix()
        posted_unix = to_unix_timestamp(posted_at)
        norm_key = normalize_unique_key(unique_key)
        company_list = normalize_string_list(company_name)
        target_list = normalize_string_list(target_job)
        details_json = json.dumps(details, sort_keys=True, ensure_ascii=False)

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM jobs
                    WHERE company_id = %s AND unique_key = %s
                    """,
                    (company_id, norm_key),
                )
                existing = cur.fetchone()

                if existing is None:
                    company_json = json.dumps(company_list, ensure_ascii=False)
                    target_json = json.dumps(target_list, ensure_ascii=False)
                    cur.execute(
                        """
                        INSERT INTO jobs (
                            company_id, company_name, target_job, unique_key, source_job_id,
                            canonical_url, title, location, department,
                            employment_type, description_snippet, details_json,
                            content_hash, extraction_method, is_active, posted_at,
                            first_seen_at, last_seen_at, content_updated_at,
                            last_crawl_run_id
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, %s, %s, %s, %s, %s)
                        """,
                        (
                            company_id,
                            company_json,
                            target_json,
                            norm_key,
                            source_job_id,
                            canonical_url,
                            title,
                            location,
                            department,
                            employment_type,
                            description_snippet,
                            details_json,
                            content_hash,
                            extraction_method,
                            posted_unix,
                            ts,
                            ts,
                            ts,
                            crawl_run_id,
                        ),
                    )
                    action = "created"
                else:
                    merged_companies = normalize_string_list(
                        [*normalize_string_list(existing["company_name"]), *company_list]
                    )
                    merged_targets = normalize_string_list(
                        [*normalize_string_list(existing["target_job"]), *target_list]
                    )
                    company_json = json.dumps(merged_companies, ensure_ascii=False)
                    target_json = json.dumps(merged_targets, ensure_ascii=False)

                    changed = any(
                        [
                            existing["content_hash"] != content_hash,
                            existing["title"] != title,
                            existing["location"] != location,
                            existing["department"] != department,
                            existing["employment_type"] != employment_type,
                            existing["description_snippet"] != description_snippet,
                            existing["details_json"] != details_json,
                            existing["posted_at"] != posted_unix,
                            existing["canonical_url"] != canonical_url,
                        ]
                    )
                    if changed:
                        cur.execute(
                            """
                            UPDATE jobs
                            SET company_name = %s,
                                target_job = %s,
                                source_job_id = COALESCE(%s, source_job_id),
                                canonical_url = %s,
                                title = %s,
                                location = %s,
                                department = %s,
                                employment_type = %s,
                                description_snippet = %s,
                                details_json = %s,
                                content_hash = %s,
                                extraction_method = %s,
                                is_active = TRUE,
                                posted_at = %s,
                                last_seen_at = %s,
                                content_updated_at = %s,
                                last_crawl_run_id = COALESCE(%s, last_crawl_run_id)
                            WHERE company_id = %s AND unique_key = %s
                            """,
                            (
                                company_json,
                                target_json,
                                source_job_id,
                                canonical_url,
                                title,
                                location,
                                department,
                                employment_type,
                                description_snippet,
                                details_json,
                                content_hash,
                                extraction_method,
                                posted_unix,
                                ts,
                                ts,
                                crawl_run_id,
                                company_id,
                                norm_key,
                            ),
                        )
                        action = "updated"
                    else:
                        cur.execute(
                            """
                            UPDATE jobs
                            SET company_name = %s,
                                target_job = %s,
                                is_active = TRUE,
                                last_seen_at = %s,
                                last_crawl_run_id = COALESCE(%s, last_crawl_run_id)
                            WHERE company_id = %s AND unique_key = %s
                            """,
                            (company_json, target_json, ts, crawl_run_id, company_id, norm_key),
                        )
                        action = "unchanged"

                cur.execute(
                    """
                    SELECT * FROM jobs
                    WHERE company_id = %s AND unique_key = %s
                    """,
                    (company_id, norm_key),
                )
                updated_row = cur.fetchone()

        return action, self._deserialize_job(updated_row)

    def mark_missing_jobs_inactive(
        self,
        *,
        company_id: str,
        seen_unique_keys: set[str],
        crawl_run_id: str,
    ) -> int:
        """Deactivate previously active jobs not seen in a successful, complete crawl."""
        norm_keys = sorted({normalize_unique_key(k) for k in seen_unique_keys})
        with self._connect() as conn:
            with conn.cursor() as cur:
                if not norm_keys:
                    cur.execute(
                        """
                        UPDATE jobs
                        SET is_active = FALSE,
                            last_crawl_run_id = %s
                        WHERE company_id = %s AND is_active = TRUE
                        """,
                        (crawl_run_id, company_id),
                    )
                    return cur.rowcount

                placeholders = ",".join("%s" for _ in norm_keys)
                params: list[Any] = [crawl_run_id, company_id, *norm_keys]
                cur.execute(
                    f"""
                    UPDATE jobs
                    SET is_active = FALSE,
                        last_crawl_run_id = %s
                    WHERE company_id = %s
                      AND is_active = TRUE
                      AND unique_key NOT IN ({placeholders})
                    """,
                    params,
                )
                return cur.rowcount

    def iter_active_jobs(self, company_id: str, *, page_size: int = 500) -> Iterator[dict[str, Any]]:
        """Read bounded pages by immutable row ID, independent of tied timestamps."""
        if page_size < 1:
            raise ValueError("page_size must be positive")
        last_id = 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                while True:
                    cur.execute(
                        """
                        SELECT * FROM jobs
                        WHERE company_id = %s AND is_active = TRUE AND id > %s
                        ORDER BY id LIMIT %s
                        """,
                        (company_id, last_id, page_size),
                    )
                    rows = cur.fetchall()
                    for row in rows:
                        yield self._deserialize_job(row)
                    if len(rows) < page_size:
                        return
                    last_id = rows[-1]["id"]

    def list_jobs(
        self,
        *,
        company_id: Optional[str] = None,
        active_only: bool = True,
        discovered_after: Optional[int | str | datetime] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if company_id:
            clauses.append("company_id = %s")
            params.append(company_id)
        if active_only:
            clauses.append("is_active = TRUE")
        if discovered_after is not None:
            after_unix = to_unix_timestamp(discovered_after)
            if after_unix is not None:
                clauses.append("first_seen_at > %s")
                params.append(after_unix)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, offset])

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT * FROM jobs
                    {where_sql}
                    ORDER BY first_seen_at DESC, id DESC
                    LIMIT %s OFFSET %s
                    """,
                    params,
                )
                rows = cur.fetchall()
        return [self._deserialize_job(r) for r in rows]

    def list_crawl_runs(
        self,
        *,
        company_id: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                if company_id:
                    cur.execute(
                        """
                        SELECT * FROM crawl_runs
                        WHERE company_id = %s
                        ORDER BY started_at DESC
                        LIMIT %s
                        """,
                        (company_id, limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT * FROM crawl_runs
                        ORDER BY started_at DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                rows = cur.fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["company_name"] = normalize_string_list(item.get("company_name"))
            result.append(item)
        return result

    def list_failed_snapshots(
        self,
        *,
        company_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                if company_id:
                    cur.execute(
                        """
                        SELECT * FROM raw_snapshots
                        WHERE extraction_status = 'failed' AND company_id = %s
                        ORDER BY fetched_at DESC
                        LIMIT %s
                        """,
                        (company_id, limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT * FROM raw_snapshots
                        WHERE extraction_status = 'failed'
                        ORDER BY fetched_at DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                rows = cur.fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["company_name"] = normalize_string_list(item.get("company_name"))
            result.append(item)
        return result

    @staticmethod
    def _deserialize_job(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        item["company_name"] = normalize_string_list(item.get("company_name"))
        item["target_job"] = normalize_string_list(item.get("target_job"))
        item["is_active"] = bool(item["is_active"])
        try:
            item["details"] = json.loads(item.pop("details_json", "{}") or "{}")
        except json.JSONDecodeError:
            item["details"] = {}
        return item
