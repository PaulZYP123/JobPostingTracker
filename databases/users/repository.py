"""MySQL repository for JobPostingTracker's User database (Unix epoch timestamps)."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

import pymysql
from pymysql.cursors import DictCursor

from databases.jobs.repository import (
    MySQLConfig,
    migrate_timestamp_columns,
    to_unix_timestamp,
    utc_now_unix,
)


SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class DuplicateUserError(ValueError):
    """Raised when attempting to create/update a user with an already-taken ID or email."""


class UserRepository:
    """MySQL persistence layer for users and digest delivery tracking."""

    def __init__(self, config: Optional[MySQLConfig] = None) -> None:
        self.config = config or MySQLConfig.from_env(
            database_env_var="MYSQL_USERS_DATABASE",
            default_database="jobalerts_users",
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
                self._migrate_columns(cur)

    def _migrate_columns(self, cur: Any) -> None:
        cur.execute(
            """
            SELECT COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users'
            """
        )
        cols = {row["COLUMN_NAME"] for row in cur.fetchall()}
        if "last_notified_at" not in cols:
            cur.execute("ALTER TABLE users ADD COLUMN last_notified_at BIGINT NULL AFTER is_active")

        migrate_timestamp_columns(
            cur,
            "users",
            "id",
            {"last_notified_at": True, "created_at": False, "updated_at": False},
        )
        migrate_timestamp_columns(
            cur,
            "notification_digests",
            "id",
            {"created_at": False, "sent_at": True},
        )
        # Backfill last_notified_at from any already-sent digests
        cur.execute(
            """
            UPDATE users u
            JOIN (
                SELECT user_id, MAX(sent_at) AS max_sent
                FROM notification_digests
                WHERE status = 'sent' AND sent_at IS NOT NULL
                GROUP BY user_id
            ) d ON d.user_id = u.id
            SET u.last_notified_at = d.max_sent
            WHERE u.last_notified_at IS NULL
            """
        )

    def reset_tables(self) -> None:
        """Delete all rows (intended for isolated test databases)."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM notification_digest_jobs")
                cur.execute("DELETE FROM notification_digests")
                cur.execute("DELETE FROM users")

    def upsert_user(
        self,
        *,
        email: str,
        display_name: Optional[str] = None,
        user_id: Optional[str] = None,
        timezone: str = "America/New_York",
        digest_hour: int = 10,
        new_subscriber_policy: str = "only_new",
    ) -> dict[str, Any]:
        """Create or update a user with a stable identifier."""
        clean_email = email.strip().lower()
        if new_subscriber_policy not in ("only_new", "include_existing"):
            raise ValueError("new_subscriber_policy must be 'only_new' or 'include_existing'")
        ts = utc_now_unix()

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM users WHERE email = %s", (clean_email,))
                existing = cur.fetchone()
                if existing is None:
                    resolved_id = user_id or f"usr_{uuid.uuid4().hex[:12]}"
                    cur.execute(
                        """
                        INSERT INTO users (
                            id, email, display_name, timezone, digest_hour,
                            new_subscriber_policy, is_active, created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s)
                        """,
                        (
                            resolved_id,
                            clean_email,
                            display_name,
                            timezone,
                            digest_hour,
                            new_subscriber_policy,
                            ts,
                            ts,
                        ),
                    )
                else:
                    resolved_id = existing["id"]
                    cur.execute(
                        """
                        UPDATE users
                        SET display_name = COALESCE(%s, display_name),
                            timezone = %s,
                            digest_hour = %s,
                            new_subscriber_policy = %s,
                            is_active = 1,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (
                            display_name,
                            timezone,
                            digest_hour,
                            new_subscriber_policy,
                            ts,
                            resolved_id,
                        ),
                    )
                cur.execute("SELECT * FROM users WHERE id = %s", (resolved_id,))
                row = cur.fetchone()
        return self._deserialize_user(row)

    def get_user(self, user_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
                row = cur.fetchone()
        return self._deserialize_user(row) if row else None

    def get_user_by_email(self, email: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM users WHERE email = %s", (email.strip().lower(),))
                row = cur.fetchone()
        return self._deserialize_user(row) if row else None

    def list_users(self, *, active_only: bool = True, limit: int = 100) -> list[dict[str, Any]]:
        where_sql = "WHERE is_active = 1" if active_only else ""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM users {where_sql} ORDER BY created_at ASC LIMIT %s",
                    (limit,),
                )
                rows = cur.fetchall()
        return [self._deserialize_user(r) for r in rows]

    def iter_active_users(self) -> Iterator[dict[str, Any]]:
        """Yield active users in bounded pages ordered by primary key."""
        page_size = 100
        last_id: Optional[str] = None
        while True:
            cursor_filter = "AND id > %s" if last_id is not None else ""
            params = (last_id, page_size) if last_id is not None else (page_size,)
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT * FROM users
                        WHERE is_active = 1 {cursor_filter}
                        ORDER BY id ASC LIMIT %s
                        """,
                        params,
                    )
                    rows = cur.fetchall()

            for row in rows:
                yield self._deserialize_user(row)
            if len(rows) < page_size:
                return
            last_id = rows[-1]["id"]

    def create_user(
        self,
        *,
        email: str,
        display_name: Optional[str] = None,
        user_id: Optional[str] = None,
        timezone: str = "America/New_York",
        digest_hour: int = 10,
        new_subscriber_policy: str = "only_new",
    ) -> dict[str, Any]:
        """Create a new user strictly; raises DuplicateUserError if ID or email exists."""
        clean_email = email.strip().lower()
        if new_subscriber_policy not in ("only_new", "include_existing"):
            raise ValueError("new_subscriber_policy must be 'only_new' or 'include_existing'")
        resolved_id = (user_id.strip() if user_id else None) or f"usr_{uuid.uuid4().hex[:12]}"
        ts = utc_now_unix()

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, email FROM users WHERE id = %s OR email = %s",
                    (resolved_id, clean_email),
                )
                conflict = cur.fetchone()
                if conflict is not None:
                    if conflict["id"] == resolved_id:
                        raise DuplicateUserError(f"User ID already exists: {resolved_id}")
                    raise DuplicateUserError(f"User email already exists: {clean_email}")

                cur.execute(
                    """
                    INSERT INTO users (
                        id, email, display_name, timezone, digest_hour,
                        new_subscriber_policy, is_active, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s)
                    """,
                    (
                        resolved_id,
                        clean_email,
                        display_name,
                        timezone,
                        digest_hour,
                        new_subscriber_policy,
                        ts,
                        ts,
                    ),
                )
                cur.execute("SELECT * FROM users WHERE id = %s", (resolved_id,))
                row = cur.fetchone()
        return self._deserialize_user(row)

    def update_user(
        self,
        user_id: str,
        *,
        email: Optional[str] = None,
        display_name: Optional[str] = None,
        timezone: Optional[str] = None,
        digest_hour: Optional[int] = None,
        new_subscriber_policy: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        """Update an existing user; returns None if not found, DuplicateUserError if email collides."""
        ts = utc_now_unix()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
                existing = cur.fetchone()
                if existing is None:
                    return None

                new_email = email.strip().lower() if email is not None else existing["email"]
                if new_email != existing["email"]:
                    cur.execute(
                        "SELECT id FROM users WHERE email = %s AND id <> %s",
                        (new_email, user_id),
                    )
                    if cur.fetchone() is not None:
                        raise DuplicateUserError(f"User email already exists: {new_email}")

                new_policy = (
                    new_subscriber_policy
                    if new_subscriber_policy is not None
                    else existing["new_subscriber_policy"]
                )
                if new_policy not in ("only_new", "include_existing"):
                    raise ValueError("new_subscriber_policy must be 'only_new' or 'include_existing'")

                cur.execute(
                    """
                    UPDATE users
                    SET email = %s,
                        display_name = %s,
                        timezone = %s,
                        digest_hour = %s,
                        new_subscriber_policy = %s,
                        is_active = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        new_email,
                        display_name if display_name is not None else existing["display_name"],
                        timezone if timezone is not None else existing["timezone"],
                        digest_hour if digest_hour is not None else existing["digest_hour"],
                        new_policy,
                        (1 if is_active else 0) if is_active is not None else existing["is_active"],
                        ts,
                        user_id,
                    ),
                )
                cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
                row = cur.fetchone()
        return self._deserialize_user(row)

    def delete_user(self, user_id: str) -> bool:
        """Delete a user (and cascade their digest rows). Returns True if deleted."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
                return cur.rowcount > 0

    # --- Step 3: Notification digest & delivery tracking ---

    def list_delivered_job_keys(self, user_id: str) -> set[tuple[str, str]]:
        """Return (company_id, job_unique_key) already sent or in ambiguous state for a user."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT dj.company_id, dj.job_unique_key
                    FROM notification_digest_jobs dj
                    JOIN notification_digests d ON d.id = dj.digest_id
                    WHERE d.user_id = %s
                      AND d.status IN ('sent', 'ambiguous')
                    """,
                    (user_id,),
                )
                rows = cur.fetchall()
        return {(row["company_id"], row["job_unique_key"]) for row in rows}

    def create_or_get_digest(
        self,
        *,
        digest_id: str,
        user_id: str,
        scheduled_for: str,
        job_refs: Sequence[tuple[str, str]],
        created_at: Optional[int | str | datetime] = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Persist a pending digest and its included jobs before sending."""
        ts = to_unix_timestamp(created_at) if created_at is not None else utc_now_unix()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                existing = cur.fetchone()
                if existing is not None:
                    return False, self._attach_digest_jobs(cur, existing)

                cur.execute(
                    """
                    INSERT INTO notification_digests (
                        id, user_id, scheduled_for, status, created_at
                    ) VALUES (%s, %s, %s, 'pending', %s)
                    """,
                    (digest_id, user_id, scheduled_for, ts),
                )
                for company_id, job_unique_key in job_refs:
                    cur.execute(
                        """
                        INSERT IGNORE INTO notification_digest_jobs (
                            digest_id, company_id, job_unique_key
                        ) VALUES (%s, %s, %s)
                        """,
                        (digest_id, company_id, job_unique_key),
                    )
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                row = cur.fetchone()
                return True, self._attach_digest_jobs(cur, row)

    def get_digest(self, digest_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                row = cur.fetchone()
                if row is None:
                    return None
                return self._attach_digest_jobs(cur, row)

    def mark_digest_sent(
        self,
        *,
        digest_id: str,
        provider_message_id: Optional[str] = None,
        sent_at: Optional[int | str | datetime] = None,
    ) -> dict[str, Any]:
        ts = to_unix_timestamp(sent_at) if sent_at is not None else utc_now_unix()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE notification_digests
                    SET status = 'sent',
                        provider_message_id = COALESCE(%s, provider_message_id),
                        error_message = NULL,
                        sent_at = %s
                    WHERE id = %s
                    """,
                    (provider_message_id, ts, digest_id),
                )
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                row = cur.fetchone()
                if row is not None:
                    cur.execute(
                        """
                        UPDATE users
                        SET last_notified_at = %s, updated_at = %s
                        WHERE id = %s
                        """,
                        (ts, ts, row["user_id"]),
                    )
                return self._attach_digest_jobs(cur, row)

    def mark_digest_failed(
        self,
        *,
        digest_id: str,
        error_message: str,
    ) -> dict[str, Any]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE notification_digests
                    SET status = 'failed',
                        error_message = %s
                    WHERE id = %s
                    """,
                    (error_message[:2000], digest_id),
                )
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                row = cur.fetchone()
                return self._attach_digest_jobs(cur, row)

    def mark_digest_ambiguous(
        self,
        *,
        digest_id: str,
        error_message: str,
        provider_message_id: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE notification_digests
                    SET status = 'ambiguous',
                        provider_message_id = COALESCE(%s, provider_message_id),
                        error_message = %s
                    WHERE id = %s
                    """,
                    (provider_message_id, error_message[:2000], digest_id),
                )
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                row = cur.fetchone()
                return self._attach_digest_jobs(cur, row)

    def list_digests(
        self,
        *,
        user_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id:
            clauses.append("user_id = %s")
            params.append(user_id)
        if status:
            clauses.append("status = %s")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT * FROM notification_digests
                    {where_sql}
                    ORDER BY created_at DESC, id DESC
                    LIMIT %s
                    """,
                    params,
                )
                rows = cur.fetchall()
                return [self._attach_digest_jobs(cur, r) for r in rows]

    @staticmethod
    def _attach_digest_jobs(cur: Any, digest_row: dict[str, Any]) -> dict[str, Any]:
        item = dict(digest_row)
        cur.execute(
            """
            SELECT company_id, job_unique_key
            FROM notification_digest_jobs
            WHERE digest_id = %s
            ORDER BY company_id ASC, job_unique_key ASC
            """,
            (item["id"],),
        )
        item["included_jobs"] = [dict(r) for r in cur.fetchall()]
        return item

    @staticmethod
    def _deserialize_user(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        item["is_active"] = bool(item["is_active"])
        return item
