"""MySQL repository for JobPostingTracker's Subscription database (Unix epoch timestamps)."""

from __future__ import annotations

import json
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
    normalize_string_list,
    serialize_string_list,
    to_unix_timestamp,
    utc_now_unix,
)


SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class DuplicateCompanyError(ValueError):
    """Raised when attempting to create a company with an existing company_id."""


class DuplicateSubscriptionError(ValueError):
    """Raised when attempting to create a duplicate (user_id, company_id) subscription."""


class SubscriptionRepository:
    """MySQL persistence layer for company sources and user-to-company subscriptions."""

    def __init__(self, config: Optional[MySQLConfig] = None) -> None:
        self.config = config or MySQLConfig.from_env(
            database_env_var="MYSQL_SUBSCRIPTIONS_DATABASE",
            default_database="jobalerts_subscriptions",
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
                migrate_timestamp_columns(
                    cur, "companies", "id", {"created_at": False, "updated_at": False}
                )
                migrate_timestamp_columns(
                    cur, "subscriptions", "id", {"subscribed_at": False, "updated_at": False}
                )

    def reset_tables(self) -> None:
        """Delete all rows (intended for isolated test databases)."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM subscriptions")
                cur.execute("DELETE FROM companies")

    def upsert_company(
        self,
        *,
        company_id: str,
        name: str,
        career_url: str,
    ) -> dict[str, Any]:
        """Register or update a company source using a stable company_id."""
        clean_id = company_id.strip().lower()
        clean_name = name.strip()
        clean_url = career_url.strip()
        ts = utc_now_unix()

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO companies (
                        id, name, career_url, is_active, created_at, updated_at
                    ) VALUES (%s, %s, %s, 1, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        name = VALUES(name),
                        career_url = VALUES(career_url),
                        is_active = 1,
                        updated_at = VALUES(updated_at)
                    """,
                    (clean_id, clean_name, clean_url, ts, ts),
                )
                cur.execute("SELECT * FROM companies WHERE id = %s", (clean_id,))
                row = cur.fetchone()
        return self._deserialize_company(row)

    def get_company(self, company_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM companies WHERE id = %s", (company_id.strip().lower(),))
                row = cur.fetchone()
        return self._deserialize_company(row) if row else None

    def list_companies(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        where_sql = "WHERE is_active = 1" if active_only else ""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM companies {where_sql} ORDER BY id ASC")
                rows = cur.fetchall()
        return [self._deserialize_company(r) for r in rows]

    def create_company(
        self,
        *,
        company_id: str,
        name: str,
        career_url: str,
    ) -> dict[str, Any]:
        """Create a new company source strictly; raises DuplicateCompanyError if ID exists."""
        clean_id = company_id.strip().lower()
        clean_name = name.strip()
        clean_url = career_url.strip()
        ts = utc_now_unix()

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM companies WHERE id = %s", (clean_id,))
                if cur.fetchone() is not None:
                    raise DuplicateCompanyError(f"Company ID already exists: {clean_id}")
                cur.execute(
                    """
                    INSERT INTO companies (
                        id, name, career_url, is_active, created_at, updated_at
                    ) VALUES (%s, %s, %s, 1, %s, %s)
                    """,
                    (clean_id, clean_name, clean_url, ts, ts),
                )
                cur.execute("SELECT * FROM companies WHERE id = %s", (clean_id,))
                row = cur.fetchone()
        return self._deserialize_company(row)

    def update_company(
        self,
        company_id: str,
        *,
        name: Optional[str] = None,
        career_url: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        clean_id = company_id.strip().lower()
        ts = utc_now_unix()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM companies WHERE id = %s", (clean_id,))
                existing = cur.fetchone()
                if existing is None:
                    return None
                cur.execute(
                    """
                    UPDATE companies
                    SET name = %s,
                        career_url = %s,
                        is_active = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        name.strip() if name is not None else existing["name"],
                        career_url.strip() if career_url is not None else existing["career_url"],
                        (1 if is_active else 0) if is_active is not None else existing["is_active"],
                        ts,
                        clean_id,
                    ),
                )
                cur.execute("SELECT * FROM companies WHERE id = %s", (clean_id,))
                row = cur.fetchone()
        return self._deserialize_company(row)

    def delete_company(self, company_id: str) -> bool:
        """Delete a company source (and cascade its subscriptions)."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM companies WHERE id = %s", (company_id.strip().lower(),))
                return cur.rowcount > 0

    def create_subscription(
        self,
        *,
        user_id: str,
        company_id: str,
        target_jobs: Optional[str | Sequence[str]] = None,
        include_existing_jobs: bool = False,
        subscribed_at: Optional[int | str | datetime] = None,
    ) -> dict[str, Any]:
        """Strictly create a user-to-company subscription; raises DuplicateSubscriptionError if duplicate."""
        clean_company_id = company_id.strip().lower()
        ts = to_unix_timestamp(subscribed_at) if subscribed_at is not None else utc_now_unix()
        target_jobs_json = serialize_string_list(target_jobs)
        include_flag = 1 if include_existing_jobs else 0

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM subscriptions WHERE user_id = %s AND company_id = %s",
                    (user_id, clean_company_id),
                )
                if cur.fetchone() is not None:
                    raise DuplicateSubscriptionError(
                        f"Subscription already exists for user '{user_id}' and company '{clean_company_id}'"
                    )

                sub_id = f"sub_{uuid.uuid4().hex[:12]}"
                cur.execute(
                    """
                    INSERT INTO subscriptions (
                        id, user_id, company_id, target_jobs,
                        include_existing_jobs, is_active, subscribed_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, 1, %s, %s)
                    """,
                    (sub_id, user_id, clean_company_id, target_jobs_json, include_flag, ts, ts),
                )
                cur.execute(
                    """
                    SELECT s.*, c.name AS company_name, c.career_url
                    FROM subscriptions s
                    JOIN companies c ON c.id = s.company_id
                    WHERE s.id = %s
                    """,
                    (sub_id,),
                )
                row = cur.fetchone()
        return self._deserialize_subscription(row)

    def get_subscription(self, subscription_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT s.*, c.name AS company_name, c.career_url
                    FROM subscriptions s
                    JOIN companies c ON c.id = s.company_id
                    WHERE s.id = %s
                    """,
                    (subscription_id,),
                )
                row = cur.fetchone()
        return self._deserialize_subscription(row) if row else None

    def list_subscriptions(
        self,
        *,
        user_id: Optional[str] = None,
        company_id: Optional[str] = None,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id:
            clauses.append("s.user_id = %s")
            params.append(user_id)
        if company_id:
            clauses.append("s.company_id = %s")
            params.append(company_id.strip().lower())
        if active_only:
            clauses.append("s.is_active = 1 AND c.is_active = 1")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT s.*, c.name AS company_name, c.career_url
                    FROM subscriptions s
                    JOIN companies c ON c.id = s.company_id
                    {where_sql}
                    ORDER BY s.subscribed_at ASC
                    LIMIT %s
                    """,
                    params,
                )
                rows = cur.fetchall()
        return [self._deserialize_subscription(r) for r in rows]

    def update_subscription(
        self,
        subscription_id: str,
        *,
        target_jobs: Optional[str | Sequence[str]] = None,
        include_existing_jobs: Optional[bool] = None,
        is_active: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        ts = utc_now_unix()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM subscriptions WHERE id = %s", (subscription_id,))
                existing = cur.fetchone()
                if existing is None:
                    return None

                new_targets_json = (
                    serialize_string_list(target_jobs)
                    if target_jobs is not None
                    else existing["target_jobs"]
                )
                new_include = (
                    (1 if include_existing_jobs else 0)
                    if include_existing_jobs is not None
                    else existing["include_existing_jobs"]
                )
                new_active = (
                    (1 if is_active else 0)
                    if is_active is not None
                    else existing["is_active"]
                )
                cur.execute(
                    """
                    UPDATE subscriptions
                    SET target_jobs = %s,
                        include_existing_jobs = %s,
                        is_active = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (new_targets_json, new_include, new_active, ts, subscription_id),
                )
                cur.execute(
                    """
                    SELECT s.*, c.name AS company_name, c.career_url
                    FROM subscriptions s
                    JOIN companies c ON c.id = s.company_id
                    WHERE s.id = %s
                    """,
                    (subscription_id,),
                )
                row = cur.fetchone()
        return self._deserialize_subscription(row)

    def delete_subscription(self, subscription_id: str) -> bool:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM subscriptions WHERE id = %s", (subscription_id,))
                return cur.rowcount > 0

    def delete_subscriptions_for_user(self, user_id: str) -> int:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM subscriptions WHERE user_id = %s", (user_id,))
                return cur.rowcount

    def subscribe(
        self,
        *,
        user_id: str,
        company_id: str,
        target_jobs: Optional[str | Sequence[str]] = None,
        include_existing_jobs: bool = False,
        subscribed_at: Optional[int | str | datetime] = None,
    ) -> dict[str, Any]:
        """Create or update an explicit user-to-company subscription using stable IDs."""
        clean_company_id = company_id.strip().lower()
        ts = to_unix_timestamp(subscribed_at) if subscribed_at is not None else utc_now_unix()
        target_jobs_json = serialize_string_list(target_jobs)
        include_flag = 1 if include_existing_jobs else 0

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM subscriptions WHERE user_id = %s AND company_id = %s",
                    (user_id, clean_company_id),
                )
                existing = cur.fetchone()
                if existing is None:
                    sub_id = f"sub_{uuid.uuid4().hex[:12]}"
                    cur.execute(
                        """
                        INSERT INTO subscriptions (
                            id, user_id, company_id, target_jobs,
                            include_existing_jobs, is_active, subscribed_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, 1, %s, %s)
                        """,
                        (sub_id, user_id, clean_company_id, target_jobs_json, include_flag, ts, ts),
                    )
                else:
                    sub_id = existing["id"]
                    merged_targets = normalize_string_list(
                        [*normalize_string_list(existing["target_jobs"]), *normalize_string_list(target_jobs)]
                    )
                    cur.execute(
                        """
                        UPDATE subscriptions
                        SET target_jobs = %s,
                            include_existing_jobs = %s,
                            is_active = 1,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (json.dumps(merged_targets, ensure_ascii=False), include_flag, ts, sub_id),
                    )
                cur.execute("SELECT * FROM subscriptions WHERE id = %s", (sub_id,))
                row = cur.fetchone()
        return self._deserialize_subscription(row)

    def unsubscribe(self, *, user_id: str, company_id: str) -> bool:
        ts = utc_now_unix()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE subscriptions
                    SET is_active = 0, updated_at = %s
                    WHERE user_id = %s AND company_id = %s AND is_active = 1
                    """,
                    (ts, user_id, company_id.strip().lower()),
                )
                return cur.rowcount > 0

    def list_subscribers_for_company(
        self, company_id: str, *, active_only: bool = True
    ) -> list[dict[str, Any]]:
        active_clause = "AND is_active = 1" if active_only else ""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT * FROM subscriptions
                    WHERE company_id = %s {active_clause}
                    ORDER BY subscribed_at ASC
                    """,
                    (company_id.strip().lower(),),
                )
                rows = cur.fetchall()
        return [self._deserialize_subscription(r) for r in rows]

    def list_subscriptions_for_user(
        self, user_id: str, *, active_only: bool = True
    ) -> list[dict[str, Any]]:
        active_clause = "AND s.is_active = 1 AND c.is_active = 1" if active_only else ""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT s.*, c.name AS company_name, c.career_url
                    FROM subscriptions s
                    JOIN companies c ON c.id = s.company_id
                    WHERE s.user_id = %s {active_clause}
                    ORDER BY s.subscribed_at ASC
                    """,
                    (user_id,),
                )
                rows = cur.fetchall()
        return [self._deserialize_subscription(r) for r in rows]

    def list_companies_to_crawl(self) -> list[dict[str, Any]]:
        """Return distinct active companies with >= 1 active subscriber (1 crawl per company)."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        c.id AS company_id,
                        c.name AS company_name,
                        c.career_url,
                        COUNT(DISTINCT s.user_id) AS subscriber_count
                    FROM companies c
                    JOIN subscriptions s ON s.company_id = c.id
                    WHERE c.is_active = 1 AND s.is_active = 1
                    GROUP BY c.id, c.name, c.career_url
                    ORDER BY c.id ASC
                    """
                )
                company_rows = cur.fetchall()

                results: list[dict[str, Any]] = []
                for crow in company_rows:
                    cur.execute(
                        """
                        SELECT target_jobs FROM subscriptions
                        WHERE company_id = %s AND is_active = 1
                        """,
                        (crow["company_id"],),
                    )
                    all_targets: list[str] = []
                    for srow in cur.fetchall():
                        all_targets.extend(normalize_string_list(srow["target_jobs"]))
                    results.append(
                        {
                            "company_id": crow["company_id"],
                            "company_name": [crow["company_name"]],
                            "career_url": crow["career_url"],
                            "subscriber_count": int(crow["subscriber_count"]),
                            "target_job": normalize_string_list(all_targets),
                        }
                    )
        return results

    @staticmethod
    def _deserialize_company(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        item["is_active"] = bool(item["is_active"])
        return item

    @staticmethod
    def _deserialize_subscription(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        item["target_jobs"] = normalize_string_list(item.get("target_jobs"))
        item["include_existing_jobs"] = bool(item["include_existing_jobs"])
        item["is_active"] = bool(item["is_active"])
        return item
