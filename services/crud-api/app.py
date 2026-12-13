"""Django + Django REST Framework WSGI factory for the JobPostingTracker CRUD API."""

from __future__ import annotations

import os
import sys
import types
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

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


def _ensure_django_setup() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
    if not apps.ready:
        django.setup()


class ScopedDjangoWSGIApp(WSGIHandler):
    """Django WSGIHandler bound to an isolated URLConf module per create_app() instance."""

    def __init__(
        self,
        urlconf_module: types.ModuleType,
        *,
        user_repo: UserRepository,
        sub_repo: SubscriptionRepository,
    ) -> None:
        super().__init__()
        self.urlconf = urlconf_module
        self.state = SimpleNamespace(user_repo=user_repo, sub_repo=sub_repo)

    def resolve_request(self, request: Any) -> Any:
        request.urlconf = self.urlconf
        return super().resolve_request(request)


def create_app(
    *,
    user_config: Optional[MySQLConfig] = None,
    sub_config: Optional[MySQLConfig] = None,
) -> ScopedDjangoWSGIApp:
    """Create a Django REST Framework WSGI application backed by the configured repositories."""
    _ensure_django_setup()
    from routing import build_urlpatterns

    user_repo = UserRepository(config=user_config)
    sub_repo = SubscriptionRepository(config=sub_config)

    urlconf_name = f"crud_api_urlconf_{uuid.uuid4().hex}"
    urlconf_module = types.ModuleType(urlconf_name)
    urlconf_module.urlpatterns = build_urlpatterns(user_repo, sub_repo)  # type: ignore[attr-defined]

    return ScopedDjangoWSGIApp(
        urlconf_module,
        user_repo=user_repo,
        sub_repo=sub_repo,
    )


def __getattr__(name: str) -> Any:
    """Lazily expose module-level WSGI `app` / `application` without touching prod DB on test import."""
    if name in ("app", "application"):
        instance = create_app()
        globals()["app"] = instance
        globals()["application"] = instance
        return instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
