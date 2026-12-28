"""Database repository for JobPostingTracker's Subscription database (PostgreSQL & MySQL, Unix timestamps)."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from databases.db import DatabaseConfig, db_connection, execute_schema_file
from databases.normalization import (
    clean_company_display_name,
    clean_location_display,
    clean_url_for_storage,
    company_names_match,
    normalize_company_name_key,
    normalize_company_search_query,
    normalize_url_key,
    urls_match,
)
from databases.jobs.repository import (
    migrate_timestamp_columns,
    normalize_string_list,
    serialize_string_list,
    to_unix_timestamp,
    utc_now_unix,
)


SCHEMA_PATH = Path(__file__).with_name("schema.sql")
POSTGRES_SCHEMA_PATH = Path(__file__).with_name("schema.postgres.sql")


def _clean_locations(values: Optional[str | Sequence[str]]) -> list[str]:
    cleaned: list[str] = []
    for item in normalize_string_list(values):
        display = clean_location_display(item)
        if display and display not in cleaned:
            cleaned.append(display)
    return cleaned


class DuplicateCompanyError(ValueError):
    """Raised when attempting to create a company with an existing company ID or name."""


class CompanyInUseError(ValueError):
    """Removing this company would destroy existing subscriptions."""


class InvalidCompanySelection(ValueError):
    """A selected company is missing or unavailable."""


class DuplicateSubscriptionError(ValueError):
    """Raised when attempting to create a duplicate (user_id, company_id) subscription."""


class SubscriptionRepository:
    """PostgreSQL / MySQL persistence layer for company sources and user-to-company subscriptions."""

    def __init__(self, config: Optional[DatabaseConfig] = None) -> None:
        self.config = config or DatabaseConfig.from_env(
            database_env_var="MYSQL_SUBSCRIPTIONS_DATABASE",
            postgres_database_env_var="POSTGRES_SUBSCRIPTIONS_DATABASE",
            default_database="jobalerts_subscriptions",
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
                    cur.execute("SHOW COLUMNS FROM companies")
                    columns = {row["Field"] for row in cur.fetchall()}
                    for name, kind in (("last_crawled_at", "BIGINT"), ("last_successful_job_count", "INT"),
                                       ("last_crawl_status", "VARCHAR(32)")):
                        if name not in columns:
                            cur.execute(f"ALTER TABLE companies ADD COLUMN {name} {kind} NULL")
                    cur.execute("SHOW COLUMNS FROM companies LIKE 'human_review_needed'")
                    if cur.fetchone() is None:
                        cur.execute("ALTER TABLE companies ADD COLUMN human_review_needed BOOLEAN NOT NULL DEFAULT FALSE")
                    cur.execute("SHOW INDEX FROM companies WHERE Key_name = 'uq_companies_name'")
                    if not cur.fetchall():
                        cur.execute("ALTER TABLE companies ADD UNIQUE KEY uq_companies_name (name)")
                    cur.execute("SHOW COLUMNS FROM subscriptions LIKE 'target_locations'")
                    if cur.fetchone() is None:
                        cur.execute("ALTER TABLE subscriptions ADD COLUMN target_locations TEXT NULL")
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
                if self.config.is_postgres:
                    cur.execute("DELETE FROM stream_write_receipts")
                cur.execute("DELETE FROM subscriptions")
                cur.execute("DELETE FROM companies")

    @contextmanager
    def _company_write(self) -> Iterator[Any]:
        try:
            with self._connect() as conn:
                yield conn
        except Exception as exc:
            # PostgreSQL unique_violation and MySQL ER_DUP_ENTRY, including concurrent writes.
            if getattr(exc, "sqlstate", None) == "23505" or exc.args[:1] == (1062,):
                raise DuplicateCompanyError("Company ID or name already exists") from exc
            raise

    def upsert_company(
        self,
        *,
        company_id: str,
        name: str,
        career_url: str,
    ) -> dict[str, Any]:
        """Register or update a company source using a stable company_id."""
        clean_id = company_id.strip().lower()
        clean_name = clean_company_display_name(name)
        clean_url = clean_url_for_storage(career_url)
        ts = utc_now_unix()

        with self._company_write() as conn:
            with conn.cursor() as cur:
                if self.config.is_postgres:
                    sql = """
                    INSERT INTO companies (
                        id, name, career_url, is_active, created_at, updated_at
                    ) VALUES (%s, %s, %s, TRUE, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        name = EXCLUDED.name,
                        career_url = EXCLUDED.career_url,
                        is_active = TRUE,
                        updated_at = EXCLUDED.updated_at
                    """
                    cur.execute(sql, (clean_id, clean_name, clean_url, ts, ts))
                else:
                    # ON DUPLICATE KEY would overwrite a different ID on a name collision.
                    cur.execute("SELECT id FROM companies WHERE id = %s FOR UPDATE", (clean_id,))
                    if cur.fetchone() is None:
                        cur.execute(
                            "INSERT INTO companies (id, name, career_url, created_at, updated_at) "
                            "VALUES (%s, %s, %s, %s, %s)",
                            (clean_id, clean_name, clean_url, ts, ts),
                        )
                    else:
                        cur.execute(
                            "UPDATE companies SET name = %s, career_url = %s, is_active = TRUE, "
                            "updated_at = %s WHERE id = %s",
                            (clean_name, clean_url, ts, clean_id),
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
        where_sql = "WHERE is_active = TRUE" if active_only else ""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM companies {where_sql} ORDER BY id ASC")
                rows = cur.fetchall()
        return [self._deserialize_company(r) for r in rows]

    def search_companies(
        self,
        query: str,
        *,
        active_only: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Normalized case-insensitive company search (PostgreSQL ILIKE + legacy fallback)."""
        cleaned = normalize_company_search_query(query)
        if not cleaned:
            return self.list_companies(active_only=active_only)[:limit]
        escaped = cleaned.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        pattern = f"%{escaped}%"
        clauses: list[str] = []
        params: list[Any] = []
        if self.config.is_postgres:
            clauses.append(
                "(REGEXP_REPLACE(BTRIM(name), '\\s+', ' ', 'g') ILIKE %s ESCAPE '!' OR id ILIKE %s ESCAPE '!')"
            )
            params.extend([pattern, pattern])
        else:
            clauses.append("(LOWER(name) LIKE LOWER(%s) ESCAPE '!' OR LOWER(id) LIKE LOWER(%s) ESCAPE '!')")
            params.extend([pattern, pattern])
        if active_only:
            clauses.append("is_active = TRUE")
        where_sql = f"WHERE {' AND '.join(clauses)}"
        params.append(limit)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM companies {where_sql} ORDER BY id ASC LIMIT %s",
                    params,
                )
                sql_rows = [self._deserialize_company(r) for r in cur.fetchall()]

        # Also include legacy pre-normalization rows (e.g. extra internal spaces on MySQL,
        # Unicode diacritics, curly apostrophes, or '&' vs 'and') consistently.
        norm_query = normalize_company_name_key(cleaned)
        if not norm_query:
            return sql_rows[:limit]

        by_id = {r["id"]: r for r in sql_rows}
        if len(by_id) < limit:
            for row in self.list_companies(active_only=active_only):
                if row["id"] in by_id:
                    continue
                if norm_query in normalize_company_name_key(row["name"]) or norm_query in row["id"].casefold():
                    by_id[row["id"]] = row
        return sorted(by_id.values(), key=lambda r: r["id"])[:limit]

    def find_existing_company(
        self,
        *,
        name: Optional[str] = None,
        career_url: Optional[str] = None,
        active_only: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Look up an existing Career Site record using shared name and URL normalization.

        Accounts for legacy records saved before normalization while keeping distinct URL
        paths, meaningful query parameters, and similar distinct company names separate.
        """
        target_url_key = normalize_url_key(career_url) if career_url else ""
        target_name_key = normalize_company_name_key(name) if name else ""
        if not target_url_key and not target_name_key:
            return None

        companies = self.list_companies(active_only=active_only)
        # Prefer exact normalized career URL match first, then normalized company name match.
        if target_url_key:
            for row in companies:
                if urls_match(row["career_url"], career_url):
                    return row
        if target_name_key:
            for row in companies:
                if company_names_match(row["name"], name):
                    return row
        return None

    def create_company(
        self,
        *,
        company_id: str,
        name: str,
        career_url: str,
        human_review_needed: bool = False,
    ) -> dict[str, Any]:
        """Create a new company source strictly; raises DuplicateCompanyError if ID or name exists."""
        clean_id = company_id.strip().lower()
        clean_name = clean_company_display_name(name)
        clean_url = clean_url_for_storage(career_url)
        ts = utc_now_unix()

        target_name_key = normalize_company_name_key(clean_name)
        with self._company_write() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, name FROM companies")
                for existing_row in cur.fetchall():
                    if existing_row["id"] == clean_id or normalize_company_name_key(existing_row["name"]) == target_name_key:
                        raise DuplicateCompanyError("Company ID or name already exists")
                cur.execute(
                    """
                    INSERT INTO companies (
                        id, name, career_url, human_review_needed, is_active, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, TRUE, %s, %s)
                    """,
                    (clean_id, clean_name, clean_url, human_review_needed, ts, ts),
                )
                cur.execute("SELECT * FROM companies WHERE id = %s", (clean_id,))
                row = cur.fetchone()
        return self._deserialize_company(row)

    def record_access_failure(self, company_id: str) -> None:
        """Flag a known site without changing inventory or the successful count."""
        self.flag_human_review(company_id, crawl_status="failed")

    def flag_human_review(self, company_id: str, *, crawl_status: str = "partial") -> None:
        """Flag a known site for review without altering active jobs or last_successful_job_count."""
        now = utc_now_unix()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE companies SET human_review_needed=TRUE, last_crawl_status=%s,
                       last_crawled_at=%s, updated_at=%s WHERE id=%s""",
                    (crawl_status, now, now, company_id.strip().lower()),
                )

    def record_crawl_metadata(
        self,
        company_id: str,
        *,
        outcome: str,
        observed_job_count: Optional[int] = None,
        crawled_at: Optional[int] = None,
        run_id: Optional[str] = None,
    ) -> None:
        """Update career-site crawl metadata according to the V6 Verification outcome.

        Only ``COMPLETE`` updates ``last_successful_job_count``; ``PARTIAL``, ``CONFIRMED_EMPTY``,
        and ``INVALID`` preserve the previous baseline.
        """
        ts = crawled_at if crawled_at is not None else utc_now_unix()
        clean_id = company_id.strip().lower()
        with self._connect() as conn:
            with conn.cursor() as cur:
                if run_id is not None:
                    # Commit the receipt and site changes together. A lost acknowledgement
                    # must not clear a human-review flag set after the original delivery.
                    cur.execute("SELECT last_metadata_run_id FROM companies WHERE id=%s FOR UPDATE", (clean_id,))
                    site = cur.fetchone()
                    if not site:
                        raise LookupError(f"Unknown career site {clean_id}")
                    if site["last_metadata_run_id"] == run_id:
                        return
                    cur.execute("UPDATE companies SET last_metadata_run_id=%s WHERE id=%s", (run_id, clean_id))
                if outcome == "COMPLETE":
                    cur.execute(
                        """UPDATE companies
                           SET last_crawled_at = %s,
                               last_successful_job_count = %s,
                               last_crawl_status = 'completed',
                               human_review_needed = FALSE,
                               updated_at = %s
                           WHERE id = %s""",
                        (ts, observed_job_count, ts, clean_id),
                    )
                elif outcome == "PARTIAL":
                    cur.execute(
                        """UPDATE companies
                           SET last_crawled_at = %s,
                               last_crawl_status = 'partial',
                               updated_at = %s
                           WHERE id = %s""",
                        (ts, ts, clean_id),
                    )
                elif outcome == "CONFIRMED_EMPTY":
                    cur.execute(
                        """UPDATE companies
                           SET last_crawled_at = %s,
                               last_crawl_status = 'confirmed_empty',
                               human_review_needed = FALSE,
                               updated_at = %s
                           WHERE id = %s""",
                        (ts, ts, clean_id),
                    )
                else:
                    cur.execute(
                        """UPDATE companies
                           SET last_crawled_at = %s,
                               last_crawl_status = 'invalid',
                               updated_at = %s
                           WHERE id = %s""",
                        (ts, ts, clean_id),
                    )

    def update_company(
        self,
        company_id: str,
        *,
        name: Optional[str] = None,
        career_url: Optional[str] = None,
        human_review_needed: Optional[bool] = None,
        is_active: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        clean_id = company_id.strip().lower()
        ts = utc_now_unix()
        with self._company_write() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM companies WHERE id = %s FOR UPDATE", (clean_id,))
                existing = cur.fetchone()
                if existing is None:
                    return None
                next_name = clean_company_display_name(name) if name is not None else existing["name"]
                next_url = clean_url_for_storage(career_url) if career_url is not None else existing["career_url"]
                if name is not None:
                    target_key = normalize_company_name_key(next_name)
                    cur.execute("SELECT id, name FROM companies WHERE id <> %s", (clean_id,))
                    for other_row in cur.fetchall():
                        if normalize_company_name_key(other_row["name"]) == target_key:
                            raise DuplicateCompanyError("Company ID or name already exists")
                cur.execute(
                    """
                    UPDATE companies
                    SET name = %s,
                        career_url = %s,
                        human_review_needed = %s,
                        is_active = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        next_name,
                        next_url,
                        human_review_needed if human_review_needed is not None else existing["human_review_needed"],
                        bool(is_active) if is_active is not None else bool(existing["is_active"]),
                        ts,
                        clean_id,
                    ),
                )
                cur.execute("SELECT * FROM companies WHERE id = %s", (clean_id,))
                row = cur.fetchone()
        return self._deserialize_company(row)

    def delete_company(self, company_id: str) -> bool:
        """Only unreferenced companies can be removed. Archive the others via is_active."""
        cid = company_id.strip().lower()
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM companies WHERE id = %s FOR UPDATE", (cid,))
            if not cur.fetchone():
                return False
            cur.execute("SELECT id FROM subscriptions WHERE company_id = %s LIMIT 1", (cid,))
            if cur.fetchone():
                raise CompanyInUseError("Company has subscriptions. Set is_active to false to archive it.")
            cur.execute("DELETE FROM companies WHERE id = %s", (cid,))
            return True

    def followed_company_ids(self, user_ids: Sequence[str]) -> dict[str, list[str]]:
        """Load all current follows for a page of profiles without truncating subscriptions."""
        follows: dict[str, list[str]] = {uid: [] for uid in user_ids}
        if not follows:
            return follows
        placeholders = ", ".join(["%s"] * len(user_ids))
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT user_id, company_id FROM subscriptions WHERE user_id IN ({placeholders}) "
                "AND is_active = TRUE ORDER BY company_id",
                tuple(user_ids),
            )
            for row in cur.fetchall():
                follows[row["user_id"]].append(row["company_id"])
        return follows

    def follow_companies(
        self, user_id: str, company_ids: Sequence[str], *, include_existing_jobs: bool
    ) -> None:
        """Add selections atomically, preserving existing subscription IDs and preferences."""
        selected = sorted(set(company_ids))
        if not selected:
            return
        placeholders = ", ".join(["%s"] * len(selected))
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT id FROM companies WHERE id IN ({placeholders}) AND is_active = TRUE "
                "ORDER BY id FOR UPDATE",
                tuple(selected),
            )
            if len(cur.fetchall()) != len(selected):
                raise InvalidCompanySelection("Select existing, active company IDs")
            cur.execute(
                f"SELECT company_id, is_active FROM subscriptions WHERE user_id = %s "
                f"AND company_id IN ({placeholders}) FOR UPDATE",
                (user_id, *selected),
            )
            existing = {row["company_id"]: row["is_active"] for row in cur.fetchall()}
            now = utc_now_unix()
            for cid in selected:
                if cid not in existing:
                    cur.execute(
                        """INSERT INTO subscriptions
                            (id, user_id, company_id, target_jobs, target_locations,
                             include_existing_jobs, is_active, subscribed_at, updated_at)
                           VALUES (%s, %s, %s, '[]', '[]', %s, TRUE, %s, %s)""",
                        (f"sub_{uuid.uuid4().hex[:12]}", user_id, cid, include_existing_jobs, now, now),
                    )
                elif not existing[cid]:
                    cur.execute(
                        "UPDATE subscriptions SET is_active = TRUE, updated_at = %s "
                        "WHERE user_id = %s AND company_id = %s",
                        (now, user_id, cid),
                    )

    def create_subscription(
        self,
        *,
        user_id: str,
        company_id: str,
        target_jobs: Optional[str | Sequence[str]] = None,
        target_locations: Optional[str | Sequence[str]] = None,
        include_existing_jobs: bool = False,
        subscribed_at: Optional[int | str | datetime] = None,
    ) -> dict[str, Any]:
        """Strictly create a user-to-company subscription; raises DuplicateSubscriptionError if duplicate."""
        clean_company_id = company_id.strip().lower()
        ts = to_unix_timestamp(subscribed_at) if subscribed_at is not None else utc_now_unix()
        target_jobs_json = serialize_string_list(target_jobs)
        include_flag = bool(include_existing_jobs)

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
                        id, user_id, company_id, target_jobs, target_locations,
                        include_existing_jobs, is_active, subscribed_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s, %s)
                    """,
                    (sub_id, user_id, clean_company_id, target_jobs_json,
                     serialize_string_list(_clean_locations(target_locations)), include_flag, ts, ts),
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
            clauses.append("s.is_active = TRUE AND c.is_active = TRUE")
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
        target_locations: Optional[str | Sequence[str]] = None,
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
                    bool(include_existing_jobs)
                    if include_existing_jobs is not None
                    else bool(existing["include_existing_jobs"])
                )
                new_active = (
                    bool(is_active)
                    if is_active is not None
                    else bool(existing["is_active"])
                )
                cur.execute(
                    """
                    UPDATE subscriptions
                    SET target_jobs = %s,
                        target_locations = COALESCE(%s, target_locations),
                        include_existing_jobs = %s,
                        is_active = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (new_targets_json,
                     serialize_string_list(_clean_locations(target_locations)) if target_locations is not None else None,
                     new_include, new_active, ts, subscription_id),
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
        target_locations: Optional[str | Sequence[str]] = None,
        include_existing_jobs: bool = False,
        subscribed_at: Optional[int | str | datetime] = None,
    ) -> dict[str, Any]:
        """Create or update an explicit user-to-company subscription using stable IDs."""
        clean_company_id = company_id.strip().lower()
        ts = to_unix_timestamp(subscribed_at) if subscribed_at is not None else utc_now_unix()
        target_jobs_json = serialize_string_list(target_jobs)
        include_flag = bool(include_existing_jobs)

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
                            id, user_id, company_id, target_jobs, target_locations,
                            include_existing_jobs, is_active, subscribed_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s, %s)
                        """,
                        (sub_id, user_id, clean_company_id, target_jobs_json,
                         serialize_string_list(_clean_locations(target_locations)), include_flag, ts, ts),
                    )
                else:
                    sub_id = existing["id"]
                    merged_targets = normalize_string_list(
                        [*normalize_string_list(existing["target_jobs"]), *normalize_string_list(target_jobs)]
                    )
                    locations = serialize_string_list([
                        *normalize_string_list(existing["target_locations"]),
                        *normalize_string_list(target_locations),
                    ])
                    cur.execute(
                        """
                        UPDATE subscriptions
                        SET target_jobs = %s,
                            target_locations = %s,
                            include_existing_jobs = %s,
                            is_active = TRUE,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (json.dumps(merged_targets, ensure_ascii=False), locations, include_flag, ts, sub_id),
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
                    SET is_active = FALSE, updated_at = %s
                    WHERE user_id = %s AND company_id = %s AND is_active = TRUE
                    """,
                    (ts, user_id, company_id.strip().lower()),
                )
                return cur.rowcount > 0

    def list_subscribers_for_company(
        self, company_id: str, *, active_only: bool = True
    ) -> list[dict[str, Any]]:
        active_clause = "AND is_active = TRUE" if active_only else ""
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

    def digest_user_ids(self) -> set[str]:
        """Group active company preferences for scheduling across the separate user DB."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT s.user_id
                    FROM subscriptions s
                    JOIN companies c ON c.id = s.company_id
                    WHERE s.is_active = TRUE AND c.is_active = TRUE
                    GROUP BY s.user_id
                    """
                )
                return {row["user_id"] for row in cur.fetchall()}

    def list_subscriptions_for_user(
        self, user_id: str, *, active_only: bool = True
    ) -> list[dict[str, Any]]:
        active_clause = "AND s.is_active = TRUE AND c.is_active = TRUE" if active_only else ""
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

    def list_companies_to_crawl(self, *, include_unsubscribed: bool = False) -> list[dict[str, Any]]:
        """Read active career sites, optionally including those without subscribers."""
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
                    LEFT JOIN subscriptions s ON s.company_id = c.id AND s.is_active = TRUE
                    WHERE c.is_active = TRUE
                    GROUP BY c.id, c.name, c.career_url
                    ORDER BY c.id ASC
                    """
                )
                company_rows = cur.fetchall()

                results: list[dict[str, Any]] = []
                for crow in company_rows:
                    if not include_unsubscribed and not crow["subscriber_count"]:
                        continue
                    cur.execute(
                        """
                        SELECT target_jobs FROM subscriptions
                        WHERE company_id = %s AND is_active = TRUE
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
        item["human_review_needed"] = bool(item["human_review_needed"])
        item["is_active"] = bool(item["is_active"])
        return item

    @staticmethod
    def _deserialize_subscription(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        item["target_jobs"] = normalize_string_list(item.get("target_jobs"))
        item["target_locations"] = normalize_string_list(item.get("target_locations"))
        item["include_existing_jobs"] = bool(item["include_existing_jobs"])
        item["is_active"] = bool(item["is_active"])
        return item
