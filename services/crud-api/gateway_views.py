"""Django HTTP Adapter views & Redis stream worker handler for Google Cloud API Gateway (V5)."""

from __future__ import annotations

import hmac
import os
import time
import uuid
from typing import Any, Callable, Optional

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

from gateway_auth import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    ActorContext,
    CSRFVerificationError,
    GatewayAuthError,
    GatewayTokenVerifier,
    dump_session_cookie,
    issue_csrf_token,
    resolve_actor_and_verify_csrf,
)
from redis_streams import (
    AdapterStreamTimeoutError,
    AdapterStreamUnavailableError,
    RedisStreamBridge,
    StreamOperationRequest,
    resolve_adapter_wait_timeout,
)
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


def _parse_bool_param(
    params: dict[str, str], name: str, *, default: bool = False
) -> tuple[bool, Optional[tuple[int, dict[str, Any]]]]:
    raw = params.get(name)
    if raw is None:
        return default, None
    cleaned = str(raw).strip().lower()
    if cleaned in ("true", "1", "yes", "on"):
        return True, None
    if cleaned in ("false", "0", "no", "off"):
        return False, None
    return default, (
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        {"detail": f"Invalid boolean value for query parameter '{name}': {raw}"},
    )


def _parse_int_param(
    params: dict[str, str], name: str, *, default: int, ge: int, le: int
) -> tuple[int, Optional[tuple[int, dict[str, Any]]]]:
    raw = params.get(name)
    if raw is None:
        return default, None
    try:
        val = int(str(raw).strip())
    except ValueError:
        return default, (
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {"detail": f"Invalid integer value for query parameter '{name}': {raw}"},
        )
    if val < ge or val > le:
        return default, (
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {"detail": f"Query parameter '{name}' must be between {ge} and {le}"},
        )
    return val, None


def build_stream_operation_handler(
    *,
    user_repo: UserRepository,
    sub_repo: SubscriptionRepository,
    stream_backend_name: str,
    wait_timeout_seconds: Optional[float] = None,
    gateway_deadline_seconds: Optional[float] = None,
    operation_hook: Optional[Callable[[StreamOperationRequest], None]] = None,
) -> Callable[[StreamOperationRequest], tuple[int, Any]]:
    """Build the backend worker handler executing queued CRUD operations from Redis Streams."""
    effective_wait, effective_deadline = resolve_adapter_wait_timeout(
        wait_timeout_seconds=wait_timeout_seconds,
        gateway_deadline_seconds=gateway_deadline_seconds,
    )

    def _handle(req: StreamOperationRequest) -> tuple[int, Any]:
        if operation_hook is not None:
            operation_hook(req)

        op = req.operation
        actor = req.actor
        is_staff = bool(actor.get("is_staff"))
        actor_uid = actor.get("user_id")
        is_authed = bool(actor.get("authenticated"))
        q = req.query_params
        p = req.path_params
        body = req.body if isinstance(req.body, dict) else {}

        # Optional synthetic delay parameter used strictly in concurrency/out-of-order tests
        delay_ms_raw = q.get("_test_delay_ms")
        if delay_ms_raw:
            try:
                delay_s = max(0.0, min(5.0, int(delay_ms_raw) / 1000.0))
                if delay_s > 0:
                    time.sleep(delay_s)
            except ValueError:
                pass

        if op == "health":
            return status.HTTP_200_OK, {
                "status": "ok",
                "service": "crud-api",
                "gateway_adapter": True,
                "stream_backend": stream_backend_name,
                "adapter_wait_timeout_seconds": effective_wait,
                "gateway_deadline_seconds": effective_deadline,
                "database_engine": user_repo.config.engine,
                "databases": {
                    "users": user_repo.config.database,
                    "subscriptions": sub_repo.config.database,
                },
            }

        if op == "crawl_plan":
            return status.HTTP_200_OK, sub_repo.list_companies_to_crawl()

        # --- Users ---
        if op == "users_list":
            active_only, err = _parse_bool_param(q, "active_only", default=False)
            if err:
                return err
            limit, err = _parse_int_param(q, "limit", default=100, ge=1, le=500)
            if err:
                return err
            if is_authed and not is_staff and actor_uid:
                own = user_repo.get_user(actor_uid)
                rows = [own] if (own and (not active_only or own["is_active"])) else []
            else:
                rows = user_repo.list_users(active_only=active_only, limit=limit)
            return status.HTTP_200_OK, UserOutSerializer(rows, many=True).data

        if op == "users_create":
            ser = UserCreateSerializer(data=req.body)
            if not ser.is_valid():
                return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": ser.errors}
            d = ser.validated_data
            try:
                row = user_repo.create_user(
                    email=d["email"],
                    display_name=d.get("display_name"),
                    user_id=d.get("user_id"),
                    timezone=d["timezone"],
                    digest_hour=d["digest_hour"],
                    new_subscriber_policy=d["new_subscriber_policy"],
                )
            except DuplicateUserError as exc:
                return status.HTTP_409_CONFLICT, {"detail": str(exc)}
            return status.HTTP_201_CREATED, UserOutSerializer(row).data

        if op in ("users_get", "users_update", "users_delete"):
            target_uid = p["user_id"]
            if is_authed and not is_staff and actor_uid != target_uid:
                return status.HTTP_403_FORBIDDEN, {
                    "detail": "Subscribers may only access their own user record"
                }
            if op == "users_get":
                row = user_repo.get_user(target_uid)
                if row is None:
                    return status.HTTP_404_NOT_FOUND, {
                        "detail": f"User not found: {target_uid}"
                    }
                return status.HTTP_200_OK, UserOutSerializer(row).data

            if op == "users_update":
                ser = UserUpdateSerializer(data=req.body)
                if not ser.is_valid():
                    return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": ser.errors}
                d = ser.validated_data
                try:
                    row = user_repo.update_user(
                        target_uid,
                        email=d.get("email"),
                        display_name=d.get("display_name"),
                        timezone=d.get("timezone"),
                        digest_hour=d.get("digest_hour"),
                        new_subscriber_policy=d.get("new_subscriber_policy"),
                        is_active=d.get("is_active"),
                    )
                except DuplicateUserError as exc:
                    return status.HTTP_409_CONFLICT, {"detail": str(exc)}
                if row is None:
                    return status.HTTP_404_NOT_FOUND, {
                        "detail": f"User not found: {target_uid}"
                    }
                return status.HTTP_200_OK, UserOutSerializer(row).data

            deleted = user_repo.delete_user(target_uid)
            if not deleted:
                return status.HTTP_404_NOT_FOUND, {
                    "detail": f"User not found: {target_uid}"
                }
            removed_subs = sub_repo.delete_subscriptions_for_user(target_uid)
            return status.HTTP_200_OK, {
                "deleted": True,
                "user_id": target_uid,
                "removed_subscriptions": removed_subs,
            }

        # --- Companies ---
        if op == "companies_list":
            active_only, err = _parse_bool_param(q, "active_only", default=False)
            if err:
                return err
            search_q = (q.get("q") or q.get("search") or "").strip()
            if search_q:
                limit, err = _parse_int_param(q, "limit", default=50, ge=1, le=500)
                if err:
                    return err
                rows = sub_repo.search_companies(
                    search_q, active_only=active_only, limit=limit
                )
            else:
                rows = sub_repo.list_companies(active_only=active_only)
            return status.HTTP_200_OK, CompanyOutSerializer(rows, many=True).data

        if op in ("companies_create", "companies_update", "companies_delete"):
            # When authenticated as a non-staff subscriber, block company mutations (V5 authorization)
            if is_authed and not is_staff:
                return status.HTTP_403_FORBIDDEN, {
                    "detail": "Company management requires staff or developer permissions"
                }
            if op == "companies_create":
                ser = CompanyCreateSerializer(data=req.body)
                if not ser.is_valid():
                    return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": ser.errors}
                d = ser.validated_data
                resolved_id = d.get("company_id") or slugify_company(
                    d["name"], d["career_url"]
                )
                try:
                    row = sub_repo.create_company(
                        company_id=resolved_id,
                        name=d["name"],
                        career_url=d["career_url"],
                    )
                except DuplicateCompanyError as exc:
                    return status.HTTP_409_CONFLICT, {"detail": str(exc)}
                return status.HTTP_201_CREATED, CompanyOutSerializer(row).data

            cid = p["company_id"]
            if op == "companies_update":
                ser = CompanyUpdateSerializer(data=req.body)
                if not ser.is_valid():
                    return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": ser.errors}
                d = ser.validated_data
                row = sub_repo.update_company(
                    cid,
                    name=d.get("name"),
                    career_url=d.get("career_url"),
                    is_active=d.get("is_active"),
                )
                if row is None:
                    return status.HTTP_404_NOT_FOUND, {
                        "detail": f"Company not found: {cid}"
                    }
                return status.HTTP_200_OK, CompanyOutSerializer(row).data

            deleted = sub_repo.delete_company(cid)
            if not deleted:
                return status.HTTP_404_NOT_FOUND, {
                    "detail": f"Company not found: {cid}"
                }
            return status.HTTP_200_OK, {"deleted": True, "company_id": cid}

        if op == "companies_get":
            cid = p["company_id"]
            row = sub_repo.get_company(cid)
            if row is None:
                return status.HTTP_404_NOT_FOUND, {
                    "detail": f"Company not found: {cid}"
                }
            return status.HTTP_200_OK, CompanyOutSerializer(row).data

        # --- Subscriptions ---
        if op == "subscriptions_list":
            active_only, err = _parse_bool_param(q, "active_only", default=False)
            if err:
                return err
            limit, err = _parse_int_param(q, "limit", default=100, ge=1, le=500)
            if err:
                return err
            # Filter subscription list to signed-in subscriber on the server (V5 authorization)
            effective_uid = (
                actor_uid if (is_authed and not is_staff and actor_uid) else (q.get("user_id") or None)
            )
            company_id = q.get("company_id") or None
            rows = sub_repo.list_subscriptions(
                user_id=effective_uid,
                company_id=company_id,
                active_only=active_only,
                limit=limit,
            )
            return status.HTTP_200_OK, SubscriptionOutSerializer(rows, many=True).data

        if op == "subscriptions_create":
            payload = dict(body) if isinstance(req.body, dict) else req.body
            if is_authed and not is_staff and actor_uid and isinstance(payload, dict):
                if "user_id" in payload and payload["user_id"] != actor_uid:
                    return status.HTTP_403_FORBIDDEN, {
                        "detail": "Subscribers cannot create subscriptions for other users"
                    }
                payload["user_id"] = actor_uid

            ser = SubscriptionCreateSerializer(data=payload)
            if not ser.is_valid():
                return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": ser.errors}
            d = ser.validated_data

            user = user_repo.get_user(d["user_id"])
            if user is None:
                return status.HTTP_404_NOT_FOUND, {
                    "detail": f"Referenced user does not exist: {d['user_id']}"
                }
            company = sub_repo.get_company(d["company_id"])
            if company is None:
                return status.HTTP_404_NOT_FOUND, {
                    "detail": f"Referenced company does not exist: {d['company_id']}"
                }
            include_existing = (
                d["include_existing_jobs"]
                if d.get("include_existing_jobs") is not None
                else (user["new_subscriber_policy"] == "include_existing")
            )
            try:
                row = sub_repo.create_subscription(
                    user_id=user["id"],
                    company_id=company["id"],
                    target_jobs=d["target_jobs"],
                    include_existing_jobs=include_existing,
                )
            except DuplicateSubscriptionError as exc:
                return status.HTTP_409_CONFLICT, {"detail": str(exc)}
            return status.HTTP_201_CREATED, SubscriptionOutSerializer(row).data

        if op in ("subscriptions_get", "subscriptions_update", "subscriptions_delete"):
            sid = p["subscription_id"]
            existing = sub_repo.get_subscription(sid)
            if existing is None:
                return status.HTTP_404_NOT_FOUND, {
                    "detail": f"Subscription not found: {sid}"
                }
            if is_authed and not is_staff and existing["user_id"] != actor_uid:
                return status.HTTP_403_FORBIDDEN, {
                    "detail": "Subscribers may only access their own subscriptions"
                }
            if op == "subscriptions_get":
                return status.HTTP_200_OK, SubscriptionOutSerializer(existing).data

            if op == "subscriptions_update":
                ser = SubscriptionUpdateSerializer(data=req.body)
                if not ser.is_valid():
                    return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": ser.errors}
                d = ser.validated_data
                row = sub_repo.update_subscription(
                    sid,
                    target_jobs=d.get("target_jobs"),
                    include_existing_jobs=d.get("include_existing_jobs"),
                    is_active=d.get("is_active"),
                )
                if row is None:
                    return status.HTTP_404_NOT_FOUND, {
                        "detail": f"Subscription not found: {sid}"
                    }
                return status.HTTP_200_OK, SubscriptionOutSerializer(row).data

            sub_repo.delete_subscription(sid)
            return status.HTTP_200_OK, {"deleted": True, "subscription_id": sid}

        return status.HTTP_400_BAD_REQUEST, {"detail": f"Unknown operation: {op}"}

    return _handle


class BaseGatewayAdapterView(APIView):
    """Base DRF view verifying API Gateway OIDC ID tokens, sessions, CSRF, and bridging to Redis."""

    user_repo: UserRepository = None  # type: ignore[assignment]
    sub_repo: SubscriptionRepository = None  # type: ignore[assignment]
    token_verifier: GatewayTokenVerifier = None  # type: ignore[assignment]
    stream_bridge: RedisStreamBridge = None  # type: ignore[assignment]
    developer_api_key: Optional[str] = None

    def _resolve_request_id(self, request: Request) -> str:
        return (request.headers.get("X-Request-ID") or "").strip() or f"req_{uuid.uuid4().hex}"

    def _authenticate_gateway_and_actor(
        self,
        request: Request,
        *,
        enforce_csrf: bool = True,
        request_id: Optional[str] = None,
    ) -> tuple[Optional[ActorContext], Optional[Response]]:
        req_id = request_id or self._resolve_request_id(request)
        try:
            self.token_verifier.verify_bearer_token(
                request.headers.get("Authorization")
            )
        except GatewayAuthError as exc:
            return None, Response(
                {
                    "detail": str(exc),
                    "error_code": "gateway_auth_failed",
                    "retryable": False,
                    "request_id": req_id,
                },
                status=status.HTTP_401_UNAUTHORIZED,
                headers={"X-Request-ID": req_id, "X-Retryable": "false"},
            )

        try:
            actor = resolve_actor_and_verify_csrf(
                request,
                developer_api_key=self.developer_api_key,
                enforce_csrf_on_session=enforce_csrf,
            )
        except CSRFVerificationError as exc:
            return None, Response(
                {
                    "detail": str(exc),
                    "error_code": "csrf_failed",
                    "retryable": False,
                    "request_id": req_id,
                },
                status=status.HTTP_403_FORBIDDEN,
                headers={"X-Request-ID": req_id, "X-Retryable": "false"},
            )

        return actor, None

    def _dispatch_to_redis(
        self,
        request: Request,
        *,
        operation: str,
        path_params: Optional[dict[str, str]] = None,
    ) -> Response:
        req_id = self._resolve_request_id(request)
        actor, err_resp = self._authenticate_gateway_and_actor(
            request, request_id=req_id
        )
        if err_resp is not None or actor is None:
            return err_resp  # type: ignore[return-value]

        query_dict = {k: request.query_params.get(k, "") for k in request.query_params}
        body_data = (
            request.data
            if request.method.upper() in ("POST", "PATCH", "PUT")
            else None
        )
        idem_key = (request.headers.get("X-Idempotency-Key") or "").strip() or None

        try:
            stream_resp = self.stream_bridge.dispatch(
                operation=operation,
                method=request.method or "GET",
                path=request.path,
                path_params=path_params,
                query_params=query_dict,
                body=body_data,
                actor=actor.to_dict(),
                idempotency_key=idem_key,
                request_id=req_id,
            )
        except AdapterStreamTimeoutError as exc:
            resolved_id = exc.request_id or req_id
            return Response(
                {
                    "detail": str(exc),
                    "error_code": "adapter_timeout",
                    "retryable": True,
                    "request_id": resolved_id,
                },
                status=status.HTTP_504_GATEWAY_TIMEOUT,
                headers={
                    "X-Request-ID": resolved_id,
                    "X-Retryable": "true",
                    "Retry-After": "2",
                },
            )
        except AdapterStreamUnavailableError as exc:
            resolved_id = exc.request_id or req_id
            return Response(
                {
                    "detail": str(exc),
                    "error_code": "stream_broker_unavailable",
                    "retryable": True,
                    "request_id": resolved_id,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={
                    "X-Request-ID": resolved_id,
                    "X-Retryable": "true",
                    "Retry-After": "2",
                },
            )

        headers = {"X-Request-ID": stream_resp.request_id}
        headers.update(stream_resp.headers)
        if stream_resp.replayed:
            headers["X-Idempotent-Replay"] = "true"
        if stream_resp.status_code >= 400 and "X-Retryable" not in headers:
            headers["X-Retryable"] = (
                "true"
                if stream_resp.status_code in (429, 500, 502, 503, 504)
                else "false"
            )
        return Response(
            stream_resp.body,
            status=stream_resp.status_code,
            headers=headers,
        )


# --- Session & CSRF Endpoints (Behind Gateway OIDC) ---


class GatewayCSRFView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        _, err_resp = self._authenticate_gateway_and_actor(request, enforce_csrf=False)
        if err_resp is not None:
            return err_resp
        token = issue_csrf_token(request.COOKIES.get(CSRF_COOKIE_NAME))
        resp = Response({"csrf_token": token})
        resp.set_cookie(
            CSRF_COOKIE_NAME,
            token,
            max_age=SESSION_MAX_AGE_SECONDS,
            httponly=False,
            samesite="Lax",
        )
        return resp


class GatewaySessionView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        actor, err_resp = self._authenticate_gateway_and_actor(
            request, enforce_csrf=False
        )
        if err_resp is not None or actor is None:
            return err_resp  # type: ignore[return-value]
        return Response(actor.to_dict())

    def post(self, request: Request) -> Response:
        # Verify gateway OIDC token; if an active session already exists, also enforce CSRF
        has_session = bool(request.COOKIES.get(SESSION_COOKIE_NAME))
        _, err_resp = self._authenticate_gateway_and_actor(
            request, enforce_csrf=has_session
        )
        if err_resp is not None:
            return err_resp

        data = request.data if isinstance(request.data, dict) else {}
        uid = str(data.get("user_id") or "").strip()
        email = str(data.get("email") or "").strip().lower()
        user = (
            self.user_repo.get_user(uid)
            if uid
            else (self.user_repo.get_user_by_email(email) if email else None)
        )
        if user is None:
            return Response(
                {"detail": "Valid existing user_id or email is required to sign in"},
                status=status.HTTP_404_NOT_FOUND,
            )

        want_staff = bool(data.get("is_staff"))
        is_staff = False
        if want_staff:
            expected_secret = (
                self.developer_api_key
                if self.developer_api_key is not None
                else os.getenv("GATEWAY_DEVELOPER_API_KEY", "").strip()
            )
            provided_secret = str(data.get("staff_secret") or "").strip()
            if not expected_secret or not provided_secret or not hmac.compare_digest(
                provided_secret, expected_secret
            ):
                return Response(
                    {"detail": "Invalid staff_secret for staff session elevation"},
                    status=status.HTTP_403_FORBIDDEN,
                )
            is_staff = True

        cookie_val = dump_session_cookie(
            user_id=user["id"], email=user["email"], is_staff=is_staff
        )
        csrf_token = issue_csrf_token(request.COOKIES.get(CSRF_COOKIE_NAME))
        resp = Response(
            {
                "authenticated": True,
                "user_id": user["id"],
                "email": user["email"],
                "is_staff": is_staff,
                "csrf_token": csrf_token,
            }
        )
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            cookie_val,
            max_age=SESSION_MAX_AGE_SECONDS,
            httponly=True,
            samesite="Lax",
        )
        resp.set_cookie(
            CSRF_COOKIE_NAME,
            csrf_token,
            max_age=SESSION_MAX_AGE_SECONDS,
            httponly=False,
            samesite="Lax",
        )
        return resp

    def delete(self, request: Request) -> Response:
        _, err_resp = self._authenticate_gateway_and_actor(request, enforce_csrf=True)
        if err_resp is not None:
            return err_resp
        resp = Response({"authenticated": False, "logged_out": True})
        resp.delete_cookie(SESSION_COOKIE_NAME)
        return resp


# --- Queued Resource Views Bridging to Redis Streams ---


class GatewayHealthView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_to_redis(request, operation="health")


class GatewayCrawlPlanView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_to_redis(request, operation="crawl_plan")


class GatewayUserListCreateView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_to_redis(request, operation="users_list")

    def post(self, request: Request) -> Response:
        return self._dispatch_to_redis(request, operation="users_create")


class GatewayUserDetailView(BaseGatewayAdapterView):
    def get(self, request: Request, user_id: str) -> Response:
        return self._dispatch_to_redis(
            request, operation="users_get", path_params={"user_id": user_id}
        )

    def patch(self, request: Request, user_id: str) -> Response:
        return self._dispatch_to_redis(
            request, operation="users_update", path_params={"user_id": user_id}
        )

    def delete(self, request: Request, user_id: str) -> Response:
        return self._dispatch_to_redis(
            request, operation="users_delete", path_params={"user_id": user_id}
        )


class GatewayCompanyListCreateView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_to_redis(request, operation="companies_list")

    def post(self, request: Request) -> Response:
        return self._dispatch_to_redis(request, operation="companies_create")


class GatewayCompanyDetailView(BaseGatewayAdapterView):
    def get(self, request: Request, company_id: str) -> Response:
        return self._dispatch_to_redis(
            request, operation="companies_get", path_params={"company_id": company_id}
        )

    def patch(self, request: Request, company_id: str) -> Response:
        return self._dispatch_to_redis(
            request,
            operation="companies_update",
            path_params={"company_id": company_id},
        )

    def delete(self, request: Request, company_id: str) -> Response:
        return self._dispatch_to_redis(
            request,
            operation="companies_delete",
            path_params={"company_id": company_id},
        )


class GatewaySubscriptionListCreateView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_to_redis(request, operation="subscriptions_list")

    def post(self, request: Request) -> Response:
        return self._dispatch_to_redis(request, operation="subscriptions_create")


class GatewaySubscriptionDetailView(BaseGatewayAdapterView):
    def get(self, request: Request, subscription_id: str) -> Response:
        return self._dispatch_to_redis(
            request,
            operation="subscriptions_get",
            path_params={"subscription_id": subscription_id},
        )

    def patch(self, request: Request, subscription_id: str) -> Response:
        return self._dispatch_to_redis(
            request,
            operation="subscriptions_update",
            path_params={"subscription_id": subscription_id},
        )

    def delete(self, request: Request, subscription_id: str) -> Response:
        return self._dispatch_to_redis(
            request,
            operation="subscriptions_delete",
            path_params={"subscription_id": subscription_id},
        )
