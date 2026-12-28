"""Database queue audit & trigger repository (PostgreSQL & MySQL, Unix timestamps)."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Literal, Optional

from databases.db import DatabaseConfig, db_connection, execute_schema_file
from databases.jobs.repository import (
    migrate_timestamp_columns,
    to_unix_timestamp,
    utc_now_unix,
)


SCHEMA_PATH = Path(__file__).with_name("schema.sql")
POSTGRES_SCHEMA_PATH = Path(__file__).with_name("schema.postgres.sql")
POSTGRES_V6_SCHEMA_PATH = Path(__file__).with_name("v6.postgres.sql")
QueueName = Literal["crawl", "crawl_browser", "notification"]
TriggerType = Literal["crawl", "digest", "recovery"]


def _resolve_unix(now: Optional[int | datetime] = None) -> int:
    if now is None:
        return utc_now_unix()
    ts = to_unix_timestamp(now)
    return ts if ts is not None else utc_now_unix()


class QueueRepository:
    """Tracks schedule triggers and Cloud Tasks execution/dead-letter audit records."""

    def __init__(self, config: Optional[DatabaseConfig] = None) -> None:
        self.config = config or DatabaseConfig.from_env(
            database_env_var="MYSQL_QUEUES_DATABASE",
            postgres_database_env_var="POSTGRES_QUEUES_DATABASE",
            default_database="jobalerts_queues",
        )
        if os.getenv("SCHEMA_MANAGED") != "1" and os.getenv("CRUD_SCHEMA_MANAGED") != "1":
            self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        with db_connection(self.config) as conn:
            yield conn

    def _init_schema(self) -> None:
        schema_file = POSTGRES_SCHEMA_PATH if self.config.is_postgres else SCHEMA_PATH
        with self._connect() as conn:
            with conn.cursor() as cur:
                execute_schema_file(cur, schema_file)
                if self.config.is_postgres:
                    execute_schema_file(cur, POSTGRES_V6_SCHEMA_PATH)
                else:
                    for tbl in ("crawl_tasks", "notification_tasks"):
                        migrate_timestamp_columns(
                            cur,
                            tbl,
                            "id",
                            {
                                "available_at": False,
                                "lease_until": True,
                                "created_at": False,
                                "updated_at": False,
                                "completed_at": True,
                            },
                        )
                    migrate_timestamp_columns(
                        cur, "schedule_triggers", "trigger_key", {"triggered_at": False}
                    )

    def reset_tables(self) -> None:
        """Delete all rows (intended for isolated test databases)."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM crawl_tasks")
                cur.execute("DELETE FROM notification_tasks")
                cur.execute("DELETE FROM schedule_triggers")

    # --- Schedule trigger idempotency ---

    def has_trigger(self, trigger_key: str) -> bool:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM schedule_triggers WHERE trigger_key = %s",
                    (trigger_key,),
                )
                return cur.fetchone() is not None

    def get_trigger(self, trigger_key: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM schedule_triggers WHERE trigger_key = %s",
                    (trigger_key,),
                )
                row = cur.fetchone()
        return dict(row) if row else None

    def begin_trigger_slot(
        self,
        *,
        trigger_key: str,
        trigger_type: TriggerType,
        schedule_date: str,
        timezone_name: str,
        scheduled_for_unix: Optional[int] = None,
        now: Optional[int | datetime] = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Persist a scheduled slot BEFORE dispatching tasks so retries can resume missing work."""
        ts = _resolve_unix(now)
        sched_ts = scheduled_for_unix if scheduled_for_unix is not None else ts
        with self._connect() as conn:
            with conn.cursor() as cur:
                if self.config.is_postgres:
                    cur.execute(
                        """
                        INSERT INTO schedule_triggers (
                            trigger_key, trigger_type, schedule_date, timezone,
                            enqueued_count, triggered_at, status, scheduled_for_unix,
                            last_cursor, total_considered, completed_at, updated_at
                        ) VALUES (%s, %s, %s, %s, 0, %s, 'in_progress', %s, NULL, 0, NULL, %s)
                        ON CONFLICT (trigger_key) DO NOTHING
                        """,
                        (trigger_key, trigger_type, schedule_date, timezone_name, ts, sched_ts, ts),
                    )
                else:
                    cur.execute(
                        """
                        INSERT IGNORE INTO schedule_triggers (
                            trigger_key, trigger_type, schedule_date, timezone,
                            enqueued_count, triggered_at
                        ) VALUES (%s, %s, %s, %s, 0, %s)
                        """,
                        (trigger_key, trigger_type, schedule_date, timezone_name, ts),
                    )
                created = cur.rowcount > 0
                cur.execute("SELECT * FROM schedule_triggers WHERE trigger_key = %s", (trigger_key,))
                row = dict(cur.fetchone())
        if not self.config.is_postgres and "status" not in row:
            row["status"] = "in_progress" if created else "completed"
            row.setdefault("last_cursor", None)
            row.setdefault("total_considered", 0)
        return created, row

    def update_trigger_progress(
        self,
        trigger_key: str,
        *,
        last_cursor: Optional[str],
        enqueued_delta: int,
        total_considered: int,
        now: Optional[int | datetime] = None,
    ) -> None:
        """Persist paged dispatch progress after each completed page."""
        ts = _resolve_unix(now)
        with self._connect() as conn:
            with conn.cursor() as cur:
                if self.config.is_postgres:
                    cur.execute(
                        """
                        UPDATE schedule_triggers
                        SET last_cursor = %s,
                            enqueued_count = enqueued_count + %s,
                            total_considered = GREATEST(total_considered, %s),
                            updated_at = %s
                        WHERE trigger_key = %s AND status <> 'completed'
                        """,
                        (last_cursor, max(0, int(enqueued_delta)), int(total_considered), ts, trigger_key),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE schedule_triggers
                        SET enqueued_count = enqueued_count + %s
                        WHERE trigger_key = %s
                        """,
                        (max(0, int(enqueued_delta)), trigger_key),
                    )

    def complete_trigger_slot(
        self,
        trigger_key: str,
        *,
        total_considered: int,
        enqueued_delta: int = 0,
        last_cursor: Optional[str] = None,
        now: Optional[int | datetime] = None,
    ) -> Optional[dict[str, Any]]:
        """Mark a persisted dispatch slot completed after all pages are durable."""
        ts = _resolve_unix(now)
        with self._connect() as conn:
            with conn.cursor() as cur:
                if self.config.is_postgres:
                    cur.execute(
                        """
                        UPDATE schedule_triggers
                        SET status = 'completed',
                            enqueued_count = enqueued_count + %s,
                            total_considered = GREATEST(total_considered, %s),
                            last_cursor = COALESCE(%s, last_cursor),
                            completed_at = COALESCE(completed_at, %s),
                            updated_at = %s
                        WHERE trigger_key = %s
                        """,
                        (
                            max(0, int(enqueued_delta)),
                            int(total_considered),
                            last_cursor,
                            ts,
                            ts,
                            trigger_key,
                        ),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE schedule_triggers
                        SET enqueued_count = enqueued_count + %s
                        WHERE trigger_key = %s
                        """,
                        (max(0, int(enqueued_delta)), trigger_key),
                    )
                cur.execute("SELECT * FROM schedule_triggers WHERE trigger_key = %s", (trigger_key,))
                row = cur.fetchone()
        return dict(row) if row else None

    def list_incomplete_triggers(
        self,
        *,
        older_than_seconds: int = 300,
        now: Optional[int | datetime] = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List in-progress crawl/digest slots older than cutoff for pending-work recovery."""
        if not self.config.is_postgres:
            return []
        cutoff = _resolve_unix(now) - max(0, int(older_than_seconds))
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM schedule_triggers
                    WHERE status = 'in_progress'
                      AND trigger_type IN ('crawl', 'digest')
                      AND COALESCE(updated_at, triggered_at) <= %s
                    ORDER BY triggered_at ASC
                    LIMIT %s
                    """,
                    (cutoff, limit),
                )
                return [dict(r) for r in cur.fetchall()]

    def record_trigger(
        self,
        *,
        trigger_key: str,
        trigger_type: TriggerType,
        schedule_date: str,
        timezone_name: str,
        enqueued_count: int,
        now: Optional[int | datetime] = None,
    ) -> bool:
        ts = _resolve_unix(now)
        with self._connect() as conn:
            with conn.cursor() as cur:
                if self.config.is_postgres:
                    sql = """
                    INSERT INTO schedule_triggers (
                        trigger_key, trigger_type, schedule_date, timezone,
                        enqueued_count, triggered_at
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (trigger_key) DO NOTHING
                    """
                else:
                    sql = """
                    INSERT IGNORE INTO schedule_triggers (
                        trigger_key, trigger_type, schedule_date, timezone,
                        enqueued_count, triggered_at
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    """
                cur.execute(
                    sql,
                    (trigger_key, trigger_type, schedule_date, timezone_name, enqueued_count, ts),
                )
                return cur.rowcount > 0

    def list_triggers(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM schedule_triggers ORDER BY triggered_at DESC LIMIT %s",
                    (limit,),
                )
                return list(cur.fetchall())

    # --- Enqueue (idempotent by stable task_key) ---

    def enqueue_crawl_task(
        self,
        *,
        company_id: str,
        schedule_date: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
        task_key: Optional[str] = None,
        now: Optional[int | datetime] = None,
    ) -> tuple[bool, dict[str, Any]]:
        resolved_key = task_key or f"crawl:{company_id}:{schedule_date}"
        ts = _resolve_unix(now)
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)

        with self._connect() as conn:
            with conn.cursor() as cur:
                if self.config.is_postgres:
                    sql = """
                    INSERT INTO crawl_tasks (
                        task_key, company_id, schedule_date, payload_json,
                        status, attempts, max_attempts, available_at,
                        created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, 'pending', 0, %s, %s, %s, %s)
                    ON CONFLICT (task_key) DO NOTHING
                    """
                else:
                    sql = """
                    INSERT IGNORE INTO crawl_tasks (
                        task_key, company_id, schedule_date, payload_json,
                        status, attempts, max_attempts, available_at,
                        created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, 'pending', 0, %s, %s, %s, %s)
                    """
                cur.execute(
                    sql,
                    (
                        resolved_key,
                        company_id,
                        schedule_date,
                        payload_json,
                        max_attempts,
                        ts,
                        ts,
                        ts,
                    ),
                )
                created = cur.rowcount > 0
                cur.execute("SELECT * FROM crawl_tasks WHERE task_key = %s", (resolved_key,))
                row = cur.fetchone()
        return created, self._deserialize_task(row)

    def enqueue_notification_task(
        self,
        *,
        user_id: str,
        digest_key: str,
        digest_id: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
        task_key: Optional[str] = None,
        now: Optional[int | datetime] = None,
    ) -> tuple[bool, dict[str, Any]]:
        resolved_key = task_key or f"notify:{user_id}:{digest_key}"
        ts = _resolve_unix(now)
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)

        with self._connect() as conn:
            with conn.cursor() as cur:
                if self.config.is_postgres:
                    sql = """
                    INSERT INTO notification_tasks (
                        task_key, user_id, digest_key, digest_id, payload_json,
                        status, attempts, max_attempts, available_at,
                        created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, 'pending', 0, %s, %s, %s, %s)
                    ON CONFLICT (task_key) DO NOTHING
                    """
                else:
                    sql = """
                    INSERT IGNORE INTO notification_tasks (
                        task_key, user_id, digest_key, digest_id, payload_json,
                        status, attempts, max_attempts, available_at,
                        created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, 'pending', 0, %s, %s, %s, %s)
                    """
                cur.execute(
                    sql,
                    (
                        resolved_key,
                        user_id,
                        digest_key,
                        digest_id,
                        payload_json,
                        max_attempts,
                        ts,
                        ts,
                        ts,
                    ),
                )
                created = cur.rowcount > 0
                cur.execute(
                    "SELECT * FROM notification_tasks WHERE task_key = %s", (resolved_key,)
                )
                row = cur.fetchone()
        return created, self._deserialize_task(row)

    def claim_next_task(
        self,
        queue: QueueName,
        *,
        worker_id: str,
        lease_seconds: int = 300,
        now: Optional[int | datetime] = None,
    ) -> Optional[dict[str, Any]]:
        table = self._table(queue)
        now_ts = _resolve_unix(now)
        lease_ts = now_ts + lease_seconds

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {table}
                    SET status = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'pending' END,
                        worker_id = NULL,
                        lease_until = NULL,
                        last_error = COALESCE(last_error, 'Worker lease expired before completion'),
                        updated_at = %s
                    WHERE status = 'processing'
                      AND lease_until IS NOT NULL
                      AND lease_until <= %s
                    """,
                    (now_ts, now_ts),
                )
                cur.execute(
                    f"""
                    SELECT * FROM {table}
                    WHERE status = 'pending' AND available_at <= %s
                    ORDER BY available_at ASC, id ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                    """,
                    (now_ts,),
                )
                row = cur.fetchone()
                if row is None:
                    return None

                cur.execute(
                    f"""
                    UPDATE {table}
                    SET status = 'processing',
                        attempts = attempts + 1,
                        worker_id = %s,
                        lease_until = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (worker_id, lease_ts, now_ts, row["id"]),
                )
                cur.execute(f"SELECT * FROM {table} WHERE id = %s", (row["id"],))
                claimed = cur.fetchone()
        return self._deserialize_task(claimed)

    def complete_crawl_task(
        self,
        task_id: int,
        *,
        crawl_run_id: Optional[str],
        crawl_status: str,
        now: Optional[int | datetime] = None,
    ) -> dict[str, Any]:
        ts = _resolve_unix(now)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE crawl_tasks
                    SET status = 'completed',
                        crawl_run_id = %s,
                        crawl_status = %s,
                        lease_until = NULL,
                        last_error = NULL,
                        updated_at = %s,
                        completed_at = %s
                    WHERE id = %s
                    """,
                    (crawl_run_id, crawl_status, ts, ts, task_id),
                )
                cur.execute("SELECT * FROM crawl_tasks WHERE id = %s", (task_id,))
                row = cur.fetchone()
        return self._deserialize_task(row)

    def complete_notification_task(
        self,
        task_id: int,
        *,
        delivery_status: str,
        now: Optional[int | datetime] = None,
    ) -> dict[str, Any]:
        ts = _resolve_unix(now)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE notification_tasks
                    SET status = 'completed',
                        delivery_status = %s,
                        lease_until = NULL,
                        last_error = NULL,
                        updated_at = %s,
                        completed_at = %s
                    WHERE id = %s
                    """,
                    (delivery_status, ts, ts, task_id),
                )
                cur.execute("SELECT * FROM notification_tasks WHERE id = %s", (task_id,))
                row = cur.fetchone()
        return self._deserialize_task(row)

    def fail_task(
        self,
        queue: QueueName,
        task_id: int,
        *,
        error_message: str,
        retryable: bool = True,
        base_backoff_seconds: int = 30,
        crawl_run_id: Optional[str] = None,
        crawl_status: Optional[str] = None,
        delivery_status: Optional[str] = None,
        now: Optional[int | datetime] = None,
    ) -> dict[str, Any]:
        table = self._table(queue)
        now_ts = _resolve_unix(now)

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {table} WHERE id = %s", (task_id,))
                row = cur.fetchone()
                if row is None:
                    raise ValueError(f"Task not found in {queue}: {task_id}")

                can_retry = retryable and int(row["attempts"]) < int(row["max_attempts"])
                if can_retry:
                    delay = base_backoff_seconds * (2 ** max(int(row["attempts"]) - 1, 0))
                    next_status = "pending"
                    next_available = now_ts + delay
                else:
                    next_status = "failed"
                    next_available = row["available_at"]

                if queue == "crawl":
                    cur.execute(
                        """
                        UPDATE crawl_tasks
                        SET status = %s,
                            available_at = %s,
                            lease_until = NULL,
                            worker_id = NULL,
                            crawl_run_id = COALESCE(%s, crawl_run_id),
                            crawl_status = COALESCE(%s, crawl_status),
                            last_error = %s,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (
                            next_status,
                            next_available,
                            crawl_run_id,
                            crawl_status,
                            error_message[:2000],
                            now_ts,
                            task_id,
                        ),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE notification_tasks
                        SET status = %s,
                            available_at = %s,
                            lease_until = NULL,
                            worker_id = NULL,
                            delivery_status = COALESCE(%s, delivery_status),
                            last_error = %s,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (
                            next_status,
                            next_available,
                            delivery_status,
                            error_message[:2000],
                            now_ts,
                            task_id,
                        ),
                    )
                cur.execute(f"SELECT * FROM {table} WHERE id = %s", (task_id,))
                updated = cur.fetchone()
        return self._deserialize_task(updated)

    def requeue_failed_task(
        self,
        queue: QueueName,
        task_id: int,
        *,
        extra_attempts: int = 1,
        now: Optional[int | datetime] = None,
    ) -> Optional[dict[str, Any]]:
        table = self._table(queue)
        now_ts = _resolve_unix(now)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {table} WHERE id = %s", (task_id,))
                row = cur.fetchone()
                if row is None:
                    return None
                new_max = max(int(row["max_attempts"]), int(row["attempts"]) + extra_attempts)
                cur.execute(
                    f"""
                    UPDATE {table}
                    SET status = 'pending',
                        max_attempts = %s,
                        available_at = %s,
                        lease_until = NULL,
                        worker_id = NULL,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (new_max, now_ts, now_ts, task_id),
                )
                cur.execute(f"SELECT * FROM {table} WHERE id = %s", (task_id,))
                updated = cur.fetchone()
        return self._deserialize_task(updated)

    def get_task(self, queue: QueueName, task_id: int) -> Optional[dict[str, Any]]:
        table = self._table(queue)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {table} WHERE id = %s", (task_id,))
                row = cur.fetchone()
        return self._deserialize_task(row) if row else None

    def get_task_by_key(self, queue: QueueName, task_key: str) -> Optional[dict[str, Any]]:
        table = self._table(queue)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {table} WHERE task_key = %s", (task_key,))
                row = cur.fetchone()
        return self._deserialize_task(row) if row else None

    def list_tasks(
        self,
        queue: QueueName,
        *,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        table = self._table(queue)
        with self._connect() as conn:
            with conn.cursor() as cur:
                if status:
                    cur.execute(
                        f"SELECT * FROM {table} WHERE status = %s ORDER BY id DESC LIMIT %s",
                        (status, limit),
                    )
                else:
                    cur.execute(
                        f"SELECT * FROM {table} ORDER BY id DESC LIMIT %s",
                        (limit,),
                    )
                rows = cur.fetchall()
        return [self._deserialize_task(r) for r in rows]

    def queue_stats(self, queue: QueueName) -> dict[str, int]:
        table = self._table(queue)
        counts = {"pending": 0, "processing": 0, "completed": 0, "failed": 0}
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT status, COUNT(*) AS cnt FROM {table} GROUP BY status")
                for row in cur.fetchall():
                    counts[row["status"]] = int(row["cnt"])
        return counts

    @staticmethod
    def _table(queue: QueueName) -> str:
        if queue in ("crawl", "crawl_browser"):
            return "crawl_tasks"
        if queue == "notification":
            return "notification_tasks"
        raise ValueError(f"Unknown queue: {queue}")

    @staticmethod
    def _deserialize_task(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.pop("payload_json", "{}") or "{}")
        except json.JSONDecodeError:
            item["payload"] = {}
        return item
