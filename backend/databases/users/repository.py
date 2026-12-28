"""Database repository for JobPostingTracker's User database (PostgreSQL & MySQL, Unix timestamps)."""

from __future__ import annotations

import os
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from databases.db import DatabaseConfig, db_connection, execute_schema_file
from databases.jobs.repository import (
    migrate_timestamp_columns,
    normalize_string_list,
    serialize_string_list,
    to_unix_timestamp,
    utc_now_unix,
)


SCHEMA_PATH = Path(__file__).with_name("schema.sql")
POSTGRES_SCHEMA_PATH = Path(__file__).with_name("schema.postgres.sql")


class DuplicateUserError(ValueError):
    """Raised when attempting to create/update a user with an already-taken ID or email."""


class UserRepository:
    """PostgreSQL / MySQL persistence layer for users and digest delivery tracking."""

    def __init__(self, config: Optional[DatabaseConfig] = None) -> None:
        self.config = config or DatabaseConfig.from_env(
            database_env_var="MYSQL_USERS_DATABASE",
            postgres_database_env_var="POSTGRES_USERS_DATABASE",
            default_database="jobalerts_users",
        )
        if os.getenv("CRUD_SCHEMA_MANAGED") != "1" and os.getenv("SCHEMA_MANAGED") != "1":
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
                    execute_schema_file(cur, schema_file.with_name("v6.postgres.sql"))
                else:
                    self._migrate_columns(cur)

    def _migrate_columns(self, cur: Any) -> None:
        cur.execute(
            """
            SELECT COLUMN_NAME, IS_NULLABLE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users'
            """
        )
        cols = {row["COLUMN_NAME"]: row["IS_NULLABLE"] for row in cur.fetchall()}
        if "notification_turned_on" not in cols:
            cur.execute("ALTER TABLE users ADD COLUMN notification_turned_on BOOLEAN NULL")
        if cols.get("notification_turned_on") != "NO":
            cur.execute("UPDATE users SET notification_turned_on = is_active WHERE notification_turned_on IS NULL")
            cur.execute("ALTER TABLE users MODIFY notification_turned_on BOOLEAN NOT NULL DEFAULT TRUE")
        for column in ("target_titles", "locations", "target_employment_type"):
            if column not in cols:
                cur.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT NULL")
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
                if self.config.is_postgres:
                    cur.execute("DELETE FROM stream_write_receipts")
                cur.execute("DELETE FROM auth_google_logins")
                cur.execute("DELETE FROM auth_google_identities")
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
                        ) VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s, %s)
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
                            is_active = TRUE,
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
        where_sql = "WHERE is_active = TRUE" if active_only else ""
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
                        WHERE is_active = TRUE {cursor_filter}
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

    def _employment_types(self, values: Optional[Sequence[str]]) -> list[str] | str:
        # An empty list means no employment-type restriction.
        return normalize_string_list(values) if self.config.is_postgres else serialize_string_list(values)

    def create_user(
        self,
        *,
        email: str,
        display_name: Optional[str] = None,
        user_id: Optional[str] = None,
        timezone: str = "America/New_York",
        digest_hour: int = 10,
        new_subscriber_policy: str = "only_new",
        target_titles: Optional[Sequence[str]] = None,
        locations: Optional[Sequence[str]] = None,
        target_employment_type: Optional[Sequence[str]] = None,
        notification_turned_on: bool = True,
        connection: Any = None,
    ) -> dict[str, Any]:
        """Create a new user strictly; raises DuplicateUserError if ID or email exists."""
        clean_email = email.strip().lower()
        if new_subscriber_policy not in ("only_new", "include_existing"):
            raise ValueError("new_subscriber_policy must be 'only_new' or 'include_existing'")
        resolved_id = (user_id.strip() if user_id else None) or f"usr_{uuid.uuid4().hex[:12]}"
        ts = utc_now_unix()

        with (self._connect() if connection is None else nullcontext(connection)) as conn:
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
                        new_subscriber_policy, target_titles, locations, target_employment_type,
                        notification_turned_on, is_active, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, %s, %s)
                    """,
                    (
                        resolved_id,
                        clean_email,
                        display_name,
                        timezone,
                        digest_hour,
                        new_subscriber_policy,
                        serialize_string_list(target_titles),
                        serialize_string_list(locations),
                        self._employment_types(target_employment_type),
                        notification_turned_on,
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
        target_titles: Optional[Sequence[str]] = None,
        locations: Optional[Sequence[str]] = None,
        target_employment_type: Optional[Sequence[str]] = None,
        notification_turned_on: Optional[bool] = None,
        connection: Any = None,
    ) -> Optional[dict[str, Any]]:
        """Update an existing user; returns None if not found, DuplicateUserError if email collides."""
        ts = utc_now_unix()
        with (self._connect() if connection is None else nullcontext(connection)) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM users WHERE id = %s FOR UPDATE", (user_id,))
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
                        target_titles = %s,
                        locations = %s,
                        target_employment_type = %s,
                        notification_turned_on = %s,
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
                        serialize_string_list(target_titles) if target_titles is not None else existing["target_titles"],
                        serialize_string_list(locations) if locations is not None else existing["locations"],
                        self._employment_types(target_employment_type) if target_employment_type is not None
                        else existing["target_employment_type"],
                        notification_turned_on if notification_turned_on is not None
                        else existing["notification_turned_on"],
                        bool(is_active) if is_active is not None else bool(existing["is_active"]),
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
                cur.executemany(
                    """
                    INSERT INTO notification_digest_jobs (digest_id, company_id, job_unique_key)
                    VALUES (%s, %s, %s)
                    """,
                    [(digest_id, company_id, key) for company_id, key in dict.fromkeys(job_refs)],
                )
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                row = cur.fetchone()
                return True, self._attach_digest_jobs(cur, row)

    def remove_unsent_digest_jobs(self, digest_id: str, dropped: set[tuple[str, str]]) -> None:
        """Keep the retry snapshot aligned with the actual outgoing message."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM notification_digests WHERE id = %s FOR UPDATE", (digest_id,))
                row = cur.fetchone()
                if not row or row["status"] not in ("pending", "failed"):
                    raise RuntimeError("Digest is no longer retryable")
                cur.executemany(
                    """
                    DELETE FROM notification_digest_jobs
                    WHERE digest_id = %s AND company_id = %s AND job_unique_key = %s
                    """,
                    [(digest_id, company_id, key) for company_id, key in dropped],
                )

    def get_digest(self, digest_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                row = cur.fetchone()
                if row is None:
                    return None
                return self._attach_digest_jobs(cur, row)

    def reserve_smtp_delivery(self, digest_id: str) -> bool:
        """SMTP has no idempotency key. Block concurrent sends and blind retries."""
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE notification_digests SET status='ambiguous',
                   error_message='SMTP delivery started, awaiting confirmation'
                   WHERE id=%s AND status IN ('pending','failed')""", (digest_id,),
            )
            return cur.rowcount == 1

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
                    WHERE id = %s AND status <> 'sent'
                    """,
                    (provider_message_id, ts, digest_id),
                )
                transitioned = cur.rowcount == 1
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                row = cur.fetchone()
                if transitioned and row is not None:
                    cur.execute(
                        """
                        UPDATE users
                        SET last_notified_at = GREATEST(COALESCE(last_notified_at, 0), %s), updated_at = %s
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
                    WHERE id = %s AND status <> 'sent'
                    """,
                    (error_message[:2000], digest_id),
                )
                cur.execute("SELECT * FROM notification_digests WHERE id = %s", (digest_id,))
                row = cur.fetchone()
                return self._attach_digest_jobs(cur, row)

    def mark_digest_ambiguous(
        self,
        *,
        accepted_at: Optional[int] = None,
        digest_id: str,
        error_message: str,
        provider_message_id: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE notification_digests
                    SET status = 'ambiguous', sent_at = COALESCE(sent_at, %s),
                        provider_message_id = COALESCE(%s, provider_message_id),
                        error_message = %s
                    WHERE id = %s AND status <> 'sent'
                    """,
                    (accepted_at, provider_message_id, error_message[:2000], digest_id),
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
        item["notification_turned_on"] = bool(item["notification_turned_on"])
        item["target_employment_type"] = normalize_string_list(item.get("target_employment_type"))
        item["target_titles"] = normalize_string_list(item.get("target_titles"))
        item["locations"] = normalize_string_list(item.get("locations"))
        return item
