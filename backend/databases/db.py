"""Dual-engine database connection helper (PostgreSQL on Cloud SQL + MySQL fallback)."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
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


def _postgres_options(config: DatabaseConfig) -> dict[str, Any]:
    from psycopg.rows import dict_row

    options = dict(host=config.host, port=config.port, user=config.user,
                   password=config.password, dbname=config.database, row_factory=dict_row,
                   autocommit=False, connect_timeout=15)
    if config.sslmode:
        options["sslmode"] = config.sslmode
    return options


_pool_lock = Lock()
_in_use_lock = Lock()
_in_use_counts: dict[tuple[str, int, str, str], int] = {}


def _configured_pool_size() -> Optional[int]:
    raw = (os.getenv("DB_POOL_SIZE") or os.getenv("CRUD_POOL_SIZE") or "").strip()
    if not raw:
        return None
    size = int(raw)
    if size < 1:
        raise ValueError("DB_POOL_SIZE must be positive")
    return size


def _config_key(config: DatabaseConfig) -> tuple[str, int, str, str]:
    return (config.host, config.port, config.user, config.database)


class _SemaphorePoolFallback:
    """Thread-safe bounded connection fallback when psycopg_pool is not installed."""

    def __init__(self, config: DatabaseConfig, size: int) -> None:
        from threading import BoundedSemaphore

        self._config = config
        self._size = size
        self._sem = BoundedSemaphore(size)

    @contextmanager
    def connection(self) -> Iterator[Any]:
        if not self._sem.acquire(timeout=5):
            raise TimeoutError(f"Timed out waiting for PostgreSQL pool slot (limit={self._size})")
        conn = open_db_connection(self._config)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
            self._sem.release()


@lru_cache(maxsize=8)
def _crud_pool(config: DatabaseConfig, size: int):
    try:
        from psycopg_pool import ConnectionPool
    except ImportError:
        return _SemaphorePoolFallback(config, size)

    return ConnectionPool(kwargs=_postgres_options(config), min_size=0, max_size=size,
                          timeout=5, max_idle=60, open=True, check=ConnectionPool.check_connection)


def db_connection_metrics(config: DatabaseConfig) -> dict[str, Any]:
    """Return bounded pool limit, local in-use count, and live PostgreSQL active connections."""
    pool_limit = _configured_pool_size()
    with _in_use_lock:
        local_in_use = _in_use_counts.get(_config_key(config), 0)
    active_pg: Optional[int] = None
    if config.is_postgres:
        try:
            with db_connection(config) as conn:
                row = conn.execute(
                    "SELECT count(*) AS cnt FROM pg_stat_activity WHERE datname = current_database()"
                ).fetchone()
                active_pg = int(row["cnt"]) if row else 0
        except Exception:
            active_pg = None
    return {
        "database": config.database,
        "engine": config.engine,
        "pool_limit": pool_limit,
        "local_in_use": local_in_use,
        "active": active_pg if active_pg is not None else local_in_use,
    }


def open_db_connection(config: DatabaseConfig) -> Any:
    """Open a raw DB-API 2.0 connection returning dictionary rows on cursor fetch."""
    if config.is_postgres:
        import psycopg
        return psycopg.connect(**_postgres_options(config))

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


_shared_transaction = ContextVar("shared_transaction", default=None)


@contextmanager
def share_transaction(config: DatabaseConfig, conn: Any):
    """Bind repository calls on the same database to one worker transaction."""
    token = _shared_transaction.set((config, conn))
    try:
        yield
    finally:
        _shared_transaction.reset(token)


@contextmanager
def db_connection(config: DatabaseConfig) -> Iterator[Any]:
    """Context manager yielding a transactional DB connection with dict rows."""
    shared = _shared_transaction.get()
    if shared is not None and shared[0] == config:
        # A repository may catch a uniqueness violation and return HTTP 409.
        # A savepoint keeps that failure local to the repository operation.
        with shared[1].transaction():
            yield shared[1]
        return
    key = _config_key(config)
    pool_size = _configured_pool_size() if config.is_postgres else None
    if config.is_postgres and pool_size is not None:
        # Serialize first use so concurrent requests cannot create duplicate pools.
        with _pool_lock:
            pool = _crud_pool(config, pool_size)
        with pool.connection() as conn:
            with _in_use_lock:
                _in_use_counts[key] = _in_use_counts.get(key, 0) + 1
            try:
                yield conn
            finally:
                with _in_use_lock:
                    _in_use_counts[key] = max(0, _in_use_counts.get(key, 1) - 1)
        return
    conn = open_db_connection(config)
    with _in_use_lock:
        _in_use_counts[key] = _in_use_counts.get(key, 0) + 1
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        with _in_use_lock:
            _in_use_counts[key] = max(0, _in_use_counts.get(key, 1) - 1)
        conn.close()


def execute_schema_file(cur: Any, schema_path: Path) -> None:
    """Execute semicolon-separated DDL statements from a schema file."""
    schema_sql = schema_path.read_text(encoding="utf-8")
    statements = [stmt.strip() for stmt in schema_sql.split(";") if stmt.strip()]
    for stmt in statements:
        cur.execute(stmt)
