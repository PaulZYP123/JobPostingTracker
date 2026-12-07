"""MySQL repository for JobPostingTracker's Job database (V2 Steps 1-2)."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

import pymysql
from pymysql.cursors import DictCursor


SCHEMA_PATH = Path(__file__).with_name("schema.sql")
MAX_UNIQUE_KEY_LEN = 512


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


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

    # Deduplicate preserving order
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


@dataclass(frozen=True)
class MySQLConfig:
    """Connection settings for MySQL databases."""

    host: str = "127.0.0.1"
    port: int = 3306
    user: str = "jobalerts"
    password: str = ""
    database: str = "jobalerts_jobs"

    @classmethod
    def from_env(
        cls,
        *,
        database_env_var: str = "MYSQL_DATABASE",
        default_database: str = "jobalerts_jobs",
        database_override: Optional[str] = None,
    ) -> "MySQLConfig":
        return cls(
            host=os.getenv("MYSQL_HOST", "127.0.0.1"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            user=os.getenv("MYSQL_USER", "jobalerts"),
            password=os.getenv("MYSQL_PASSWORD", ""),
            database=database_override or os.getenv(database_env_var, default_database),
        )


class JobRepository:
    """MySQL persistence layer for jobs, raw page snapshots, and crawl runs."""

    def __init__(self, config: Optional[MySQLConfig] = None) -> None:
        self.config = config or MySQLConfig.from_env()
        self._local = threading.local()
        self._init_schema()

    def _open_connection(self) -> pymysql.connections.Connection:
        return pymysql.connect(
            host=self.config.host,
            port=self.config.port,
            user=self.config.user,
            password=self.config.password,
            database=self.config.database,
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=False,
            connect_timeout=15,
            read_timeout=30,
            write_timeout=30,
        )

    @contextmanager
    def session(self) -> Iterator[pymysql.connections.Connection]:
        """Reuse a single MySQL connection and transaction across a batch of operations."""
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
    def _connect(self) -> Iterator[pymysql.connections.Connection]:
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
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        statements = [stmt.strip() for stmt in schema_sql.split(";") if stmt.strip()]
        with self._connect() as conn:
            with conn.cursor() as cur:
                for stmt in statements:
                    cur.execute(stmt)
                self._migrate_list_columns(cur)

    def _migrate_list_columns(self, cur: Any) -> None:
        """Ensure existing jobs tables have target_job and JSON-list company_name columns."""
        cur.execute(
            """
            SELECT COLUMN_NAME, DATA_TYPE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'jobs'
            """
        )
        cols = {row["COLUMN_NAME"]: row["DATA_TYPE"] for row in cur.fetchall()}

        if "target_job" not in cols:
            cur.execute(
                "ALTER TABLE jobs ADD COLUMN target_job TEXT NOT NULL AFTER company_name"
            )
            cur.execute("UPDATE jobs SET target_job = '[]' WHERE target_job = '' OR target_job IS NULL")

        if cols.get("company_name") == "varchar":
            cur.execute("ALTER TABLE jobs MODIFY COLUMN company_name TEXT NOT NULL")

        # Upgrade any legacy plain-string company_name rows into JSON arrays.
        cur.execute("SELECT id, company_name, target_job FROM jobs")
        for row in cur.fetchall():
            new_company = serialize_string_list(row["company_name"])
            new_target = serialize_string_list(row["target_job"])
            if new_company != row["company_name"] or new_target != row["target_job"]:
                cur.execute(
                    "UPDATE jobs SET company_name = %s, target_job = %s WHERE id = %s",
                    (new_company, new_target, row["id"]),
                )

        # Ensure crawl_runs and raw_snapshots company_name can also hold JSON lists
        for tbl in ("crawl_runs", "raw_snapshots"):
            cur.execute(
                """
                SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = 'company_name'
                """,
                (tbl,),
            )
            col_row = cur.fetchone()
            if col_row and col_row["DATA_TYPE"] == "varchar":
                cur.execute(f"ALTER TABLE {tbl} MODIFY COLUMN company_name TEXT NOT NULL")

    def reset_tables(self) -> None:
        """Delete all rows (intended for isolated test databases)."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM jobs")
                cur.execute("DELETE FROM raw_snapshots")
                cur.execute("DELETE FROM crawl_runs")

    def start_crawl_run(
        self,
        *,
        company_id: str,
        company_name: str | Sequence[str],
        career_url: str,
        started_at: Optional[str] = None,
    ) -> str:
        run_id = str(uuid.uuid4())
        ts = started_at or utc_now_iso()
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
        finished_at: Optional[str] = None,
    ) -> None:
        ts = finished_at or utc_now_iso()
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
                    """,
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
        observed_at: Optional[str] = None,
    ) -> None:
        """Update observation timestamp (and merge metadata lists if supplied) without altering content_updated_at."""
        ts = observed_at or utc_now_iso()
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
                                is_active = 1,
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
                        is_active = 1,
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
        fetched_at: Optional[str] = None,
    ) -> None:
        ts = fetched_at or utc_now_iso()
        norm_key = normalize_unique_key(unique_key)
        company_name_json = serialize_string_list(company_name)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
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
                    """,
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
        posted_at: Optional[str],
        crawl_run_id: Optional[str],
        target_job: Optional[str | Sequence[str]] = None,
        observed_at: Optional[str] = None,
    ) -> tuple[str, dict[str, Any]]:
        """Insert or update a job. Stores company_name and target_job as JSON lists."""
        ts = observed_at or utc_now_iso()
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
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s, %s, %s)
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
                            posted_at,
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
                            existing["posted_at"] != posted_at,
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
                                is_active = 1,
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
                                posted_at,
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
                                is_active = 1,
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
                        SET is_active = 0,
                            last_crawl_run_id = %s
                        WHERE company_id = %s AND is_active = 1
                        """,
                        (crawl_run_id, company_id),
                    )
                    return cur.rowcount

                placeholders = ",".join("%s" for _ in norm_keys)
                params: list[Any] = [crawl_run_id, company_id, *norm_keys]
                cur.execute(
                    f"""
                    UPDATE jobs
                    SET is_active = 0,
                        last_crawl_run_id = %s
                    WHERE company_id = %s
                      AND is_active = 1
                      AND unique_key NOT IN ({placeholders})
                    """,
                    params,
                )
                return cur.rowcount

    def list_jobs(
        self,
        *,
        company_id: Optional[str] = None,
        active_only: bool = True,
        discovered_after: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if company_id:
            clauses.append("company_id = %s")
            params.append(company_id)
        if active_only:
            clauses.append("is_active = 1")
        if discovered_after:
            clauses.append("first_seen_at > %s")
            params.append(discovered_after)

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
