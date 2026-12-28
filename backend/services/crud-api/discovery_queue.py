"""A discovery operation is also its transactional Cloud Tasks outbox entry."""
import json
import logging
import os

from databases.db import db_connection

log = logging.getLogger(__name__)


def submit(key, client=None):
    from google.api_core.exceptions import AlreadyExists
    from google.cloud import tasks_v2

    parent = os.environ["DISCOVERY_QUEUE"]
    url = os.environ["DISCOVERY_URL"].rstrip("/")
    if not url.startswith("https://"):
        raise ValueError("Discovery requires HTTPS")
    client = client or tasks_v2.CloudTasksClient()
    try:
        client.create_task(parent=parent, task={
            "name": f"{parent}/tasks/{key}",
            "http_request": {
                "url": url + "/execute",
                "http_method": tasks_v2.HttpMethod.POST,
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps({"id": key}).encode(),
                "oidc_token": {"audience": url, "service_account_email": os.environ["DISCOVERY_INVOKER"]},
            },
        }, timeout=5, retry=None)
    except AlreadyExists:
        # The previous submitter may have lost the acknowledgment.
        pass


class Operations:
    def __init__(self, config):
        if not config.is_postgres:
            raise ValueError("Queued discovery requires PostgreSQL")
        self.config = config
        self.send = submit

    def migrate(self):
        with db_connection(self.config) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS discovery_operations (
                id text PRIMARY KEY, payload jsonb NOT NULL, submitted_at timestamptz,
                attempted_at timestamptz)""")
            db.execute("""CREATE INDEX IF NOT EXISTS discovery_pending
                ON discovery_operations (attempted_at NULLS FIRST, id) WHERE submitted_at IS NULL""")

    def create(self, task):
        with db_connection(self.config) as db:
            db.execute("""INSERT INTO discovery_operations(id,payload) VALUES (%s,%s)
                          ON CONFLICT DO NOTHING""", (task["id"], json.dumps(task)))
        existing = self.get(task["id"])
        if any(existing[k] != task[k] for k in ("user_id", "name", "url")):
            return False
        self.dispatch(task["id"])
        return True

    def get(self, key):
        with db_connection(self.config) as db:
            row = db.execute("SELECT payload FROM discovery_operations WHERE id=%s", (key,)).fetchone()
            return row["payload"] if row else None

    def save(self, task):
        with db_connection(self.config) as db:
            db.execute("UPDATE discovery_operations SET payload=%s WHERE id=%s",
                       (json.dumps(task), task["id"]))

    def dispatch(self, key):
        with db_connection(self.config) as db:
            row = db.execute("""SELECT id FROM discovery_operations WHERE id=%s
                AND submitted_at IS NULL FOR UPDATE SKIP LOCKED""", (key,)).fetchone()
            if not row:
                return False
            try:
                self.send(key)
            except Exception:
                log.exception("Discovery submission pending for %s", key)
                db.execute("UPDATE discovery_operations SET attempted_at=now() WHERE id=%s", (key,))
                return False
            db.execute("UPDATE discovery_operations SET submitted_at=now() WHERE id=%s", (key,))
            return True

    def sweep(self):
        with db_connection(self.config) as db:
            rows = db.execute("""SELECT id FROM discovery_operations WHERE submitted_at IS NULL
                ORDER BY attempted_at NULLS FIRST, id LIMIT 40""").fetchall()
        return sum(self.dispatch(row["id"]) for row in rows)

    def execute(self, key, run):
        # A crashed worker releases its lock. Processing can resume on redelivery.
        with db_connection(self.config) as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
            task = self.get(key)
            if task and task["status"] in ("Queued", "Processing"):
                run(key)
