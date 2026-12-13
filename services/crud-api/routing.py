"""URL pattern builder for the Django REST Framework CRUD API."""

from __future__ import annotations

from django.urls import URLPattern, re_path

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository

from views import (
    CompanyDetailView,
    CompanyListCreateView,
    CrawlPlanView,
    HealthView,
    SubscriptionDetailView,
    SubscriptionListCreateView,
    UserDetailView,
    UserListCreateView,
)


def build_urlpatterns(
    user_repo: UserRepository,
    sub_repo: SubscriptionRepository,
) -> list[URLPattern]:
    """Build Django URL patterns supporting both root and /api/v1/ route aliases."""
    deps = {"user_repo": user_repo, "sub_repo": sub_repo}
    health_view = HealthView.as_view(**deps)
    users_view = UserListCreateView.as_view(**deps)
    user_detail_view = UserDetailView.as_view(**deps)
    companies_view = CompanyListCreateView.as_view(**deps)
    company_detail_view = CompanyDetailView.as_view(**deps)
    subs_view = SubscriptionListCreateView.as_view(**deps)
    sub_detail_view = SubscriptionDetailView.as_view(**deps)
    crawl_plan_view = CrawlPlanView.as_view(**deps)

    patterns: list[URLPattern] = []
    for prefix in ("", "api/v1/"):
        patterns.extend(
            [
                re_path(rf"^{prefix}health/?$", health_view),
                re_path(rf"^{prefix}users/?$", users_view),
                re_path(rf"^{prefix}users/(?P<user_id>[^/]+)/?$", user_detail_view),
                re_path(rf"^{prefix}companies/?$", companies_view),
                re_path(
                    rf"^{prefix}companies/(?P<company_id>[^/]+)/?$", company_detail_view
                ),
                re_path(rf"^{prefix}subscriptions/?$", subs_view),
                re_path(
                    rf"^{prefix}subscriptions/(?P<subscription_id>[^/]+)/?$",
                    sub_detail_view,
                ),
                re_path(rf"^{prefix}crawl-plan/?$", crawl_plan_view),
            ]
        )
    return patterns
