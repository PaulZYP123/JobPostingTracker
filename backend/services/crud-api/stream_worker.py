"""Standalone backend consumer process for V5 Redis Request/Response Streams.

Run additional consumer instances horizontally alongside or instead of the
embedded Gunicorn worker (set `ADAPTER_EMBEDDED_WORKER=false` when running
exclusively via standalone workers):

    PYTHONPATH=. .venv/bin/python services/crud-api/stream_worker.py
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from pathlib import Path

from dotenv import load_dotenv

CRUD_API_DIR = Path(__file__).resolve().parent
REPO_ROOT = CRUD_API_DIR.parents[1]
for entry in (str(REPO_ROOT), str(CRUD_API_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

load_dotenv(REPO_ROOT / ".env")


def main() -> None:
    import django

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
    django.setup()

    from databases.subscriptions.repository import SubscriptionRepository
    from databases.users.repository import UserRepository
    from discovery import DiscoveryWorkflow
    from gateway_views import build_stream_operation_handler
    from redis_streams import (
        AdapterStreamWorker,
        RedisStreamTransport,
        resolve_adapter_wait_timeout,
    )

    transport = RedisStreamTransport()
    transport.ping()

    user_repo = UserRepository()
    sub_repo = SubscriptionRepository()
    discovery_workflow = DiscoveryWorkflow(
        user_repo=user_repo,
        sub_repo=sub_repo,
        redis_client=transport.client,
    )
    wait_s, deadline_s = resolve_adapter_wait_timeout()
    handler = build_stream_operation_handler(
        user_repo=user_repo,
        sub_repo=sub_repo,
        stream_backend_name=transport.backend_name,
        wait_timeout_seconds=wait_s,
        gateway_deadline_seconds=deadline_s,
        discovery_workflow=discovery_workflow,
    )

    max_workers = int(os.getenv("ADAPTER_WORKER_THREADS", "4"))
    consumer_name = os.getenv("REDIS_CONSUMER_NAME") or None
    worker = AdapterStreamWorker(
        transport=transport,
        handler=handler,
        max_workers=max_workers,
        consumer_name=consumer_name,
    )

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        print(f"[stream-worker] received signal {signum}; shutting down...", flush=True)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    print(
        f"[stream-worker] starting consumer={worker.consumer_name} "
        f"group={transport.consumer_group} req={transport.request_stream} "
        f"resp={transport.response_stream} threads={max_workers}",
        flush=True,
    )
    worker.start()
    try:
        while not stop_event.is_set():
            stop_event.wait(1.0)
    finally:
        worker.stop()
        print("[stream-worker] stopped cleanly.", flush=True)


if __name__ == "__main__":
    main()
