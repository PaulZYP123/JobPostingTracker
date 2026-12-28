"""URL pattern builder for the Django REST Framework CRUD API, Django Admin, and V5 Gateway Adapter."""

from __future__ import annotations

from typing import Optional, Union

from django.contrib import admin
from django.urls import URLPattern, URLResolver, path, re_path

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository

from services.notification.unsubscribe import confirmation
from discovery import DiscoveryWorkflow
from gateway_auth import GatewayTokenVerifier
from gateway_views import (
    GatewayCSRFView,
    GatewayCompanyDetailView,
    GatewayCompanyListCreateView,
    GatewayCrawlPlanView,
    GatewayDiscoveryTaskConfirmView,
    GatewayDiscoveryTaskDetailView,
    GatewayDiscoveryTaskListCreateView,
    GatewayHealthView,
    GatewaySessionView,
    GatewaySubscriptionDetailView,
    GatewaySubscriptionListCreateView,
    GatewayUserDetailView,
    GatewayUserListCreateView,
    build_stream_operation_handler,
)
from redis_streams import RedisStreamBridge
from views import (
    CompanyDetailView,
    CompanyListCreateView,
    CrawlPlanView,
    DiscoveryTaskConfirmView,
    DiscoveryTaskDetailView,
    DiscoveryTaskListCreateView,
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
    discovery_workflow: Optional[DiscoveryWorkflow] = None,
) -> list[Union[URLPattern, URLResolver]]:
    """Build Django URL patterns for Django Admin, direct CRUD routes, and protected /gateway/* routes."""
    deps = {"user_repo": user_repo, "sub_repo": sub_repo}
    health_view = HealthView.as_view(**deps)
    deps["handler"] = build_stream_operation_handler(
        user_repo=user_repo,
        sub_repo=sub_repo,
        stream_backend_name="direct",
        discovery_workflow=discovery_workflow,
    )
    deps["developer_api_key"] = developer_api_key
    users_view = UserListCreateView.as_view(**deps)
    user_detail_view = UserDetailView.as_view(**deps)
    companies_view = CompanyListCreateView.as_view(**deps)
    company_detail_view = CompanyDetailView.as_view(**deps)
    subs_view = SubscriptionListCreateView.as_view(**deps)
    sub_detail_view = SubscriptionDetailView.as_view(**deps)
    crawl_plan_view = CrawlPlanView.as_view(**deps)
    discovery_create_view = DiscoveryTaskListCreateView.as_view(**deps)
    discovery_detail_view = DiscoveryTaskDetailView.as_view(**deps)
    discovery_confirm_view = DiscoveryTaskConfirmView.as_view(**deps)

    patterns: list[Union[URLPattern, URLResolver]] = [
        path("admin/", admin.site.urls),
        re_path(r"^(?:gateway/api/v1/|api/v1/)?unsubscribe/?$", confirmation, {"user_repo": user_repo}),
    ]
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
                re_path(rf"^{prefix}discovery/tasks/?$", discovery_create_view),
                re_path(
                    rf"^{prefix}discovery/tasks/(?P<task_id>[^/]+)/?$",
                    discovery_detail_view,
                ),
                re_path(
                    rf"^{prefix}discovery/tasks/(?P<task_id>[^/]+)/confirm/?$",
                    discovery_confirm_view,
                ),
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
        gw_discovery_create = GatewayDiscoveryTaskListCreateView.as_view(**gw_deps)
        gw_discovery_detail = GatewayDiscoveryTaskDetailView.as_view(**gw_deps)
        gw_discovery_confirm = GatewayDiscoveryTaskConfirmView.as_view(**gw_deps)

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
                    re_path(rf"^{gw_prefix}discovery/tasks/?$", gw_discovery_create),
                    re_path(
                        rf"^{gw_prefix}discovery/tasks/(?P<task_id>[^/]+)/?$",
                        gw_discovery_detail,
                    ),
                    re_path(
                        rf"^{gw_prefix}discovery/tasks/(?P<task_id>[^/]+)/confirm/?$",
                        gw_discovery_confirm,
                    ),
                ]
            )

    return patterns
