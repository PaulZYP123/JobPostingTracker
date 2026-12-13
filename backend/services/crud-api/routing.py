"""URL pattern builder for the Django REST Framework CRUD API and V5 Gateway Adapter."""

from __future__ import annotations

from typing import Optional

from django.urls import URLPattern, re_path

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository

from gateway_auth import GatewayTokenVerifier
from gateway_views import (
    build_stream_operation_handler,
    GatewayCSRFView,
    GatewayCompanyDetailView,
    GatewayCompanyListCreateView,
    GatewayCrawlPlanView,
    GatewayHealthView,
    GatewaySessionView,
    GatewaySubscriptionDetailView,
    GatewaySubscriptionListCreateView,
    GatewayUserDetailView,
    GatewayUserListCreateView,
)
from redis_streams import RedisStreamBridge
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
    *,
    token_verifier: Optional[GatewayTokenVerifier] = None,
    stream_bridge: Optional[RedisStreamBridge] = None,
    developer_api_key: Optional[str] = None,
) -> list[URLPattern]:
    """Build Django URL patterns for direct CRUD routes and protected /gateway/* adapter routes."""
    deps = {"user_repo": user_repo, "sub_repo": sub_repo}
    health_view = HealthView.as_view(**deps)
    deps["handler"] = build_stream_operation_handler(
        user_repo=user_repo, sub_repo=sub_repo, stream_backend_name="direct"
    )
    deps["developer_api_key"] = developer_api_key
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

    if token_verifier is not None and stream_bridge is not None:
        gw_deps = {
            "user_repo": user_repo,
            "sub_repo": sub_repo,
            "token_verifier": token_verifier,
            "stream_bridge": stream_bridge,
            "developer_api_key": developer_api_key,
        }
        gw_health = GatewayHealthView.as_view(**gw_deps)
        gw_crawl_plan = GatewayCrawlPlanView.as_view(**gw_deps)
        gw_csrf = GatewayCSRFView.as_view(**gw_deps)
        gw_session = GatewaySessionView.as_view(**gw_deps)
        gw_users = GatewayUserListCreateView.as_view(**gw_deps)
        gw_user_detail = GatewayUserDetailView.as_view(**gw_deps)
        gw_companies = GatewayCompanyListCreateView.as_view(**gw_deps)
        gw_company_detail = GatewayCompanyDetailView.as_view(**gw_deps)
        gw_subs = GatewaySubscriptionListCreateView.as_view(**gw_deps)
        gw_sub_detail = GatewaySubscriptionDetailView.as_view(**gw_deps)

        for gw_prefix in ("gateway/", "gateway/api/v1/"):
            patterns.extend(
                [
                    re_path(rf"^{gw_prefix}health/?$", gw_health),
                    re_path(rf"^{gw_prefix}crawl-plan/?$", gw_crawl_plan),
                    re_path(rf"^{gw_prefix}auth/csrf/?$", gw_csrf),
                    re_path(rf"^{gw_prefix}auth/session/?$", gw_session),
                    re_path(rf"^{gw_prefix}users/?$", gw_users),
                    re_path(
                        rf"^{gw_prefix}users/(?P<user_id>[^/]+)/?$", gw_user_detail
                    ),
                    re_path(rf"^{gw_prefix}companies/?$", gw_companies),
                    re_path(
                        rf"^{gw_prefix}companies/(?P<company_id>[^/]+)/?$",
                        gw_company_detail,
                    ),
                    re_path(rf"^{gw_prefix}subscriptions/?$", gw_subs),
                    re_path(
                        rf"^{gw_prefix}subscriptions/(?P<subscription_id>[^/]+)/?$",
                        gw_sub_detail,
                    ),
                ]
            )

    return patterns
