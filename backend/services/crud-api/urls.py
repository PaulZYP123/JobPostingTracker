"""Root Django URLConf for the CRUD API & V5 Gateway Adapter (used by manage.py and wsgi.py)."""

from __future__ import annotations

import atexit
import os

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository

from discovery import DiscoveryWorkflow
from gateway_auth import GoogleOIDCTokenVerifier
from gateway_views import build_stream_operation_handler
from redis_streams import (
    AdapterStreamWorker,
    InMemoryStreamTransport,
    RedisStreamBridge,
    RedisStreamTransport,
    StreamTransport,
)
from routing import build_urlpatterns


def _build_default_stream_transport() -> StreamTransport:
    redis_url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0").strip()
    if os.getenv("K_SERVICE"):
        transport = RedisStreamTransport(redis_url=os.environ["REDIS_URL"])
        transport.ping()
        return transport
    if redis_url.startswith("memory://"):
        return InMemoryStreamTransport()
    try:
        transport = RedisStreamTransport(redis_url=redis_url)
        transport.ping()
        return transport
    except Exception as exc:
        print(
            f"[crud-api] Warning: Redis unreachable ({exc}); falling back to InMemoryStreamTransport",
            flush=True,
        )
        return InMemoryStreamTransport()


user_repo = UserRepository()
sub_repo = SubscriptionRepository()
direct = os.getenv("CRUD_DISPATCH") == "direct"
if direct:
    from direct_bridge import DirectBridge

    if not all(os.getenv(k) for k in ("DISCOVERY_QUEUE", "DISCOVERY_URL", "DISCOVERY_INVOKER")):
        raise RuntimeError("Direct dispatch requires queued discovery")
    stream_transport = None
    stream_bridge = DirectBridge()
else:
    stream_transport = _build_default_stream_transport()
    stream_bridge = RedisStreamBridge(transport=stream_transport)
discovery_workflow = DiscoveryWorkflow(
    user_repo=user_repo,
    sub_repo=sub_repo,
    redis_client=getattr(stream_transport, "client", None),
)
atexit.register(discovery_workflow.close)

stream_handler = build_stream_operation_handler(
    user_repo=user_repo,
    sub_repo=sub_repo,
    stream_backend_name=stream_bridge.backend_name if direct else stream_transport.backend_name,
    wait_timeout_seconds=stream_bridge.wait_timeout_seconds,
    gateway_deadline_seconds=stream_bridge.gateway_deadline_seconds,
    discovery_workflow=discovery_workflow,
)

# Embedded consumer defaults to true for single-VM staging; set ADAPTER_EMBEDDED_WORKER=false
# when scaling out dedicated `python services/crud-api/stream_worker.py` worker processes.
embedded_worker_enabled = os.getenv("ADAPTER_EMBEDDED_WORKER", "true").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
stream_worker = None
if direct:
    stream_bridge.handler = stream_handler
elif embedded_worker_enabled:
    stream_worker = AdapterStreamWorker(
        transport=stream_transport,
        handler=stream_handler,
        max_workers=int(os.getenv("ADAPTER_WORKER_THREADS", "4")),
    )
    stream_worker.start()
    atexit.register(stream_worker.stop)

token_verifier = GoogleOIDCTokenVerifier()

urlpatterns = build_urlpatterns(
    user_repo,
    sub_repo,
    token_verifier=token_verifier,
    stream_bridge=stream_bridge,
    discovery_workflow=discovery_workflow,
)
