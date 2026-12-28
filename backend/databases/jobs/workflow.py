"""PostgreSQL crawl persistence. Workers use one fresh lease token per batch."""
from typing import Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from databases.db import DatabaseConfig, db_connection


class CrawlWorkflow:
    def __init__(self, config: DatabaseConfig):
        if not config.is_postgres:
            raise ValueError("V6 crawl workflows require PostgreSQL")
        self.config = config
        self._owner = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        # Normal completion removes or expires the lease transactionally.
        # Leave resumable checkpoints intact, including after unexpected errors.
        if self._owner is not None:
            with db_connection(self.config) as conn:
                conn.execute("""UPDATE company_leases SET expires_at='-infinity'
                                WHERE owner=%s AND expires_at > clock_timestamp()""", (self._owner,))

    def pin_active(self, token, version):
        with db_connection(self.config) as conn:
            return bool(conn.execute(
                """UPDATE crawl_runs r SET blueprint_version=%s
                   FROM company_leases l JOIN blueprints b ON b.company_id=l.company_id
                   WHERE l.owner=%s AND l.expires_at>clock_timestamp() AND r.id=l.run_id
                     AND b.version=%s AND b.status='active' AND r.status='running'
                     AND (r.blueprint_version IS NULL OR r.blueprint_version=b.version)""",
                (version, token, version),
            ).rowcount)

    def active_count(self, company_id: str) -> int:
        with db_connection(self.config) as conn:
            return conn.execute(
                "SELECT count(*) AS n FROM jobs WHERE company_id=%s AND is_active", (company_id,)
            ).fetchone()["n"]

    def get_active_lease(self, company_id: str) -> dict[str, Any] | None:
        """Return the unexpired lease row for a company, or None if unlocked."""
        with db_connection(self.config) as conn:
            return conn.execute(
                """SELECT company_id, run_id, owner, expires_at
                   FROM company_leases
                   WHERE company_id=%s AND expires_at > clock_timestamp()""",
                (company_id,),
            ).fetchone()

    def list_browser_company_ids(self) -> set[str]:
        """Return company IDs whose active blueprint requires Chromium rendering."""
        with db_connection(self.config) as conn:
            rows = conn.execute(
                """SELECT company_id FROM blueprints
                   WHERE status='active' AND (blueprint_json->>'render') = 'true'"""
            ).fetchall()
        return {row["company_id"] for row in rows}

    def save_blueprint(self, company_id: str, version: int, rules: dict, *, active=False) -> int:
        with db_connection(self.config) as conn:
            return conn.execute(
                """INSERT INTO blueprints (company_id, version, blueprint_json, status)
                   VALUES (%s,%s,%s,%s) RETURNING blueprint_id""",
                (company_id, version, Jsonb(rules), "active" if active else "candidate"),
            ).fetchone()["blueprint_id"]

    def current_rule(self, company_id):
        with db_connection(self.config) as conn:
            return conn.execute(
                """SELECT version, blueprint_json, status FROM blueprints
                   WHERE company_id=%s AND status IN ('active','failed')
                   ORDER BY (status='active') DESC, version DESC LIMIT 1""", (company_id,),
            ).fetchone()

    def get_blueprint(self, company_id: str, version: int):
        with db_connection(self.config) as conn:
            return conn.execute(
                """SELECT version, blueprint_json, status, fail_count FROM blueprints
                   WHERE company_id=%s AND version=%s""", (company_id, version),
            ).fetchone()

    def list_blueprints(self, company_id: str) -> list[dict[str, Any]]:
        with db_connection(self.config) as conn:
            return conn.execute(
                """SELECT blueprint_id, company_id, version, blueprint_json, status, fail_count
                   FROM blueprints WHERE company_id=%s ORDER BY version ASC""",
                (company_id,),
            ).fetchall()

    def deactivate_blueprint(self, company_id: str, version: int) -> bool:
        """Retire an active blueprint version to 'inactive', retaining it for rollback."""
        with db_connection(self.config) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (company_id,))
            updated = conn.execute(
                """UPDATE blueprints SET status='inactive'
                   WHERE company_id=%s AND version=%s AND status IN ('active', 'candidate')""",
                (company_id, version),
            )
            return bool(updated.rowcount)

    def claim_discovery(
        self,
        company_id: str,
        run_id: str,
        *,
        ttl: int,
        company_name: str = "",
        career_url: str = "",
    ) -> UUID | None:
        """Acquire a company lease for blueprint discovery/repair before an active version exists."""
        if ttl <= 0:
            raise ValueError("ttl must be positive")
        with db_connection(self.config) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (company_id,))
            current = conn.execute(
                """SELECT run_id, expires_at > clock_timestamp() AS busy FROM company_leases
                   WHERE company_id=%s FOR UPDATE""",
                (company_id,),
            ).fetchone()
            if current and current["busy"]:
                return None
            inserted = conn.execute(
                """INSERT INTO crawl_runs
                   (id, company_id, company_name, career_url, blueprint_version, status, started_at)
                   VALUES (%s, %s, %s, %s, NULL, 'running', floor(extract(epoch from now())))
                   ON CONFLICT (id) DO UPDATE SET id=excluded.id
                   WHERE crawl_runs.company_id=excluded.company_id AND crawl_runs.status='running'
                     AND crawl_runs.batch_number=0 AND crawl_runs.checkpoint IS NULL""",
                (run_id, company_id, company_name, career_url),
            )
            if not inserted.rowcount:
                return None
            if current and current["run_id"] != run_id:
                conn.execute(
                    """UPDATE crawl_runs SET status='failed', finished_at=floor(extract(epoch from now())),
                       error_message='Superseded after lease expiry'
                       WHERE id=%s AND status='running'""",
                    (current["run_id"],),
                )
            conn.execute(
                """UPDATE pending_work SET submitted_at=COALESCE(submitted_at, now())
                   WHERE operation_id=%s AND batch_number=0""",
                (run_id,),
            )
            token = uuid4()
            conn.execute(
                """INSERT INTO company_leases (company_id, run_id, owner, expires_at)
                   VALUES (%s, %s, %s, clock_timestamp() + make_interval(secs => %s))
                   ON CONFLICT (company_id) DO UPDATE SET run_id=excluded.run_id,
                   owner=excluded.owner, expires_at=excluded.expires_at""",
                (company_id, run_id, token, ttl),
            )
            self._owner = token
            return token

    def commit_discovered(
        self,
        token: UUID,
        rules: dict[str, Any],
        jobs: list[dict[str, Any]],
        *,
        next_request: dict | None = None,
        outcome: str | None = None,
        error: str | None = None,
        promote: bool = True,
    ) -> int | None:
        """Atomically store (and optionally activate) a blueprint and persist its dry-run staged results."""
        if sum((next_request is not None, outcome is not None)) != 1:
            raise ValueError("Supply either next_request or outcome")
        with db_connection(self.config) as conn:
            owner_row = conn.execute(
                "SELECT company_id, run_id FROM company_leases WHERE owner=%s",
                (token,),
            ).fetchone()
            if not owner_row:
                return None
            company_id = owner_row["company_id"]
            # Preserve global lock ordering: advisory lock -> company_leases -> crawl_runs -> blueprints
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (company_id,))
            lease = conn.execute(
                """SELECT run_id FROM company_leases WHERE owner=%s
                   AND expires_at > clock_timestamp() FOR UPDATE""",
                (token,),
            ).fetchone()
            if not lease:
                return None
            run_id = lease["run_id"]
            next_ver = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM blueprints WHERE company_id=%s",
                (company_id,),
            ).fetchone()["v"]
            if promote:
                conn.execute(
                    "UPDATE blueprints SET status='inactive' WHERE company_id=%s AND status='active'",
                    (company_id,),
                )
            conn.execute(
                """INSERT INTO blueprints (company_id, version, blueprint_json, status)
                   VALUES (%s, %s, %s, %s)""",
                (company_id, next_ver, Jsonb(rules), "active" if promote else "candidate"),
            )
            status = {
                None: "running",
                "INVALID": "failed",
                "PARTIAL": "partial",
                "COMPLETE": "completed",
                "CONFIRMED_EMPTY": "completed",
            }[outcome]
            updated = conn.execute(
                """UPDATE crawl_runs SET blueprint_version=%s, batch_number=batch_number+1,
                   checkpoint=%s, verification_status=%s, status=%s, error_message=%s,
                   finished_at=CASE WHEN %s THEN floor(extract(epoch from now())) END
                   WHERE id=%s AND batch_number=0 AND status='running'""",
                (
                    next_ver,
                    Jsonb(next_request) if next_request is not None else None,
                    outcome,
                    status,
                    error,
                    status != "running",
                    run_id,
                ),
            )
            if not updated.rowcount:
                conn.rollback()
                return None
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO staged_jobs (run_id, canonical_url, payload) VALUES (%s, %s, %s)
                       ON CONFLICT (run_id, canonical_url) DO UPDATE SET payload=excluded.payload""",
                    [(run_id, job["canonical_url"], Jsonb(job)) for job in jobs],
                )
            if next_request is not None:
                conn.execute(
                    """INSERT INTO pending_work (operation_id, batch_number, request)
                       VALUES (%s, 1, %s)""",
                    (run_id, Jsonb(next_request)),
                )
            release = (
                "DELETE FROM company_leases"
                if status != "running"
                else "UPDATE company_leases SET expires_at='-infinity'"
            )
            released = conn.execute(
                release + " WHERE owner=%s AND expires_at > clock_timestamp()",
                (token,),
            )
            if not released.rowcount:
                conn.rollback()
                return None
            return int(next_ver)

    def handoff_candidate_batch(
        self,
        token: UUID,
        *,
        candidate_version: int,
        jobs: list[dict[str, Any]],
        next_request: dict[str, Any],
    ) -> bool:
        """Bind a discovery crawl run to an existing candidate blueprint version and hand off batch 1."""
        with db_connection(self.config) as conn:
            owner_row = conn.execute(
                "SELECT company_id, run_id FROM company_leases WHERE owner=%s",
                (token,),
            ).fetchone()
            if not owner_row:
                return False
            company_id = owner_row["company_id"]
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (company_id,))
            lease = conn.execute(
                """SELECT run_id FROM company_leases WHERE owner=%s
                   AND expires_at > clock_timestamp() FOR UPDATE""",
                (token,),
            ).fetchone()
            if not lease:
                return False
            run_id = lease["run_id"]
            bp = conn.execute(
                "SELECT status FROM blueprints WHERE company_id=%s AND version=%s",
                (company_id, candidate_version),
            ).fetchone()
            if not bp or bp["status"] != "candidate":
                return False
            updated = conn.execute(
                """UPDATE crawl_runs SET blueprint_version=%s, batch_number=1, checkpoint=%s
                   WHERE id=%s AND batch_number=0 AND status='running'""",
                (candidate_version, Jsonb(next_request), run_id),
            )
            if not updated.rowcount:
                return False
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO staged_jobs (run_id, canonical_url, payload) VALUES (%s, %s, %s)
                       ON CONFLICT (run_id, canonical_url) DO UPDATE SET payload=excluded.payload""",
                    [(run_id, job["canonical_url"], Jsonb(job)) for job in jobs],
                )
            conn.execute(
                """INSERT INTO pending_work (operation_id, batch_number, request)
                   VALUES (%s, 1, %s)""",
                (run_id, Jsonb(next_request)),
            )
            released = conn.execute(
                "UPDATE company_leases SET expires_at='-infinity' WHERE owner=%s AND expires_at > clock_timestamp()",
                (token,),
            )
            if not released.rowcount:
                conn.rollback()
                return False
            return True

    def fail_discovery(self, token: UUID, error: str) -> bool:
        """Mark a discovery crawl_run failed and release its lease without activating any blueprint."""
        with db_connection(self.config) as conn:
            lease = conn.execute(
                """SELECT run_id FROM company_leases WHERE owner=%s
                   AND expires_at > clock_timestamp() FOR UPDATE""",
                (token,),
            ).fetchone()
            if not lease:
                return False
            conn.execute(
                """UPDATE crawl_runs SET status='failed', error_message=%s,
                   finished_at=floor(extract(epoch from now()))
                   WHERE id=%s AND status='running'""",
                (error, lease["run_id"]),
            )
            released = conn.execute(
                "DELETE FROM company_leases WHERE owner=%s AND expires_at > clock_timestamp()",
                (token,),
            )
            if not released.rowcount:
                conn.rollback()
                return False
            return True

    def get_run(self, run_id: str):
        with db_connection(self.config) as conn:
            return conn.execute(
                """SELECT id, company_id, blueprint_version, status, batch_number,
                          checkpoint, verification_status, error_message,
                          discovered_count, created_count, updated_count,
                          unchanged_count, deactivated_count, reconciled_at
                   FROM crawl_runs WHERE id=%s""", (run_id,),
            ).fetchone()

    def get_staged_jobs(self, run_id: str) -> list[dict[str, Any]]:
        with db_connection(self.config) as conn:
            rows = conn.execute(
                "SELECT payload FROM staged_jobs WHERE run_id=%s ORDER BY canonical_url",
                (run_id,),
            ).fetchall()
        return [row["payload"] for row in rows]

    def mark_work_submitted(self, run_id: str, batch_number: int) -> None:
        with db_connection(self.config) as conn:
            conn.execute(
                """UPDATE pending_work SET submitted_at=COALESCE(submitted_at, now())
                   WHERE operation_id=%s AND batch_number=%s""",
                (run_id, batch_number),
            )

    def list_unsent_work(self, limit: int = 50) -> list[dict[str, Any]]:
        with db_connection(self.config) as conn:
            return conn.execute(
                """SELECT p.operation_id, p.batch_number, p.request,
                          r.company_id, r.blueprint_version, r.career_url, r.company_name
                   FROM pending_work p
                   JOIN crawl_runs r ON r.id = p.operation_id
                   WHERE p.submitted_at IS NULL AND r.status = 'running'
                   ORDER BY p.operation_id, p.batch_number
                   LIMIT %s""", (limit,),
            ).fetchall()

    def claim(self, company_id: str, run_id: str, version: int, *, ttl: int,
              batch: int = 0, expected: dict | None = None,
              company_name: str = "", career_url: str = "") -> UUID | None:
        """Serialize claims per company, including the first claim when no row exists."""
        if ttl <= 0:
            raise ValueError("ttl must be positive")
        with db_connection(self.config) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (company_id,))
            current = conn.execute(
                """SELECT run_id, expires_at > clock_timestamp() AS busy FROM company_leases
                   WHERE company_id=%s FOR UPDATE""", (company_id,),
            ).fetchone()
            if current and current["busy"]:
                return None
            run = conn.execute(
                """SELECT company_id, blueprint_version, status, batch_number, checkpoint FROM crawl_runs
                   WHERE id=%s FOR UPDATE""", (run_id,),
            ).fetchone()
            if run:
                if (run["company_id"] != company_id or run["blueprint_version"] != version
                        or run["status"] != "running" or run["batch_number"] != batch
                        or run["checkpoint"] != expected):
                    return None
            else:
                if batch != 0 or expected is not None:
                    return None
                inserted = conn.execute(
                    """INSERT INTO crawl_runs
                       (id,company_id,company_name,career_url,blueprint_version,status,started_at)
                       SELECT %s,company_id,%s,%s,version,'running',floor(extract(epoch from now()))
                       FROM blueprints WHERE company_id=%s AND version=%s AND status='active'
                       ON CONFLICT (id) DO NOTHING""",
                    (run_id, company_name, career_url, company_id, version),
                )
                if not inserted.rowcount:
                    return None
            if current and current["run_id"] != run_id:
                conn.execute(
                    """UPDATE crawl_runs SET status='failed', finished_at=floor(extract(epoch from now())),
                       error_message='Superseded after lease expiry'
                       WHERE id=%s AND status='running'""", (current["run_id"],),
                )
            # Receipt proves dispatch even if the enqueuer crashed before recording it.
            conn.execute(
                """UPDATE pending_work SET submitted_at=COALESCE(submitted_at, now())
                   WHERE operation_id=%s AND batch_number=%s""", (run_id, batch),
            )
            token = uuid4()
            conn.execute(
                """INSERT INTO company_leases (company_id,run_id,owner,expires_at)
                   VALUES (%s,%s,%s,clock_timestamp()+make_interval(secs => %s))
                   ON CONFLICT (company_id) DO UPDATE SET run_id=excluded.run_id,
                   owner=excluded.owner, expires_at=excluded.expires_at""",
                (company_id, run_id, token, ttl),
            )
            self._owner = token
            return token

    def advance(self, token: UUID, batch: int, expected: dict | None, jobs: list[dict[str, Any]],
                *, next_request: dict | None = None, outcome: str | None = None,
                staged_only: bool = False, error: str | None = None,
                invalid_rule: bool = False) -> bool:
        """Atomically persist a continuation or terminal result. Reject stale deliveries."""
        if sum((next_request is not None, outcome is not None, staged_only)) != 1:
            raise ValueError("Supply exactly one batch disposition")
        with db_connection(self.config) as conn:
            lease = conn.execute(
                """SELECT run_id FROM company_leases WHERE owner=%s
                   AND expires_at > clock_timestamp() FOR UPDATE""", (token,),
            ).fetchone()
            if not lease:
                return False
            run_id = lease["run_id"]
            status = {None: "running", "INVALID": "failed", "PARTIAL": "partial",
                      "COMPLETE": "completed", "CONFIRMED_EMPTY": "completed"}[outcome]
            if staged_only:
                status = "failed" if error else "partial"
            updated = conn.execute(
                """UPDATE crawl_runs SET batch_number=batch_number+1, checkpoint=%s,
                   verification_status=%s, status=%s, error_message=%s,
                   finished_at=CASE WHEN %s THEN floor(extract(epoch from now())) END
                   WHERE id=%s AND batch_number=%s AND checkpoint IS NOT DISTINCT FROM %s
                   AND status='running'""",
                (Jsonb(next_request) if next_request is not None else None, outcome, status,
                 error, status != "running", run_id, batch, Jsonb(expected) if expected is not None else None),
            )
            if not updated.rowcount:
                return False
            if invalid_rule:
                conn.execute(
                    """UPDATE blueprints b SET fail_count=fail_count+1,
                       status=CASE WHEN fail_count+1>3 THEN 'failed' ELSE b.status END
                       FROM crawl_runs r WHERE r.id=%s AND b.company_id=r.company_id
                       AND b.version=r.blueprint_version AND b.status='active'""", (run_id,),
                )
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO staged_jobs (run_id,canonical_url,payload) VALUES (%s,%s,%s)
                       ON CONFLICT (run_id,canonical_url) DO UPDATE SET payload=excluded.payload""",
                    [(run_id, job["canonical_url"], Jsonb(job)) for job in jobs],
                )
            if next_request is not None:
                conn.execute(
                    """INSERT INTO pending_work (operation_id,batch_number,request)
                       VALUES (%s,%s,%s)""", (run_id, batch + 1, Jsonb(next_request)),
                )
            # Retain the run pointer on handoff so a later replacement can fence it.
            release = ("DELETE FROM company_leases" if status != "running" else
                       "UPDATE company_leases SET expires_at='-infinity'")
            released = conn.execute(
                release + " WHERE owner=%s AND expires_at > clock_timestamp()",
                (token,),
            )
            if not released.rowcount:
                conn.rollback()
                return False
            return True

    def handoff_to_browser(
        self,
        token: UUID,
        batch: int,
        expected: dict | None,
        request_payload: dict[str, Any],
    ) -> bool:
        """Atomically record a browser-worker handoff in pending_work and release the company lease."""
        with db_connection(self.config) as conn:
            lease = conn.execute(
                """SELECT run_id FROM company_leases WHERE owner=%s
                   AND expires_at > clock_timestamp() FOR UPDATE""",
                (token,),
            ).fetchone()
            if not lease:
                return False
            run_id = lease["run_id"]
            run = conn.execute(
                """SELECT id FROM crawl_runs
                   WHERE id=%s AND batch_number=%s AND checkpoint IS NOT DISTINCT FROM %s
                     AND status='running' FOR UPDATE""",
                (run_id, batch, Jsonb(expected) if expected is not None else None),
            ).fetchone()
            if not run:
                return False
            payload = {**request_payload, "target_queue": "crawl_browser"}
            conn.execute(
                """INSERT INTO pending_work (operation_id, batch_number, request, submitted_at)
                   VALUES (%s, %s, %s, NULL)
                   ON CONFLICT (operation_id, batch_number) DO UPDATE
                   SET request=excluded.request, submitted_at=NULL""",
                (run_id, batch, Jsonb(payload)),
            )
            released = conn.execute(
                "UPDATE company_leases SET expires_at='-infinity' WHERE owner=%s AND expires_at > clock_timestamp()",
                (token,),
            )
            if not released.rowcount:
                conn.rollback()
                return False
            return True
