"""MySQL-backed durable independent Crawl and Notification queues (V2 Step 5).

Uses InnoDB transactions + `SELECT ... FOR UPDATE SKIP LOCKED` for safe concurrent
workers, lease-expiry recovery on worker restarts, stable `task_key` deduplication,
bounded retries with exponential backoff, and dead-letter (`failed`) inspection/requeue.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal, Optional

import pymysql
from pymysql.cursors import DictCursor

from databases.jobs.repository import MySQLConfig


SCHEMA_PATH = Path(__file__).with_name("schema.sql")
QueueName = Literal["crawl", "notification"]


def _utc_now(now: Optional[datetime] = None) -> datetime:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


class QueueRepository:
    """Manages independent crawl_tasks and notification_tasks queues plus schedule triggers."""

    def __init__(self, config: Optional[MySQLConfig] = None) -> None:
        self.config = config or MySQLConfig.from_env(
            database_env_var="MYSQL_QUEUES_DATABASE",
            default_database="jobalerts_queues",
        )
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[pymysql.connections.Connection]:
        conn = pymysql.connect(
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

    def record_trigger(
        self,
        *,
        trigger_key: str,
        trigger_type: Literal["crawl", "digest"],
        schedule_date: str,
        timezone_name: str,
        enqueued_count: int,
        now: Optional[datetime] = None,
    ) -> bool:
        ts = _iso(_utc_now(now))
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT IGNORE INTO schedule_triggers (
                        trigger_key, trigger_type, schedule_date, timezone,
                        enqueued_count, triggered_at
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    """,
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
        now: Optional[datetime] = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Enqueue one crawl task for a company; returns (created_new, task)."""
        resolved_key = task_key or f"crawl:{company_id}:{schedule_date}"
        ts = _iso(_utc_now(now))
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT IGNORE INTO crawl_tasks (
                        task_key, company_id, schedule_date, payload_json,
                        status, attempts, max_attempts, available_at,
                        created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, 'pending', 0, %s, %s, %s, %s)
                    """,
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
        now: Optional[datetime] = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Enqueue one notification task for a user digest; returns (created_new, task)."""
        resolved_key = task_key or f"notify:{user_id}:{digest_key}"
        ts = _iso(_utc_now(now))
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT IGNORE INTO notification_tasks (
                        task_key, user_id, digest_key, digest_id, payload_json,
                        status, attempts, max_attempts, available_at,
                        created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, 'pending', 0, %s, %s, %s, %s)
                    """,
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

    # --- Claim & Lease Recovery (supports worker restarts) ---

    def claim_next_task(
        self,
        queue: QueueName,
        *,
        worker_id: str,
        lease_seconds: int = 300,
        now: Optional[datetime] = None,
    ) -> Optional[dict[str, Any]]:
        """Atomically claim the next ready task (or reclaim an expired processing lease)."""
        table = self._table(queue)
        now_dt = _utc_now(now)
        now_iso = _iso(now_dt)
        lease_iso = _iso(now_dt + timedelta(seconds=lease_seconds))

        with self._connect() as conn:
            with conn.cursor() as cur:
                # 1. Reclaim expired leases from crashed/restarted workers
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
                    (now_iso, now_iso),
                )

                # 2. Claim oldest ready pending task without blocking sibling workers
                cur.execute(
                    f"""
                    SELECT * FROM {table}
                    WHERE status = 'pending' AND available_at <= %s
                    ORDER BY available_at ASC, id ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                    """,
                    (now_iso,),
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
                    (worker_id, lease_iso, now_iso, row["id"]),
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
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        ts = _iso(_utc_now(now))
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
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        ts = _iso(_utc_now(now))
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
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Record a task failure; re-enqueue with exponential backoff if attempts < max_attempts, else dead-letter."""
        table = self._table(queue)
        now_dt = _utc_now(now)
        now_iso = _iso(now_dt)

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
                    next_available = _iso(now_dt + timedelta(seconds=delay))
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
                            now_iso,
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
                            now_iso,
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
        now: Optional[datetime] = None,
    ) -> Optional[dict[str, Any]]:
        """Manually move a dead-letter ('failed') task back to pending."""
        table = self._table(queue)
        now_iso = _iso(_utc_now(now))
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
                    (new_max, now_iso, now_iso, task_id),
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
        if queue == "crawl":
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
