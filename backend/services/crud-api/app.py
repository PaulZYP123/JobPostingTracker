"""Django + DRF WSGI factory for the JobPostingTracker CRUD API and V5 Gateway Adapter."""

from __future__ import annotations

import atexit
import os
import sys
import types
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

import django
from django.apps import apps
from django.core.handlers.wsgi import WSGIHandler
from dotenv import load_dotenv

from databases.jobs.repository import MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository


CRUD_API_DIR = Path(__file__).resolve().parent
REPO_ROOT = CRUD_API_DIR.parents[1]
for entry in (str(REPO_ROOT), str(CRUD_API_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

load_dotenv(REPO_ROOT / ".env")


def _ensure_django_setup(user_config: Optional[MySQLConfig] = None) -> None:
    if user_config is not None and not apps.ready:
        os.environ["DJANGO_AUTH_DATABASE"] = user_config.database
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
    if not apps.ready:
        django.setup()
    if user_config is not None:
        from django.conf import settings
        from django.db import connections

        default_db = connections.databases.get("default")
        if default_db is not None and default_db.get("NAME") != user_config.database:
            connections["default"].close()
            default_db["NAME"] = user_config.database
            settings.DATABASES["default"]["NAME"] = user_config.database


class ScopedDjangoWSGIApp(WSGIHandler):
    """Django WSGIHandler bound to an isolated URLConf module and optional Redis Stream worker."""

    def __init__(
        self,
        urlconf_module: types.ModuleType,
        *,
        user_repo: UserRepository,
        sub_repo: SubscriptionRepository,
        stream_worker: Any = None,
        stream_bridge: Any = None,
        discovery_workflow: Any = None,
    ) -> None:
        super().__init__()
        self.urlconf = urlconf_module
        self._stream_worker = stream_worker
        self._discovery_workflow = discovery_workflow
        self.state = SimpleNamespace(
            user_repo=user_repo,
            sub_repo=sub_repo,
            stream_worker=stream_worker,
            stream_bridge=stream_bridge,
            discovery_workflow=discovery_workflow,
        )

    def resolve_request(self, request: Any) -> Any:
        request.urlconf = self.urlconf
        return super().resolve_request(request)

    def close(self) -> None:
        if self._stream_worker is not None:
            self._stream_worker.stop()
        if self._discovery_workflow is not None:
            self._discovery_workflow.close()


def create_app(
    *,
    user_config: Optional[MySQLConfig] = None,
    sub_config: Optional[MySQLConfig] = None,
    token_verifier: Any = None,
    stream_transport: Any = None,
    start_stream_worker: bool = True,
    wait_timeout_seconds: Optional[float] = None,
    gateway_deadline_seconds: Optional[float] = None,
    developer_api_key: Optional[str] = None,
    operation_hook: Optional[Callable[[Any], None]] = None,
    agent_client: Any = None,
) -> ScopedDjangoWSGIApp:
    """Create a Django REST Framework WSGI application with V5 Gateway Adapter + Redis Streams."""
    _ensure_django_setup(user_config=user_config)
    from discovery import DiscoveryWorkflow
    from gateway_auth import GoogleOIDCTokenVerifier
    from gateway_views import build_stream_operation_handler
    from redis_streams import (
        AdapterStreamWorker,
        InMemoryStreamTransport,
        RedisStreamBridge,
    )
    from routing import build_urlpatterns

    user_repo = UserRepository(config=user_config)
    sub_repo = SubscriptionRepository(config=sub_config)

    resolved_transport = stream_transport or InMemoryStreamTransport()
    resolved_verifier = token_verifier or GoogleOIDCTokenVerifier()
    discovery_workflow = DiscoveryWorkflow(
        user_repo=user_repo,
        sub_repo=sub_repo,
        agent_client=agent_client,
        redis_client=getattr(resolved_transport, "client", None),
    )
    atexit.register(discovery_workflow.close)

    bridge = RedisStreamBridge(
        transport=resolved_transport,
        wait_timeout_seconds=wait_timeout_seconds,
        gateway_deadline_seconds=gateway_deadline_seconds,
    )
    handler = build_stream_operation_handler(
        user_repo=user_repo,
        sub_repo=sub_repo,
        stream_backend_name=resolved_transport.backend_name,
        wait_timeout_seconds=bridge.wait_timeout_seconds,
        gateway_deadline_seconds=bridge.gateway_deadline_seconds,
        operation_hook=operation_hook,
        discovery_workflow=discovery_workflow,
    )

    worker = None
    if start_stream_worker:
        worker = AdapterStreamWorker(
            transport=resolved_transport,
            handler=handler,
            max_workers=int(os.getenv("ADAPTER_WORKER_THREADS", "4")),
        )
        worker.start()
        atexit.register(worker.stop)

    urlconf_name = f"crud_api_urlconf_{uuid.uuid4().hex}"
    urlconf_module = types.ModuleType(urlconf_name)
    urlconf_module.urlpatterns = build_urlpatterns(  # type: ignore[attr-defined]
        user_repo,
        sub_repo,
        token_verifier=resolved_verifier,
        stream_bridge=bridge,
        developer_api_key=developer_api_key,
        discovery_workflow=discovery_workflow,
    )

    return ScopedDjangoWSGIApp(
        urlconf_module,
        user_repo=user_repo,
        sub_repo=sub_repo,
        stream_worker=worker,
        stream_bridge=bridge,
        discovery_workflow=discovery_workflow,
    )


def __getattr__(name: str) -> Any:
    """Lazily expose module-level WSGI `app` / `application` without touching prod DB on test import."""
    if name in ("app", "application"):
        instance = create_app()
        globals()["app"] = instance
        globals()["application"] = instance
        return instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
