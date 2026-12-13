"""Dual-engine database connection helper (PostgreSQL on Cloud SQL + MySQL fallback)."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Literal, Optional


DatabaseEngine = Literal["postgres", "mysql"]


def resolve_db_engine(explicit: Optional[str] = None) -> DatabaseEngine:
    raw = (explicit or os.getenv("DB_ENGINE") or "").strip().lower()
    if raw in ("postgres", "postgresql", "pg"):
        return "postgres"
    if raw == "mysql":
        return "mysql"
    if os.getenv("PGHOST") or os.getenv("POSTGRES_HOST"):
        return "postgres"
    return "mysql"


@dataclass(frozen=True)
class DatabaseConfig:
    """Connection settings supporting both PostgreSQL (Cloud SQL) and MySQL."""

    host: str
    port: int
    user: str
    password: str
    database: str
    engine: DatabaseEngine = "mysql"
    sslmode: Optional[str] = None

    @property
    def is_postgres(self) -> bool:
        return self.engine == "postgres"

    @classmethod
    def from_env(
        cls,
        *,
        database_override: Optional[str] = None,
        database_env_var: str = "MYSQL_DATABASE",
        postgres_database_env_var: Optional[str] = None,
        default_database: str = "jobalerts_jobs",
        engine_override: Optional[str] = None,
    ) -> "DatabaseConfig":
        engine = resolve_db_engine(engine_override)
        if engine == "postgres":
            pg_env = postgres_database_env_var or _derive_pg_db_env_var(database_env_var)
            resolved_db = (
                database_override
                or os.getenv(pg_env)
                or os.getenv(database_env_var)
                or default_database
            )
            return cls(
                host=os.getenv("PGHOST", os.getenv("POSTGRES_HOST", "127.0.0.1")),
                port=int(os.getenv("PGPORT", os.getenv("POSTGRES_PORT", "5432"))),
                user=os.getenv("PGUSER", os.getenv("POSTGRES_USER", "jobalerts")),
                password=os.getenv("PGPASSWORD", os.getenv("POSTGRES_PASSWORD", "")),
                database=resolved_db,
                engine="postgres",
                sslmode=os.getenv("PGSSLMODE", os.getenv("POSTGRES_SSLMODE", "")) or None,
            )

        resolved_db = (
            database_override or os.getenv(database_env_var) or default_database
        )
        return cls(
            host=os.getenv("MYSQL_HOST", "127.0.0.1"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            user=os.getenv("MYSQL_USER", "jobalerts"),
            password=os.getenv("MYSQL_PASSWORD", ""),
            database=resolved_db,
            engine="mysql",
        )


def _derive_pg_db_env_var(mysql_env_var: str) -> str:
    mapping = {
        "MYSQL_DATABASE": "POSTGRES_JOBS_DATABASE",
        "MYSQL_TEST_DATABASE": "POSTGRES_JOBS_TEST_DATABASE",
        "MYSQL_USERS_DATABASE": "POSTGRES_USERS_DATABASE",
        "MYSQL_USERS_TEST_DATABASE": "POSTGRES_USERS_TEST_DATABASE",
        "MYSQL_SUBSCRIPTIONS_DATABASE": "POSTGRES_SUBSCRIPTIONS_DATABASE",
        "MYSQL_SUBSCRIPTIONS_TEST_DATABASE": "POSTGRES_SUBSCRIPTIONS_TEST_DATABASE",
        "MYSQL_QUEUES_DATABASE": "POSTGRES_QUEUES_DATABASE",
        "MYSQL_QUEUES_TEST_DATABASE": "POSTGRES_QUEUES_TEST_DATABASE",
    }
    return mapping.get(mysql_env_var, mysql_env_var.replace("MYSQL_", "POSTGRES_", 1))


def open_db_connection(config: DatabaseConfig) -> Any:
    """Open a raw DB-API 2.0 connection returning dictionary rows on cursor fetch."""
    if config.is_postgres:
        import psycopg
        from psycopg.rows import dict_row

        kwargs: dict[str, Any] = {
            "host": config.host,
            "port": config.port,
            "user": config.user,
            "password": config.password,
            "dbname": config.database,
            "row_factory": dict_row,
            "autocommit": False,
            "connect_timeout": 15,
        }
        if config.sslmode:
            kwargs["sslmode"] = config.sslmode
        return psycopg.connect(**kwargs)

    import pymysql
    from pymysql.cursors import DictCursor

    return pymysql.connect(
        host=config.host,
        port=config.port,
        user=config.user,
        password=config.password,
        database=config.database,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
        connect_timeout=15,
        read_timeout=30,
        write_timeout=30,
    )


@contextmanager
def db_connection(config: DatabaseConfig) -> Iterator[Any]:
    """Context manager yielding a transactional DB connection with dict rows."""
    conn = open_db_connection(config)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def execute_schema_file(cur: Any, schema_path: Path) -> None:
    """Execute semicolon-separated DDL statements from a schema file."""
    schema_sql = schema_path.read_text(encoding="utf-8")
    statements = [stmt.strip() for stmt in schema_sql.split(";") if stmt.strip()]
    for stmt in statements:
        cur.execute(stmt)
