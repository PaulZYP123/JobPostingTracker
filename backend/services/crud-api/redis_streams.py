"""Redis Request & Response Streams bridge and worker for the V5 Django HTTP Adapter.

Architecture (docs/V5 (second sprint)/architecture.md & docs/V5 (second sprint)/v5_redis_streams_and_cloud_tasks.md):
- The Django HTTP adapter publishes queued operations with a `request_id` to a Redis
  request stream (`jobalerts:adapter:requests`).
- Backend stream workers consume from a Redis consumer group (`jobalerts-adapter-workers`),
  recover stalled pending entries via `XAUTOCLAIM`, execute operations concurrently
  (allowing out-of-order completion), enforce distributed at-most-once write idempotency
  via atomic Redis `SET NX EX` + SHA-256 request fingerprinting, and publish correlated
  results with the same `request_id` to a separate Redis response stream
  (`jobalerts:adapter:responses`).
- Waiting HTTP callers perform non-destructive `XREAD BLOCK` fan-out reads on the response
  stream from a cursor captured prior to `XADD`, returning their exact correlated response
  or timing out cleanly (`504`) strictly below Google Cloud API Gateway's `30.0 s` deadline.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Optional, Protocol


DEFAULT_REQUEST_STREAM = "jobalerts:adapter:requests"
DEFAULT_RESPONSE_STREAM = "jobalerts:adapter:responses"
DEFAULT_CONSUMER_GROUP = "jobalerts-adapter-workers"
DEFAULT_GATEWAY_DEADLINE_SECONDS = 30.0  # Matches x-google-backend.deadline in openapi.yaml
DEFAULT_WAIT_TIMEOUT_SECONDS = 25.0  # Strictly below API Gateway's 30.0s deadline
MIN_TIMEOUT_SAFETY_MARGIN_SECONDS = 1.0
DEFAULT_CLAIM_MIN_IDLE_MS = 30000
DEFAULT_CLAIM_INTERVAL_SECONDS = 5.0
IDEMPOTENCY_TTL_SECONDS = 86400
IDEMPOTENCY_LOCK_TTL_SECONDS = 60
IDEMPOTENCY_INFLIGHT_WAIT_SECONDS = 2.0


def resolve_adapter_wait_timeout(
    wait_timeout_seconds: Optional[float] = None,
    gateway_deadline_seconds: Optional[float] = None,
) -> tuple[float, float]:
    """Resolve (wait_timeout, gateway_deadline), guaranteeing wait_timeout < gateway_deadline."""
    gateway_deadline = (
        float(gateway_deadline_seconds)
        if gateway_deadline_seconds is not None
        else float(
            os.getenv("GATEWAY_DEADLINE_SECONDS", str(DEFAULT_GATEWAY_DEADLINE_SECONDS))
        )
    )
    if gateway_deadline <= 0:
        raise ValueError("gateway_deadline_seconds must be positive")

    requested_timeout = (
        float(wait_timeout_seconds)
        if wait_timeout_seconds is not None
        else float(
            os.getenv("ADAPTER_WAIT_TIMEOUT_SECONDS", str(DEFAULT_WAIT_TIMEOUT_SECONDS))
        )
    )
    if requested_timeout <= 0:
        raise ValueError("wait_timeout_seconds must be positive")

    max_safe_timeout = (
        gateway_deadline - MIN_TIMEOUT_SAFETY_MARGIN_SECONDS
        if gateway_deadline > MIN_TIMEOUT_SAFETY_MARGIN_SECONDS
        else gateway_deadline * 0.8
    )
    effective_timeout = min(requested_timeout, max_safe_timeout)
    return effective_timeout, gateway_deadline


class AdapterStreamTimeoutError(TimeoutError):
    """Raised when the Django adapter exceeds its wait timeout before receiving a response."""

    def __init__(self, message: str, *, request_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.request_id = request_id


class AdapterStreamUnavailableError(RuntimeError):
    """Raised when the Redis Streams broker is unreachable or returns a transport error."""

    def __init__(self, message: str, *, request_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.request_id = request_id


@dataclass(frozen=True)
class IdempotencyClaim:
    state: Literal["acquired", "completed", "conflict", "in_progress"]
    status_code: Optional[int] = None
    body: Any = None


@dataclass(frozen=True)
class StreamOperationRequest:
    request_id: str
    operation: str
    method: str
    path: str
    path_params: dict[str, str]
    query_params: dict[str, str]
    body: Any
    actor: dict[str, Any]
    idempotency_key: Optional[str] = None
    enqueued_at: int = 0

    def to_fields(self) -> dict[str, str]:
        return {
            "request_id": self.request_id,
            "operation": self.operation,
            "method": self.method,
            "path": self.path,
            "path_params_json": json.dumps(self.path_params, ensure_ascii=False),
            "query_params_json": json.dumps(self.query_params, ensure_ascii=False),
            "body_json": json.dumps(self.body, ensure_ascii=False),
            "actor_json": json.dumps(self.actor, ensure_ascii=False),
            "idempotency_key": self.idempotency_key or "",
            "enqueued_at": str(self.enqueued_at or int(time.time())),
        }

    @classmethod
    def from_fields(cls, fields: dict[str, str]) -> "StreamOperationRequest":
        return cls(
            request_id=fields["request_id"],
            operation=fields["operation"],
            method=fields["method"],
            path=fields["path"],
            path_params=json.loads(fields.get("path_params_json") or "{}"),
            query_params=json.loads(fields.get("query_params_json") or "{}"),
            body=json.loads(fields.get("body_json") or "null"),
            actor=json.loads(fields.get("actor_json") or "{}"),
            idempotency_key=fields.get("idempotency_key") or None,
            enqueued_at=int(fields.get("enqueued_at") or "0"),
        )


def compute_request_fingerprint(req: StreamOperationRequest) -> str:
    """Compute a deterministic SHA-256 fingerprint for idempotency payload verification."""
    canonical = json.dumps(
        {
            "actor_user_id": req.actor.get("user_id") or "",
            "is_staff": bool(req.actor.get("is_staff")),
            "operation": req.operation,
            "method": req.method.upper(),
            "path": req.path,
            "path_params": req.path_params,
            "body": req.body,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class StreamOperationResponse:
    request_id: str
    status_code: int
    body: Any
    replayed: bool = False
    headers: dict[str, str] = field(default_factory=dict)

    def to_fields(self) -> dict[str, str]:
        return {
            "request_id": self.request_id,
            "status_code": str(self.status_code),
            "body_json": json.dumps(self.body, ensure_ascii=False),
            "replayed": "1" if self.replayed else "0",
            "headers_json": json.dumps(self.headers, ensure_ascii=False),
        }

    @classmethod
    def from_fields(cls, fields: dict[str, str]) -> "StreamOperationResponse":
        raw_headers = fields.get("headers_json")
        headers = json.loads(raw_headers) if raw_headers else {}
        return cls(
            request_id=fields["request_id"],
            status_code=int(fields["status_code"]),
            body=json.loads(fields.get("body_json") or "null"),
            replayed=fields.get("replayed") == "1",
            headers=headers if isinstance(headers, dict) else {},
        )


class StreamTransport(Protocol):
    backend_name: str

    def ping(self) -> bool: ...
    def snapshot_response_cursor(self) -> str: ...
    def publish_request(self, req: StreamOperationRequest) -> str: ...
    def wait_for_response(
        self, request_id: str, *, cursor: str, timeout_seconds: float
    ) -> StreamOperationResponse: ...
    def read_worker_batch(
        self, *, consumer_name: str, block_ms: int = 500, count: int = 8
    ) -> list[tuple[str, StreamOperationRequest]]: ...
    def claim_stale_requests(
        self, *, consumer_name: str, min_idle_ms: int = DEFAULT_CLAIM_MIN_IDLE_MS, count: int = 8
    ) -> list[tuple[str, StreamOperationRequest]]: ...
    def ack_request(self, entry_id: str) -> None: ...
    def publish_response(self, resp: StreamOperationResponse) -> str: ...
    def claim_idempotency(
        self,
        idempotency_key: str,
        fingerprint: str,
        *,
        lock_ttl_seconds: int = IDEMPOTENCY_LOCK_TTL_SECONDS,
    ) -> IdempotencyClaim: ...
    def complete_idempotency(
        self,
        idempotency_key: str,
        fingerprint: str,
        status_code: int,
        body: Any,
        *,
        ttl_seconds: int = IDEMPOTENCY_TTL_SECONDS,
    ) -> None: ...
    def release_idempotency(self, idempotency_key: str) -> None: ...


class RedisStreamTransport:
    """Production Redis Streams transport using separate request and response streams."""

    backend_name = "redis_streams"

    def __init__(
        self,
        *,
        redis_url: Optional[str] = None,
        request_stream: Optional[str] = None,
        response_stream: Optional[str] = None,
        consumer_group: Optional[str] = None,
        idempotency_prefix: Optional[str] = None,
        maxlen: int = 10000,
    ) -> None:
        import redis

        self._redis_mod = redis
        self.redis_url = redis_url or os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
        self.request_stream = request_stream or os.getenv(
            "REDIS_REQUEST_STREAM", DEFAULT_REQUEST_STREAM
        )
        self.response_stream = response_stream or os.getenv(
            "REDIS_RESPONSE_STREAM", DEFAULT_RESPONSE_STREAM
        )
        self.consumer_group = consumer_group or os.getenv(
            "REDIS_CONSUMER_GROUP", DEFAULT_CONSUMER_GROUP
        )
        self.idempotency_prefix = (
            idempotency_prefix or f"{self.request_stream}:idem"
        )
        self.maxlen = int(os.getenv("REDIS_STREAM_MAXLEN", str(maxlen)))
        self._claim_cursor = "0-0"
        self._client = redis.Redis.from_url(
            self.redis_url,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=35,
        )
        self._ensure_group()

    @property
    def client(self):
        return self._client

    def _ensure_group(self) -> None:
        try:
            self._client.xgroup_create(
                self.request_stream, self.consumer_group, id="0", mkstream=True
            )
        except self._redis_mod.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def ping(self) -> bool:
        return bool(self._client.ping())

    def snapshot_response_cursor(self) -> str:
        try:
            info = self._client.xinfo_stream(self.response_stream)
            return str(info.get("last-generated-id") or "0-0")
        except self._redis_mod.ResponseError as exc:
            if "no such key" in str(exc).lower():
                return "0-0"
            raise AdapterStreamUnavailableError(
                f"Redis stream error reading response cursor: {exc}"
            ) from exc
        except self._redis_mod.RedisError as exc:
            raise AdapterStreamUnavailableError(
                f"Redis broker unavailable while preparing response stream: {exc}"
            ) from exc

    def publish_request(self, req: StreamOperationRequest) -> str:
        try:
            return str(
                self._client.xadd(
                    self.request_stream,
                    req.to_fields(),
                    maxlen=self.maxlen,
                    approximate=True,
                )
            )
        except self._redis_mod.RedisError as exc:
            raise AdapterStreamUnavailableError(
                f"Redis broker unavailable while publishing request: {exc}",
                request_id=req.request_id,
            ) from exc

    def wait_for_response(
        self, request_id: str, *, cursor: str, timeout_seconds: float
    ) -> StreamOperationResponse:
        deadline = time.monotonic() + timeout_seconds
        current_cursor = cursor
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdapterStreamTimeoutError(
                    f"Timed out after {timeout_seconds:.1f}s waiting for response stream "
                    f"correlation on request_id={request_id}",
                    request_id=request_id,
                )
            block_ms = max(10, min(1000, int(remaining * 1000)))
            try:
                entries = self._client.xread(
                    {self.response_stream: current_cursor},
                    count=50,
                    block=block_ms,
                )
            except self._redis_mod.RedisError as exc:
                raise AdapterStreamUnavailableError(
                    f"Redis broker unavailable while awaiting correlated response: {exc}",
                    request_id=request_id,
                ) from exc
            if not entries:
                continue
            for _stream_name, messages in entries:
                for entry_id, fields in messages:
                    current_cursor = entry_id
                    if fields.get("request_id") == request_id:
                        return StreamOperationResponse.from_fields(fields)

    def read_worker_batch(
        self, *, consumer_name: str, block_ms: int = 500, count: int = 8
    ) -> list[tuple[str, StreamOperationRequest]]:
        self._ensure_group()
        entries = self._client.xreadgroup(
            self.consumer_group,
            consumer_name,
            {self.request_stream: ">"},
            count=count,
            block=block_ms,
        )
        batch: list[tuple[str, StreamOperationRequest]] = []
        if not entries:
            return batch
        for _stream_name, messages in entries:
            for entry_id, fields in messages:
                batch.append((entry_id, StreamOperationRequest.from_fields(fields)))
        return batch

    def claim_stale_requests(
        self, *, consumer_name: str, min_idle_ms: int = DEFAULT_CLAIM_MIN_IDLE_MS, count: int = 8
    ) -> list[tuple[str, StreamOperationRequest]]:
        """Reclaim stalled pending entries from crashed consumers via Redis XAUTOCLAIM."""
        self._ensure_group()
        result = self._client.xautoclaim(
            self.request_stream,
            self.consumer_group,
            consumer_name,
            min_idle_time=min_idle_ms,
            start_id=self._claim_cursor,
            count=count,
        )
        # XAUTOCLAIM scans at most count * 10 entries. Continue past recent
        # entries so a stalled write deeper in the pending list is reachable.
        self._claim_cursor = result[0]
        messages = result[1] if isinstance(result, (list, tuple)) and len(result) >= 2 else []
        reclaimed: list[tuple[str, StreamOperationRequest]] = []
        for entry_id, fields in messages:
            if fields:
                reclaimed.append((entry_id, StreamOperationRequest.from_fields(fields)))
        return reclaimed

    def ack_request(self, entry_id: str) -> None:
        self._client.xack(self.request_stream, self.consumer_group, entry_id)

    def publish_response(self, resp: StreamOperationResponse) -> str:
        return str(
            self._client.xadd(
                self.response_stream,
                resp.to_fields(),
                maxlen=self.maxlen,
                approximate=True,
            )
        )

    def _idem_redis_key(self, idempotency_key: str) -> str:
        return f"{self.idempotency_prefix}:{idempotency_key}"

    def claim_idempotency(
        self,
        idempotency_key: str,
        fingerprint: str,
        *,
        lock_ttl_seconds: int = IDEMPOTENCY_LOCK_TTL_SECONDS,
    ) -> IdempotencyClaim:
        redis_key = self._idem_redis_key(idempotency_key)
        pending_payload = json.dumps(
            {"state": "in_progress", "fingerprint": fingerprint},
            ensure_ascii=False,
        )
        for _ in range(2):
            acquired = self._client.set(
                redis_key, pending_payload, nx=True, ex=lock_ttl_seconds
            )
            if acquired:
                return IdempotencyClaim(state="acquired")
            raw = self._client.get(redis_key)
            if not raw:
                continue
            parsed = json.loads(raw)
            stored_fp = parsed.get("fingerprint")
            if stored_fp and stored_fp != fingerprint:
                return IdempotencyClaim(state="conflict")
            if parsed.get("state") == "completed" or "status_code" in parsed:
                return IdempotencyClaim(
                    state="completed",
                    status_code=int(parsed["status_code"]),
                    body=parsed["body"],
                )
            return IdempotencyClaim(state="in_progress")
        return IdempotencyClaim(state="in_progress")

    def complete_idempotency(
        self,
        idempotency_key: str,
        fingerprint: str,
        status_code: int,
        body: Any,
        *,
        ttl_seconds: int = IDEMPOTENCY_TTL_SECONDS,
    ) -> None:
        self._client.set(
            self._idem_redis_key(idempotency_key),
            json.dumps(
                {
                    "state": "completed",
                    "fingerprint": fingerprint,
                    "status_code": status_code,
                    "body": body,
                },
                ensure_ascii=False,
            ),
            ex=ttl_seconds,
        )

    def release_idempotency(self, idempotency_key: str) -> None:
        self._client.delete(self._idem_redis_key(idempotency_key))

    def clear_namespace(self) -> None:
        """Delete this transport's streams and idempotency keys (used in isolated test teardown)."""
        keys = [self.request_stream, self.response_stream]
        for k in self._client.scan_iter(match=f"{self.idempotency_prefix}:*"):
            keys.append(k)
        if keys:
            self._client.delete(*keys)


class InMemoryStreamTransport:
    """In-memory request/response stream implementation for isolated unit tests."""

    backend_name = "memory_streams"

    def __init__(self) -> None:
        self._lock = threading.Condition()
        self._req_seq = 0
        self._resp_seq = 0
        self._requests: list[tuple[str, StreamOperationRequest]] = []
        self._req_cursor = 0
        self._pending: dict[str, tuple[float, StreamOperationRequest]] = {}
        self._responses: list[tuple[int, StreamOperationResponse]] = []
        self._idem: dict[str, dict[str, Any]] = {}

    def ping(self) -> bool:
        return True

    def snapshot_response_cursor(self) -> str:
        with self._lock:
            return str(self._resp_seq)

    def publish_request(self, req: StreamOperationRequest) -> str:
        with self._lock:
            self._req_seq += 1
            entry_id = f"{self._req_seq}-0"
            self._requests.append((entry_id, req))
            self._lock.notify_all()
            return entry_id

    def wait_for_response(
        self, request_id: str, *, cursor: str, timeout_seconds: float
    ) -> StreamOperationResponse:
        deadline = time.monotonic() + timeout_seconds
        seen_seq = int(cursor.split("-", 1)[0]) if cursor and cursor != "0-0" else 0
        with self._lock:
            while True:
                for seq, resp in self._responses:
                    if seq > seen_seq:
                        seen_seq = seq
                        if resp.request_id == request_id:
                            return resp
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdapterStreamTimeoutError(
                        f"Timed out after {timeout_seconds:.1f}s waiting for request_id={request_id}",
                        request_id=request_id,
                    )
                self._lock.wait(timeout=min(0.25, remaining))

    def read_worker_batch(
        self, *, consumer_name: str, block_ms: int = 500, count: int = 8
    ) -> list[tuple[str, StreamOperationRequest]]:
        with self._lock:
            if self._req_cursor >= len(self._requests):
                self._lock.wait(timeout=block_ms / 1000.0)
            batch = self._requests[self._req_cursor : self._req_cursor + count]
            self._req_cursor += len(batch)
            now = time.monotonic()
            for entry_id, req in batch:
                self._pending[entry_id] = (now, req)
            return batch

    def claim_stale_requests(
        self, *, consumer_name: str, min_idle_ms: int = DEFAULT_CLAIM_MIN_IDLE_MS, count: int = 8
    ) -> list[tuple[str, StreamOperationRequest]]:
        with self._lock:
            now = time.monotonic()
            cutoff = min_idle_ms / 1000.0
            reclaimed: list[tuple[str, StreamOperationRequest]] = []
            for entry_id, (claimed_at, req) in list(self._pending.items()):
                if (now - claimed_at) >= cutoff:
                    self._pending[entry_id] = (now, req)
                    reclaimed.append((entry_id, req))
                    if len(reclaimed) >= count:
                        break
            return reclaimed

    def ack_request(self, entry_id: str) -> None:
        with self._lock:
            self._pending.pop(entry_id, None)

    def publish_response(self, resp: StreamOperationResponse) -> str:
        with self._lock:
            self._resp_seq += 1
            self._responses.append((self._resp_seq, resp))
            self._lock.notify_all()
            return f"{self._resp_seq}-0"

    def claim_idempotency(
        self,
        idempotency_key: str,
        fingerprint: str,
        *,
        lock_ttl_seconds: int = IDEMPOTENCY_LOCK_TTL_SECONDS,
    ) -> IdempotencyClaim:
        now = time.monotonic()
        with self._lock:
            existing = self._idem.get(idempotency_key)
            if existing is not None and existing["expires_at"] <= now:
                self._idem.pop(idempotency_key, None)
                existing = None
            if existing is None:
                self._idem[idempotency_key] = {
                    "state": "in_progress",
                    "fingerprint": fingerprint,
                    "expires_at": now + lock_ttl_seconds,
                }
                return IdempotencyClaim(state="acquired")
            if existing["fingerprint"] != fingerprint:
                return IdempotencyClaim(state="conflict")
            if existing["state"] == "completed":
                return IdempotencyClaim(
                    state="completed",
                    status_code=int(existing["status_code"]),
                    body=existing["body"],
                )
            return IdempotencyClaim(state="in_progress")

    def complete_idempotency(
        self,
        idempotency_key: str,
        fingerprint: str,
        status_code: int,
        body: Any,
        *,
        ttl_seconds: int = IDEMPOTENCY_TTL_SECONDS,
    ) -> None:
        with self._lock:
            self._idem[idempotency_key] = {
                "state": "completed",
                "fingerprint": fingerprint,
                "status_code": status_code,
                "body": body,
                "expires_at": time.monotonic() + ttl_seconds,
            }

    def release_idempotency(self, idempotency_key: str) -> None:
        with self._lock:
            self._idem.pop(idempotency_key, None)


RequestHandlerFn = Callable[[StreamOperationRequest], tuple[int, Any]]


class AdapterStreamWorker:
    """Concurrent consumer worker reading from request stream and publishing to response stream."""

    def __init__(
        self,
        *,
        transport: StreamTransport,
        handler: RequestHandlerFn,
        max_workers: int = 4,
        consumer_name: Optional[str] = None,
        claim_min_idle_ms: Optional[int] = None,
        claim_interval_seconds: Optional[float] = None,
        inflight_wait_seconds: float = IDEMPOTENCY_INFLIGHT_WAIT_SECONDS,
    ) -> None:
        self.transport = transport
        self.handler = handler
        self.max_workers = max_workers
        self.consumer_name = consumer_name or f"worker-{uuid.uuid4().hex[:8]}"
        self.claim_min_idle_ms = (
            claim_min_idle_ms
            if claim_min_idle_ms is not None
            else int(os.getenv("REDIS_CLAIM_MIN_IDLE_MS", str(DEFAULT_CLAIM_MIN_IDLE_MS)))
        )
        self.claim_interval_seconds = (
            claim_interval_seconds
            if claim_interval_seconds is not None
            else float(
                os.getenv("REDIS_CLAIM_INTERVAL_SECONDS", str(DEFAULT_CLAIM_INTERVAL_SECONDS))
            )
        )
        self.inflight_wait_seconds = inflight_wait_seconds
        self._stop = threading.Event()
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="redis-stream-worker"
        )
        self._loop_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._loop_thread is not None and self._loop_thread.is_alive():
            return
        self._stop.clear()
        self._loop_thread = threading.Thread(
            target=self._run_loop,
            name=f"stream-poller-{self.consumer_name}",
            daemon=True,
        )
        self._loop_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=2.0)
        self._executor.shutdown(wait=False)

    def _run_loop(self) -> None:
        next_claim_at = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= next_claim_at:
                next_claim_at = now + self.claim_interval_seconds
                try:
                    reclaimed = self.transport.claim_stale_requests(
                        consumer_name=self.consumer_name,
                        min_idle_ms=self.claim_min_idle_ms,
                        count=self.max_workers,
                    )
                    for entry_id, req in reclaimed:
                        fut: Future[None] = self._executor.submit(
                            self._process_one, entry_id, req, reclaimed=True
                        )
                        del fut
                except Exception as exc:
                    print(f"[adapter-stream-worker] xautoclaim error: {exc}", flush=True)

            try:
                batch = self.transport.read_worker_batch(
                    consumer_name=self.consumer_name,
                    block_ms=400,
                    count=self.max_workers * 2,
                )
            except Exception as exc:
                print(f"[adapter-stream-worker] read error: {exc}", flush=True)
                self._stop.wait(0.5)
                continue

            for entry_id, req in batch:
                fut = self._executor.submit(self._process_one, entry_id, req)
                del fut

    @staticmethod
    def _resolve_idempotency_key(req: StreamOperationRequest) -> Optional[str]:
        if req.method.upper() not in ("POST", "PATCH", "PUT", "DELETE"):
            return None
        actor_scope = (
            str(req.actor.get("user_id"))
            if req.actor.get("user_id")
            else ("staff" if req.actor.get("is_staff") else "anon")
        )
        if req.idempotency_key:
            return f"client:{actor_scope}:{req.method.upper()}:{req.path}:{req.idempotency_key}"
        # Fallback stream-level key ensures XAUTOCLAIM redelivery of the same request_id
        # after a consumer crash never duplicates write side effects.
        return f"stream:{req.request_id}"

    def _process_one(self, entry_id: str, req: StreamOperationRequest, *, reclaimed: bool = False) -> None:
        idem_key = self._resolve_idempotency_key(req)
        fingerprint = compute_request_fingerprint(req) if idem_key else ""
        extra_headers: dict[str, str] = {}

        try:
            if idem_key:
                claim = self.transport.claim_idempotency(idem_key, fingerprint)
                if claim.state == "in_progress":
                    if reclaimed:
                        # Never acknowledge a crashed consumer's only copy before
                        # its Redis lease expires. The next claim can recover it.
                        return
                    # Brief wait for concurrent identical write so callers receive a seamless replay
                    wait_until = time.monotonic() + self.inflight_wait_seconds
                    while claim.state == "in_progress" and time.monotonic() < wait_until:
                        time.sleep(0.05)
                        claim = self.transport.claim_idempotency(idem_key, fingerprint)

                if claim.state == "completed":
                    self.transport.publish_response(
                        StreamOperationResponse(
                            request_id=req.request_id,
                            status_code=int(claim.status_code or 200),
                            body=claim.body,
                            replayed=True,
                        )
                    )
                    self.transport.ack_request(entry_id)
                    return

                if claim.state == "conflict":
                    self.transport.publish_response(
                        StreamOperationResponse(
                            request_id=req.request_id,
                            status_code=409,
                            body={
                                "detail": "X-Idempotency-Key was already used with a different request payload.",
                                "error_code": "idempotency_conflict",
                                "retryable": False,
                                "request_id": req.request_id,
                            },
                            replayed=False,
                            headers={"X-Retryable": "false"},
                        )
                    )
                    self.transport.ack_request(entry_id)
                    return

                if claim.state == "in_progress":
                    self.transport.publish_response(
                        StreamOperationResponse(
                            request_id=req.request_id,
                            status_code=409,
                            body={
                                "detail": "A write with this X-Idempotency-Key is currently in progress; retry shortly.",
                                "error_code": "idempotency_in_progress",
                                "retryable": True,
                                "request_id": req.request_id,
                            },
                            replayed=False,
                            headers={"Retry-After": "1", "X-Retryable": "true"},
                        )
                    )
                    self.transport.ack_request(entry_id)
                    return

                # Acquired atomic claim: execute handler once
                try:
                    status_code, body = self.handler(req)
                except Exception:
                    self.transport.release_idempotency(idem_key)
                    raise

                if status_code < 500:
                    self.transport.complete_idempotency(
                        idem_key, fingerprint, status_code, body
                    )
                else:
                    # Never cache 5xx transient failures so retries can succeed
                    self.transport.release_idempotency(idem_key)
                    extra_headers["X-Retryable"] = "true"
            else:
                status_code, body = self.handler(req)
        except Exception as exc:
            status_code = 500
            body = {
                "detail": f"Backend stream worker error: {exc}",
                "error_code": "backend_worker_error",
                "retryable": True,
                "request_id": req.request_id,
            }
            extra_headers["X-Retryable"] = "true"
            extra_headers["Retry-After"] = "2"

        self.transport.publish_response(
            StreamOperationResponse(
                request_id=req.request_id,
                status_code=status_code,
                body=body,
                replayed=False,
                headers=extra_headers,
            )
        )
        self.transport.ack_request(entry_id)


class RedisStreamBridge:
    """Publishes HTTP requests onto the request stream and awaits correlated responses."""

    def __init__(
        self,
        *,
        transport: StreamTransport,
        wait_timeout_seconds: Optional[float] = None,
        gateway_deadline_seconds: Optional[float] = None,
    ) -> None:
        self.transport = transport
        self.wait_timeout_seconds, self.gateway_deadline_seconds = (
            resolve_adapter_wait_timeout(
                wait_timeout_seconds=wait_timeout_seconds,
                gateway_deadline_seconds=gateway_deadline_seconds,
            )
        )

    def dispatch(
        self,
        *,
        operation: str,
        method: str,
        path: str,
        path_params: Optional[dict[str, str]] = None,
        query_params: Optional[dict[str, str]] = None,
        body: Any = None,
        actor: Optional[dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> StreamOperationResponse:
        resolved_id = request_id or f"req_{uuid.uuid4().hex}"
        try:
            cursor = self.transport.snapshot_response_cursor()
        except AdapterStreamUnavailableError as exc:
            raise AdapterStreamUnavailableError(str(exc), request_id=resolved_id) from exc

        req = StreamOperationRequest(
            request_id=resolved_id,
            operation=operation,
            method=method.upper(),
            path=path,
            path_params=dict(path_params or {}),
            query_params=dict(query_params or {}),
            body=body,
            actor=dict(actor or {}),
            idempotency_key=idempotency_key,
            enqueued_at=int(time.time()),
        )
        self.transport.publish_request(req)
        return self.transport.wait_for_response(
            resolved_id,
            cursor=cursor,
            timeout_seconds=self.wait_timeout_seconds,
        )
