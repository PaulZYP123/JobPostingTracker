"""Direct HTTP routes sharing the gateway worker's CRUD validation and authorization."""

from __future__ import annotations

from typing import Any, Callable, Optional

from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from gateway_auth import (
    CSRFAPIException,
    CSRFVerificationError,
    DjangoSessionAuthentication,
    resolve_actor_and_verify_csrf,
)
from gateway_views import (
    GatewayCompanyDetailView,
    GatewayCompanyListCreateView,
    GatewayCrawlPlanView,
    GatewayDiscoveryTaskConfirmView,
    GatewayDiscoveryTaskDetailView,
    GatewayDiscoveryTaskListCreateView,
    GatewaySubscriptionDetailView,
    GatewaySubscriptionListCreateView,
    GatewayUserDetailView,
    GatewayUserListCreateView,
)
from redis_streams import StreamOperationRequest


class HealthView(APIView):
    authentication_classes = [DjangoSessionAuthentication]
    user_repo: Optional[UserRepository] = None
    sub_repo: Optional[SubscriptionRepository] = None

    def get(self, request: Request) -> Response:
        return Response(
            {
                "status": "ok",
                "service": "crud-api",
                "database_engine": self.user_repo.config.engine,
                "databases": {
                    "users": self.user_repo.config.database,
                    "subscriptions": self.sub_repo.config.database,
                },
            }
        )


class DirectOperationMixin:
    """Call the same operation locally, without a gateway token or Redis round trip."""

    authentication_classes = [DjangoSessionAuthentication]
    handler: Optional[Callable] = None
    developer_api_key: Optional[str] = None

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        APIView.initial(self, request, *args, **kwargs)

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, CSRFAPIException):
            return Response({"detail": str(exc.detail), "error_code": "csrf_failed"}, status=403)
        return APIView.handle_exception(self, exc)

    def _dispatch_operation(
        self, request: Request, *, operation: str, path_params: Optional[dict[str, str]] = None
    ) -> Response:
        try:
            actor = resolve_actor_and_verify_csrf(
                request, user_repo=self.user_repo, developer_api_key=self.developer_api_key
            )
        except CSRFVerificationError as exc:
            return Response({"detail": str(exc), "error_code": "csrf_failed"}, status=403)

        assert self.handler is not None
        code, data = self.handler(
            StreamOperationRequest(
                request_id=request.headers.get("X-Request-ID", ""),
                operation=operation,
                method=request.method,
                path=request.path,
                path_params=path_params or {},
                query_params=request.query_params.dict(),
                body=request.data,
                actor=actor.to_dict(),
            )
        )
        return Response(data, status=code)


class UserListCreateView(DirectOperationMixin, GatewayUserListCreateView):
    pass


class UserDetailView(DirectOperationMixin, GatewayUserDetailView):
    pass


class CompanyListCreateView(DirectOperationMixin, GatewayCompanyListCreateView):
    pass


class CompanyDetailView(DirectOperationMixin, GatewayCompanyDetailView):
    pass


class SubscriptionListCreateView(DirectOperationMixin, GatewaySubscriptionListCreateView):
    pass


class SubscriptionDetailView(DirectOperationMixin, GatewaySubscriptionDetailView):
    pass


class CrawlPlanView(DirectOperationMixin, GatewayCrawlPlanView):
    pass


class DiscoveryTaskListCreateView(DirectOperationMixin, GatewayDiscoveryTaskListCreateView):
    pass


class DiscoveryTaskDetailView(DirectOperationMixin, GatewayDiscoveryTaskDetailView):
    pass


class DiscoveryTaskConfirmView(DirectOperationMixin, GatewayDiscoveryTaskConfirmView):
    pass
