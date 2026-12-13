"""Root Django URLConf for the CRUD API service (used by manage.py and wsgi.py)."""

from __future__ import annotations

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository

from routing import build_urlpatterns


user_repo = UserRepository()
sub_repo = SubscriptionRepository()
urlpatterns = build_urlpatterns(user_repo, sub_repo)
