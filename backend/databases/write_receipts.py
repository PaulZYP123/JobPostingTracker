"""Persist the result in the same PostgreSQL transaction as a CRUD mutation."""
import hashlib
from psycopg.types.json import Jsonb

from databases.db import db_connection, share_transaction


def execute_once(config, key, fingerprint, handler, request):
    # Avoid storing caller-provided keys or exposing them through pg_stat_activity.
    key_hash = hashlib.sha256(key.encode()).hexdigest()
    with db_connection(config) as conn:
        # Concurrent consumers of the same key serialize even after Redis lock expiry.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key_hash,))
        receipt = conn.execute(
            """SELECT fingerprint, status_code, response FROM stream_write_receipts
               WHERE key_hash=%s AND expires_at > now()""", (key_hash,)
        ).fetchone()
        if receipt:
            if receipt["fingerprint"] != fingerprint:
                return 409, {"error_code": "idempotency_conflict", "retryable": False}
            return receipt["status_code"], receipt["response"]

        with share_transaction(config, conn):
            status, body = handler(request)
        if 200 <= status < 300:
            conn.execute(
                """INSERT INTO stream_write_receipts(key_hash, fingerprint, status_code, response)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (key_hash) DO UPDATE SET fingerprint=excluded.fingerprint,
                     status_code=excluded.status_code, response=excluded.response,
                     expires_at=excluded.expires_at""",
                (key_hash, fingerprint, status, Jsonb(body)),
            )
            conn.execute("""DELETE FROM stream_write_receipts WHERE key_hash IN
                         (SELECT key_hash FROM stream_write_receipts WHERE expires_at <= now()
                          LIMIT 32 FOR UPDATE SKIP LOCKED)""")
        return status, body
