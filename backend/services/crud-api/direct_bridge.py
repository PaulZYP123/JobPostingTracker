"""Synchronous gateway dispatch with shared PostgreSQL replay protection."""
import hashlib
import json
import time
import uuid

from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction

from redis_streams import (
    AdapterStreamWorker, IDEMPOTENCY_TTL_SECONDS, StreamOperationRequest,
    StreamOperationResponse, compute_request_fingerprint, resolve_adapter_wait_timeout,
)


class DirectBridge:
    backend_name = "postgres-direct"

    def __init__(self):
        self.wait_timeout_seconds, self.gateway_deadline_seconds = resolve_adapter_wait_timeout(
            wait_timeout_seconds=None, gateway_deadline_seconds=None
        )

    def dispatch(self, *, request_id=None, **kwargs):
        rid = request_id or uuid.uuid4().hex
        req = StreamOperationRequest(request_id=rid, enqueued_at=int(time.time()), **kwargs)
        key = AdapterStreamWorker._resolve_idempotency_key(req)
        if not key or not req.idempotency_key:
            return StreamOperationResponse(rid, *self.handler(req))

        digest = hashlib.sha256(key.encode()).hexdigest()
        fingerprint = compute_request_fingerprint(req)
        with transaction.atomic(), connection.cursor() as cursor:
            # The nested write receipt locks the same digest on another connection with seed 0.
            cursor.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 1))", [digest])
            if not cursor.fetchone()[0]:
                return StreamOperationResponse(rid, 409, {
                    "error_code": "idempotency_in_progress", "retryable": True,
                }, headers={"Retry-After": "1", "X-Retryable": "true"})
            cursor.execute("DELETE FROM crud_replays WHERE expires_at <= now()")
            cursor.execute("SELECT fingerprint, status, body FROM crud_replays WHERE key=%s", [digest])
            row = cursor.fetchone()
            if row:
                if row[0] != fingerprint:
                    return StreamOperationResponse(rid, 409, {
                        "error_code": "idempotency_conflict", "retryable": False,
                    }, headers={"X-Retryable": "false"})
                return StreamOperationResponse(rid, row[1], json.loads(row[2]), replayed=True)
            status, body = self.handler(req)
            if status < 500:
                cursor.execute("""INSERT INTO crud_replays(key,fingerprint,status,body,expires_at)
                    VALUES (%s,%s,%s,%s,now()+%s * interval '1 second')""",
                    [digest, fingerprint, status, json.dumps(body, cls=DjangoJSONEncoder),
                     IDEMPOTENCY_TTL_SECONDS])
            return StreamOperationResponse(rid, status, body)
