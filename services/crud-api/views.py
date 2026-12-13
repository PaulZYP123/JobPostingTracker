"""Django REST Framework views for the JobPostingTracker CRUD API."""

from __future__ import annotations

from typing import Any, Optional

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from databases.subscriptions.repository import (
    DuplicateCompanyError,
    DuplicateSubscriptionError,
    SubscriptionRepository,
)
from databases.users.repository import DuplicateUserError, UserRepository
from services.crawler.utils import slugify_company

from serializers import (
    CompanyCreateSerializer,
    CompanyOutSerializer,
    CompanyUpdateSerializer,
    SubscriptionCreateSerializer,
    SubscriptionOutSerializer,
    SubscriptionUpdateSerializer,
    UserCreateSerializer,
    UserOutSerializer,
    UserUpdateSerializer,
)


def _parse_bool_query(
    request: Request, name: str, *, default: bool = False
) -> tuple[bool, Optional[Response]]:
    raw = request.query_params.get(name)
    if raw is None:
        return default, None
    cleaned = raw.strip().lower()
    if cleaned in ("true", "1", "yes", "on"):
        return True, None
    if cleaned in ("false", "0", "no", "off"):
        return False, None
    return default, Response(
        {"detail": f"Invalid boolean value for query parameter '{name}': {raw}"},
        status=status.HTTP_422_UNPROCESSABLE_ENTITY,
    )


def _parse_int_query(
    request: Request,
    name: str,
    *,
    default: int,
    ge: int,
    le: int,
) -> tuple[int, Optional[Response]]:
    raw = request.query_params.get(name)
    if raw is None:
        return default, None
    try:
        value = int(raw.strip())
    except ValueError:
        return default, Response(
            {"detail": f"Invalid integer value for query parameter '{name}': {raw}"},
            status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    if value < ge or value > le:
        return default, Response(
            {"detail": f"Query parameter '{name}' must be between {ge} and {le}"},
            status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    return value, None


def _validation_error_response(errors: Any) -> Response:
    return Response({"detail": errors}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)


class RepoAPIView(APIView):
    """Base DRF APIView receiving injected repository instances via .as_view(...)."""

    user_repo: UserRepository = None  # type: ignore[assignment]
    sub_repo: SubscriptionRepository = None  # type: ignore[assignment]


class HealthView(RepoAPIView):
    """GET /health and /api/v1/health."""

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


# --- Users CRUD ---


class UserListCreateView(RepoAPIView):
    """POST/GET /users and /api/v1/users."""

    def post(self, request: Request) -> Response:
        serializer = UserCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return _validation_error_response(serializer.errors)
        data = serializer.validated_data
        try:
            row = self.user_repo.create_user(
                email=data["email"],
                display_name=data.get("display_name"),
                user_id=data.get("user_id"),
                timezone=data["timezone"],
                digest_hour=data["digest_hour"],
                new_subscriber_policy=data["new_subscriber_policy"],
            )
        except DuplicateUserError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(UserOutSerializer(row).data, status=status.HTTP_201_CREATED)

    def get(self, request: Request) -> Response:
        active_only, err = _parse_bool_query(request, "active_only", default=False)
        if err is not None:
            return err
        limit, err = _parse_int_query(request, "limit", default=100, ge=1, le=500)
        if err is not None:
            return err
        rows = self.user_repo.list_users(active_only=active_only, limit=limit)
        return Response(UserOutSerializer(rows, many=True).data)


class UserDetailView(RepoAPIView):
    """GET/PATCH/DELETE /users/<user_id> and /api/v1/users/<user_id>."""

    def get(self, request: Request, user_id: str) -> Response:
        row = self.user_repo.get_user(user_id)
        if row is None:
            return Response(
                {"detail": f"User not found: {user_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(UserOutSerializer(row).data)

    def patch(self, request: Request, user_id: str) -> Response:
        serializer = UserUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return _validation_error_response(serializer.errors)
        data = serializer.validated_data
        try:
            row = self.user_repo.update_user(
                user_id,
                email=data.get("email"),
                display_name=data.get("display_name"),
                timezone=data.get("timezone"),
                digest_hour=data.get("digest_hour"),
                new_subscriber_policy=data.get("new_subscriber_policy"),
                is_active=data.get("is_active"),
            )
        except DuplicateUserError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        if row is None:
            return Response(
                {"detail": f"User not found: {user_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(UserOutSerializer(row).data)

    def delete(self, request: Request, user_id: str) -> Response:
        deleted = self.user_repo.delete_user(user_id)
        if not deleted:
            return Response(
                {"detail": f"User not found: {user_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        removed_subs = self.sub_repo.delete_subscriptions_for_user(user_id)
        return Response(
            {
                "deleted": True,
                "user_id": user_id,
                "removed_subscriptions": removed_subs,
            }
        )


# --- Company Sources CRUD ---


class CompanyListCreateView(RepoAPIView):
    """POST/GET /companies and /api/v1/companies."""

    def post(self, request: Request) -> Response:
        serializer = CompanyCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return _validation_error_response(serializer.errors)
        data = serializer.validated_data
        resolved_id = data.get("company_id") or slugify_company(
            data["name"], data["career_url"]
        )
        try:
            row = self.sub_repo.create_company(
                company_id=resolved_id,
                name=data["name"],
                career_url=data["career_url"],
            )
        except DuplicateCompanyError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(CompanyOutSerializer(row).data, status=status.HTTP_201_CREATED)

    def get(self, request: Request) -> Response:
        active_only, err = _parse_bool_query(request, "active_only", default=False)
        if err is not None:
            return err
        search_q = (
            request.query_params.get("q") or request.query_params.get("search") or ""
        ).strip()
        if search_q:
            limit, err = _parse_int_query(request, "limit", default=50, ge=1, le=500)
            if err is not None:
                return err
            rows = self.sub_repo.search_companies(
                search_q, active_only=active_only, limit=limit
            )
        else:
            rows = self.sub_repo.list_companies(active_only=active_only)
        return Response(CompanyOutSerializer(rows, many=True).data)


class CompanyDetailView(RepoAPIView):
    """GET/PATCH/DELETE /companies/<company_id> and /api/v1/companies/<company_id>."""

    def get(self, request: Request, company_id: str) -> Response:
        row = self.sub_repo.get_company(company_id)
        if row is None:
            return Response(
                {"detail": f"Company not found: {company_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(CompanyOutSerializer(row).data)

    def patch(self, request: Request, company_id: str) -> Response:
        serializer = CompanyUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return _validation_error_response(serializer.errors)
        data = serializer.validated_data
        row = self.sub_repo.update_company(
            company_id,
            name=data.get("name"),
            career_url=data.get("career_url"),
            is_active=data.get("is_active"),
        )
        if row is None:
            return Response(
                {"detail": f"Company not found: {company_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(CompanyOutSerializer(row).data)

    def delete(self, request: Request, company_id: str) -> Response:
        deleted = self.sub_repo.delete_company(company_id)
        if not deleted:
            return Response(
                {"detail": f"Company not found: {company_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response({"deleted": True, "company_id": company_id})


# --- Subscriptions CRUD ---


class SubscriptionListCreateView(RepoAPIView):
    """POST/GET /subscriptions and /api/v1/subscriptions."""

    def post(self, request: Request) -> Response:
        serializer = SubscriptionCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return _validation_error_response(serializer.errors)
        data = serializer.validated_data

        user = self.user_repo.get_user(data["user_id"])
        if user is None:
            return Response(
                {"detail": f"Referenced user does not exist: {data['user_id']}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        company = self.sub_repo.get_company(data["company_id"])
        if company is None:
            return Response(
                {"detail": f"Referenced company does not exist: {data['company_id']}"},
                status=status.HTTP_404_NOT_FOUND,
            )

        include_existing = (
            data["include_existing_jobs"]
            if data.get("include_existing_jobs") is not None
            else (user["new_subscriber_policy"] == "include_existing")
        )
        try:
            row = self.sub_repo.create_subscription(
                user_id=user["id"],
                company_id=company["id"],
                target_jobs=data["target_jobs"],
                include_existing_jobs=include_existing,
            )
        except DuplicateSubscriptionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(
            SubscriptionOutSerializer(row).data, status=status.HTTP_201_CREATED
        )

    def get(self, request: Request) -> Response:
        active_only, err = _parse_bool_query(request, "active_only", default=False)
        if err is not None:
            return err
        limit, err = _parse_int_query(request, "limit", default=100, ge=1, le=500)
        if err is not None:
            return err
        user_id = request.query_params.get("user_id") or None
        company_id = request.query_params.get("company_id") or None
        rows = self.sub_repo.list_subscriptions(
            user_id=user_id,
            company_id=company_id,
            active_only=active_only,
            limit=limit,
        )
        return Response(SubscriptionOutSerializer(rows, many=True).data)


class SubscriptionDetailView(RepoAPIView):
    """GET/PATCH/DELETE /subscriptions/<subscription_id> and /api/v1/subscriptions/<subscription_id>."""

    def get(self, request: Request, subscription_id: str) -> Response:
        row = self.sub_repo.get_subscription(subscription_id)
        if row is None:
            return Response(
                {"detail": f"Subscription not found: {subscription_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(SubscriptionOutSerializer(row).data)

    def patch(self, request: Request, subscription_id: str) -> Response:
        serializer = SubscriptionUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return _validation_error_response(serializer.errors)
        data = serializer.validated_data
        row = self.sub_repo.update_subscription(
            subscription_id,
            target_jobs=data.get("target_jobs"),
            include_existing_jobs=data.get("include_existing_jobs"),
            is_active=data.get("is_active"),
        )
        if row is None:
            return Response(
                {"detail": f"Subscription not found: {subscription_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(SubscriptionOutSerializer(row).data)

    def delete(self, request: Request, subscription_id: str) -> Response:
        deleted = self.sub_repo.delete_subscription(subscription_id)
        if not deleted:
            return Response(
                {"detail": f"Subscription not found: {subscription_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response({"deleted": True, "subscription_id": subscription_id})


# --- Crawl Plan ---


class CrawlPlanView(RepoAPIView):
    """GET /crawl-plan and /api/v1/crawl-plan."""

    def get(self, request: Request) -> Response:
        return Response(self.sub_repo.list_companies_to_crawl())
