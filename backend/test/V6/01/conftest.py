"""Start a private socket-only PostgreSQL server, never the configured application DB."""
import os
from pathlib import Path
import subprocess

import pytest

from databases.db import DatabaseConfig, db_connection

HERE = Path(__file__).parent
BACKEND = HERE.parents[2]


@pytest.fixture
def config(cluster, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("PG"):
            monkeypatch.delenv(key)
    env = dict(os.environ, PGHOST=cluster, PGUSER="tester", PGPORT="5432")
    subprocess.run(["createdb", "rehearsal"], env=env, check=True)
    cfg = DatabaseConfig(cluster, 5432, "tester", "", "rehearsal", "postgres")
    try:
        with db_connection(cfg) as conn:
            for service in ("databases/users", "databases/subscriptions", "databases/jobs",
                            "services/scheduler"):
                conn.execute((BACKEND / service / "schema.postgres.sql").read_text())
            conn.execute((HERE / "v5.sql").read_text())
        yield cfg
    finally:
        subprocess.run(["dropdb", "rehearsal"], env=env, check=True)
