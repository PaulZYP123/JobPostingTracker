"""Redis Request & Response Streams bridge and worker for the V5 Django HTTP Adapter.

Architecture (docs/V5/architecture.md):
- The Django HTTP adapter publishes queued operations with a `request_id` to a Redis
  request stream (`jobalerts:adapter:requests`).
- Backend stream workers consume from a Redis consumer group, execute operations concurrently
  (allowing out-of-order completion), enforce idempotency on redelivered writes, and publish
  correlated results with the same `request_id` to a separate Redis response stream
  (`jobalerts:adapter:responses`).
- Waiting HTTP callers perform non-destructive `XREAD BLOCK` fan-out reads on the response
  stream from a cursor captured prior to `XADD`, returning their exact correlated response
  or timing out cleanly (`504`) before Google Cloud API Gateway's 30 s deadline.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol


DEFAULT_REQUEST_STREAM = "jobalerts:adapter:requests"
DEFAULT_RESPONSE_STREAM = "jobalerts:adapter:responses"
DEFAULT_CONSUMER_GROUP = "jobalerts-adapter-workers"
DEFAULT_WAIT_TIMEOUT_SECONDS = 25.0  # Strictly below API Gateway's 30.0s deadline
IDEMPOTENCY_TTL_SECONDS = 86400


class AdapterStreamTimeoutError(TimeoutError):
    """Raised when the Django adapter exceeds its wait timeout before receiving a response."""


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


@dataclass(frozen=True)
class StreamOperationResponse:
    request_id: str
    status_code: int
    body: Any
    replayed: bool = False

    def to_fields(self) -> dict[str, str]:
        return {
            "request_id": self.request_id,
            "status_code": str(self.status_code),
            "body_json": json.dumps(self.body, ensure_ascii=False),
            "replayed": "1" if self.replayed else "0",
        }

    @classmethod
    def from_fields(cls, fields: dict[str, str]) -> "StreamOperationResponse":
        return cls(
            request_id=fields["request_id"],
            status_code=int(fields["status_code"]),
            body=json.loads(fields.get("body_json") or "null"),
            replayed=fields.get("replayed") == "1",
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
    def ack_request(self, entry_id: str) -> None: ...
    def publish_response(self, resp: StreamOperationResponse) -> str: ...
    def get_idempotent_result(
        self, idempotency_key: str
    ) -> Optional[tuple[int, Any]]: ...
    def set_idempotent_result(
        self, idempotency_key: str, status_code: int, body: Any
    ) -> None: ...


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
        self.maxlen = maxlen
        self._client = redis.Redis.from_url(
            self.redis_url,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=35,
        )
        self._ensure_group()

    def _ensure_group(self) -> None:
        import redis

        try:
            self._client.xgroup_create(
                self.request_stream, self.consumer_group, id="0", mkstream=True
            )
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def ping(self) -> bool:
        return bool(self._client.ping())

    def snapshot_response_cursor(self) -> str:
        import redis

        try:
            info = self._client.xinfo_stream(self.response_stream)
            return str(info.get("last-generated-id") or "0-0")
        except redis.ResponseError:
            return "0-0"

    def publish_request(self, req: StreamOperationRequest) -> str:
        return str(
            self._client.xadd(
                self.request_stream,
                req.to_fields(),
                maxlen=self.maxlen,
                approximate=True,
            )
        )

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
                    f"correlation on request_id={request_id}"
                )
            block_ms = max(10, min(1000, int(remaining * 1000)))
            entries = self._client.xread(
                {self.response_stream: current_cursor},
                count=50,
                block=block_ms,
            )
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

    def get_idempotent_result(
        self, idempotency_key: str
    ) -> Optional[tuple[int, Any]]:
        raw = self._client.get(f"{self.idempotency_prefix}:{idempotency_key}")
        if not raw:
            return None
        parsed = json.loads(raw)
        return int(parsed["status_code"]), parsed["body"]

    def set_idempotent_result(
        self, idempotency_key: str, status_code: int, body: Any
    ) -> None:
        self._client.set(
            f"{self.idempotency_prefix}:{idempotency_key}",
            json.dumps({"status_code": status_code, "body": body}, ensure_ascii=False),
            ex=IDEMPOTENCY_TTL_SECONDS,
        )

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
        self._responses: list[tuple[int, StreamOperationResponse]] = []
        self._idem: dict[str, tuple[int, Any]] = {}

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
                        f"Timed out after {timeout_seconds:.1f}s waiting for request_id={request_id}"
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
            return batch

    def ack_request(self, entry_id: str) -> None:
        return None

    def publish_response(self, resp: StreamOperationResponse) -> str:
        with self._lock:
            self._resp_seq += 1
            self._responses.append((self._resp_seq, resp))
            self._lock.notify_all()
            return f"{self._resp_seq}-0"

    def get_idempotent_result(
        self, idempotency_key: str
    ) -> Optional[tuple[int, Any]]:
        with self._lock:
            return self._idem.get(idempotency_key)

    def set_idempotent_result(
        self, idempotency_key: str, status_code: int, body: Any
    ) -> None:
        with self._lock:
            self._idem[idempotency_key] = (status_code, body)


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
    ) -> None:
        self.transport = transport
        self.handler = handler
        self.max_workers = max_workers
        self.consumer_name = consumer_name or f"worker-{uuid.uuid4().hex[:8]}"
        self._stop = threading.Event()
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="redis-stream-worker"
        )
        self._loop_thread: Optional[threading.Thread] = None
        self._idem_locks_guard = threading.Lock()
        self._idem_locks: dict[str, threading.Lock] = {}

    def _lock_for_key(self, key: str) -> threading.Lock:
        with self._idem_locks_guard:
            lock = self._idem_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._idem_locks[key] = lock
            return lock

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
        while not self._stop.is_set():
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
                fut: Future[None] = self._executor.submit(self._process_one, entry_id, req)
                del fut

    def _process_one(self, entry_id: str, req: StreamOperationRequest) -> None:
        is_write = req.method.upper() in ("POST", "PATCH", "PUT", "DELETE")
        idem_key = (
            f"{req.method.upper()}:{req.path}:{req.idempotency_key}"
            if (is_write and req.idempotency_key)
            else None
        )

        try:
            if idem_key:
                key_lock = self._lock_for_key(idem_key)
                with key_lock:
                    cached = self.transport.get_idempotent_result(idem_key)
                    if cached is not None:
                        status_code, body = cached
                        self.transport.publish_response(
                            StreamOperationResponse(
                                request_id=req.request_id,
                                status_code=status_code,
                                body=body,
                                replayed=True,
                            )
                        )
                        self.transport.ack_request(entry_id)
                        return

                    status_code, body = self.handler(req)
                    if status_code < 500:
                        self.transport.set_idempotent_result(
                            idem_key, status_code, body
                        )
            else:
                status_code, body = self.handler(req)
        except Exception as exc:
            status_code = 500
            body = {"detail": f"Backend stream worker error: {exc}"}

        self.transport.publish_response(
            StreamOperationResponse(
                request_id=req.request_id,
                status_code=status_code,
                body=body,
                replayed=False,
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
    ) -> None:
        self.transport = transport
        self.wait_timeout_seconds = (
            wait_timeout_seconds
            if wait_timeout_seconds is not None
            else float(
                os.getenv(
                    "ADAPTER_WAIT_TIMEOUT_SECONDS", str(DEFAULT_WAIT_TIMEOUT_SECONDS)
                )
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
        cursor = self.transport.snapshot_response_cursor()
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
