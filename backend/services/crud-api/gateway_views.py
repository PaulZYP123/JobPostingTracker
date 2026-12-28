"""Django HTTP Adapter views & Redis stream worker handler for Google Cloud API Gateway (V5)."""

from __future__ import annotations

import hmac
import secrets
import time
import uuid
from typing import Any, Callable, Optional

from django.contrib.auth import authenticate, login, logout
from django.conf import settings
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from databases.db import db_connection
from databases.write_receipts import execute_once
from databases.subscriptions.repository import (
    CompanyInUseError,
    InvalidCompanySelection,
    DuplicateCompanyError,
    DuplicateSubscriptionError,
    SubscriptionRepository,
)
from databases.users.repository import DuplicateUserError, UserRepository
from services.crawler.utils import slugify_company

import browser_auth
from discovery import DiscoveryWorkflow
from gateway_auth import (
    ActorContext,
    CSRFAPIException,
    CSRFVerificationError,
    DjangoSessionAuthentication,
    GatewayAuthAPIException,
    GatewayAuthError,
    GatewayTokenVerifier,
    browser_actor,
    csrf_token,
    verify_csrf,
    resolve_actor_and_verify_csrf,
)
from redis_streams import (
    AdapterStreamWorker,
    compute_request_fingerprint,
    AdapterStreamTimeoutError,
    AdapterStreamUnavailableError,
    RedisStreamBridge,
    StreamOperationRequest,
    resolve_adapter_wait_timeout,
)
from serializers import (
    CompanyCatalogSerializer,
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
    discovery_workflow: Optional[DiscoveryWorkflow] = None,
) -> Callable[[StreamOperationRequest], tuple[int, Any]]:
    """Build the backend worker handler executing queued CRUD operations from Redis Streams."""
    effective_wait, effective_deadline = resolve_adapter_wait_timeout(
        wait_timeout_seconds=wait_timeout_seconds,
        gateway_deadline_seconds=gateway_deadline_seconds,
    )

    def profiles(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        follows = sub_repo.followed_company_ids([row["id"] for row in rows])
        return [dict(row, followed_company_ids=follows[row["id"]]) for row in rows]

    def save_profile(data: dict[str, Any], user_id: Optional[str] = None) -> tuple[int, Any]:
        fields = dict(data)
        selected = fields.pop("followed_company_ids", [])
        try:
            # Keep the profile write uncommitted until the entire selection succeeds.
            with db_connection(user_repo.config) as conn:
                if user_id is None:
                    row = user_repo.create_user(connection=conn, **fields)
                else:
                    row = user_repo.update_user(user_id, connection=conn, **fields)
                if row is None:
                    return status.HTTP_404_NOT_FOUND, {"detail": f"User not found: {user_id}"}
                sub_repo.follow_companies(
                    row["id"], selected,
                    include_existing_jobs=row["new_subscriber_policy"] == "include_existing",
                )
        except InvalidCompanySelection as exc:
            return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": {"followed_company_ids": [str(exc)]}}
        except DuplicateUserError as exc:
            return status.HTTP_409_CONFLICT, {"detail": str(exc)}
        code = status.HTTP_201_CREATED if user_id is None else status.HTTP_200_OK
        return code, UserOutSerializer(profiles([row])[0]).data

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

        if op not in ("companies_list", "companies_get"):
            if not is_authed or not actor_uid:
                return status.HTTP_401_UNAUTHORIZED, {"detail": "Authentication required"}
            if not is_staff and op in (
                "users_create", "crawl_plan", "companies_create", "companies_update", "companies_delete"
            ):
                return status.HTTP_403_FORBIDDEN, {"detail": "Staff or developer access required"}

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
            if not is_staff:
                own = user_repo.get_user(actor_uid)
                rows = [own] if (own and (not active_only or own["is_active"])) else []
            else:
                rows = user_repo.list_users(active_only=active_only, limit=limit)
            return status.HTTP_200_OK, UserOutSerializer(profiles(rows), many=True).data

        if op == "users_create":
            ser = UserCreateSerializer(data=req.body)
            if not ser.is_valid():
                return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": ser.errors}
            return save_profile(ser.validated_data)

        if op in ("users_get", "users_update", "users_delete"):
            target_uid = p["user_id"]
            if not is_staff and actor_uid != target_uid:
                return status.HTTP_403_FORBIDDEN, {
                    "detail": "Subscribers may only access their own user record"
                }
            if op == "users_get":
                row = user_repo.get_user(target_uid)
                if row is None:
                    return status.HTTP_404_NOT_FOUND, {
                        "detail": f"User not found: {target_uid}"
                    }
                return status.HTTP_200_OK, UserOutSerializer(profiles([row])[0]).data

            if op == "users_update":
                ser = UserUpdateSerializer(data=req.body)
                if not ser.is_valid():
                    return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": ser.errors}
                return save_profile(ser.validated_data, target_uid)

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
        company_output = CompanyOutSerializer if is_staff else CompanyCatalogSerializer
        if op == "companies_list":
            active_only, err = _parse_bool_param(q, "active_only", default=False)
            if err:
                return err
            active_only = active_only or not is_staff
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
            return status.HTTP_200_OK, company_output(rows, many=True).data

        if op in ("companies_create", "companies_update", "companies_delete"):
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
                        human_review_needed=d["human_review_needed"],
                    )
                except DuplicateCompanyError as exc:
                    return status.HTTP_409_CONFLICT, {"detail": str(exc)}
                return status.HTTP_201_CREATED, CompanyOutSerializer(row).data

            cid = p["company_id"]
            if op == "companies_update":
                ser = CompanyUpdateSerializer(data=req.body)
                if not ser.is_valid():
                    return status.HTTP_422_UNPROCESSABLE_ENTITY, {"detail": ser.errors}
                try:
                    row = sub_repo.update_company(cid, **ser.validated_data)
                except DuplicateCompanyError as exc:
                    return status.HTTP_409_CONFLICT, {"detail": str(exc)}
                if row is None:
                    return status.HTTP_404_NOT_FOUND, {
                        "detail": f"Company not found: {cid}"
                    }
                return status.HTTP_200_OK, CompanyOutSerializer(row).data

            try:
                deleted = sub_repo.delete_company(cid)
            except CompanyInUseError as exc:
                return status.HTTP_409_CONFLICT, {"detail": str(exc)}
            if not deleted:
                return status.HTTP_404_NOT_FOUND, {
                    "detail": f"Company not found: {cid}"
                }
            return status.HTTP_200_OK, {"deleted": True, "company_id": cid}

        if op == "companies_get":
            cid = p["company_id"]
            row = sub_repo.get_company(cid)
            if row is None or (not is_staff and not row["is_active"]):
                return status.HTTP_404_NOT_FOUND, {
                    "detail": f"Company not found: {cid}"
                }
            return status.HTTP_200_OK, company_output(row).data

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
                actor_uid if not is_staff else (q.get("user_id") or None)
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
            if not is_staff and isinstance(payload, dict):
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
            if company is None or (not is_staff and not company["is_active"]):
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
                    target_locations=d["target_locations"],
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
            if not is_staff and existing["user_id"] != actor_uid:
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
                    target_locations=d.get("target_locations"),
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

        # --- Company Discovery ---
        if op in ("discovery_create", "discovery_get", "discovery_confirm"):
            if discovery_workflow is None:
                return status.HTTP_503_SERVICE_UNAVAILABLE, {
                    "detail": "Company discovery service is unavailable"
                }
            if op == "discovery_create":
                return discovery_workflow.submit_task(
                    user_id=actor_uid,
                    operation_key=req.idempotency_key or req.request_id,
                    name=body.get("name") or body.get("company_name"),
                    url=body.get("url") or body.get("career_url") or body.get("candidate_url"),
                )
            task_id = p["task_id"]
            if op == "discovery_get":
                return discovery_workflow.get_task_response(
                    task_id, actor_uid=actor_uid, is_staff=is_staff
                )
            return discovery_workflow.confirm_task(
                task_id, actor_uid=actor_uid, is_staff=is_staff
            )

        return status.HTTP_400_BAD_REQUEST, {"detail": f"Unknown operation: {op}"}

    if stream_backend_name == "direct":
        return _handle

    def handle(req: StreamOperationRequest) -> tuple[int, Any]:
        # Discovery already has its own durable operation and outbox.
        key = AdapterStreamWorker._resolve_idempotency_key(req)
        if key and req.operation.startswith(("users_", "companies_", "subscriptions_")):
            repo = user_repo if req.operation.startswith("users_") else sub_repo
            if repo.config.is_postgres:
                return execute_once(repo.config, key, compute_request_fingerprint(req), _handle, req)
        return _handle(req)

    return handle


class BaseGatewayAdapterView(APIView):
    """Base DRF view verifying API Gateway OIDC ID tokens, Django sessions, CSRF, and bridging to Redis."""

    authentication_classes = [DjangoSessionAuthentication]
    browser_only_auth: bool = False

    user_repo: UserRepository = None  # type: ignore[assignment]
    sub_repo: SubscriptionRepository = None  # type: ignore[assignment]
    token_verifier: GatewayTokenVerifier = None  # type: ignore[assignment]
    stream_bridge: RedisStreamBridge = None  # type: ignore[assignment]
    developer_api_key: Optional[str] = None

    def _resolve_request_id(self, request: Request) -> str:
        existing = getattr(request, "_gateway_request_id", None)
        if existing:
            return existing
        req_id = (request.headers.get("X-Request-ID") or "").strip() or f"req_{uuid.uuid4().hex}"
        request._gateway_request_id = req_id
        return req_id

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        req_id = self._resolve_request_id(request)
        if self.token_verifier is not None:
            try:
                self.token_verifier.verify_bearer_token(
                    request.headers.get("Authorization")
                )
            except GatewayAuthError as exc:
                raise GatewayAuthAPIException(str(exc), request_id=req_id) from exc
        super().initial(request, *args, **kwargs)

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, GatewayAuthAPIException):
            return Response(
                {
                    "detail": str(exc.detail),
                    "error_code": "gateway_auth_failed",
                    "retryable": False,
                    "request_id": exc.request_id,
                },
                status=status.HTTP_401_UNAUTHORIZED,
                headers={"X-Request-ID": exc.request_id, "X-Retryable": "false"},
            )
        if isinstance(exc, CSRFAPIException):
            req_id = exc.request_id or f"req_{uuid.uuid4().hex}"
            return Response(
                {
                    "detail": str(exc.detail),
                    "error_code": "csrf_failed",
                    "retryable": False,
                    "request_id": req_id,
                },
                status=status.HTTP_403_FORBIDDEN,
                headers={"X-Request-ID": req_id, "X-Retryable": "false"},
            )
        return super().handle_exception(exc)

    def _authenticate_gateway_and_actor(
        self,
        request: Request,
        *,
        browser_only: bool = False,
        request_id: Optional[str] = None,
    ) -> tuple[Optional[ActorContext], Optional[Response]]:
        req_id = request_id or self._resolve_request_id(request)
        try:
            actor = (
                browser_actor(request, self.user_repo)
                if browser_only
                else resolve_actor_and_verify_csrf(
                    request, user_repo=self.user_repo, developer_api_key=self.developer_api_key
                )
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

    def _dispatch_operation(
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

        if operation not in ("health", "companies_list", "companies_get"):
            if not actor.authenticated or not actor.user_id:
                return Response({"detail": "Authentication required"}, status=401,
                                headers={"X-Request-ID": req_id})
            if not actor.is_staff and (
                operation in ("users_create", "crawl_plan", "companies_create",
                              "companies_update", "companies_delete")
                or (path_params or {}).get("user_id", actor.user_id) != actor.user_id
            ):
                return Response({"detail": "Access denied"}, status=403,
                                headers={"X-Request-ID": req_id})

        query_dict = {k: request.query_params.get(k, "") for k in request.query_params}
        body_data = (
            request.data
            if request.method.upper() in ("POST", "PATCH", "PUT")
            else None
        )
        if (operation == "subscriptions_create" and not actor.is_staff
                and isinstance(body_data, dict) and body_data.get("user_id", actor.user_id) != actor.user_id):
            return Response({"detail": "Access denied"}, status=403,
                            headers={"X-Request-ID": req_id})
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
        if actor.authenticated:
            headers["Cache-Control"] = "no-store"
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


class AuthView(BaseGatewayAdapterView):
    browser_only_auth = True

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


class GatewayCSRFView(AuthView):
    def get(self, request: Request) -> Response:
        _, error = self._authenticate_gateway_and_actor(request, browser_only=True)
        if error is not None:
            return error
        token = csrf_token(request)
        return Response({"csrf_token": token, "nonce": browser_auth.digest(token)})


PENDING_GOOGLE_LINK_KEY = "_pending_google_link"
PENDING_GOOGLE_LINK_TTL_SECONDS = 600


class GatewaySessionView(AuthView):
    def get(self, request: Request) -> Response:
        actor, error = self._authenticate_gateway_and_actor(request, browser_only=True)
        return error if error is not None else Response(actor.to_dict())

    def post(self, request: Request) -> Response:
        _, error = self._authenticate_gateway_and_actor(request, browser_only=True)
        if error is not None:
            return error
        try:
            verify_csrf(request)
        except CSRFVerificationError as exc:
            return Response({"detail": str(exc), "error_code": "csrf_failed"}, status=403)

        data = request.data if isinstance(request.data, dict) else {}
        linked_existing = False

        if data.get("cancel_link") is True:
            request._request.session.pop(PENDING_GOOGLE_LINK_KEY, None)
            request._request.session.flush()
            return Response({"authenticated": False, "link_cancelled": True})

        if data.get("confirm_link") is True:
            pending = request._request.session.pop(PENDING_GOOGLE_LINK_KEY, None)
            raw_token = data.get("link_token")
            if (
                not isinstance(pending, dict)
                or not isinstance(raw_token, str)
                or not raw_token
                or int(pending.get("expires_at", 0)) <= int(time.time())
                or not hmac.compare_digest(
                    browser_auth.digest(raw_token),
                    str(pending.get("token_hash", "")),
                )
            ):
                request._request.session.flush()
                return Response(
                    {
                        "detail": "Account linking confirmation is invalid or expired.",
                        "error_code": "link_confirmation_invalid",
                    },
                    status=403,
                )
            try:
                user = authenticate(
                    request._request,
                    confirmed_link=pending,
                    user_repo=self.user_repo,
                )
            except browser_auth.InvalidLogin:
                user = None
            if user is None:
                request._request.session.flush()
                return Response(
                    {
                        "detail": "Account linking rejected.",
                        "error_code": "link_confirmation_invalid",
                    },
                    status=403,
                )
            linked_existing = True
        else:
            try:
                user = authenticate(
                    request._request,
                    credential=data.get("credential"),
                    csrf=request.headers.get("X-CSRFToken"),
                    user_repo=self.user_repo,
                )
            except browser_auth.AccountLinkConfirmationRequired as pending:
                link_token = secrets.token_urlsafe(32)
                request._request.session.flush()
                request._request.session[PENDING_GOOGLE_LINK_KEY] = {
                    "token_hash": browser_auth.digest(link_token),
                    "subject": pending.subject,
                    "user_id": pending.user_id,
                    "email": pending.email,
                    "expires_at": int(time.time()) + PENDING_GOOGLE_LINK_TTL_SECONDS,
                }
                request._request.session.modified = True
                return Response(
                    {
                        "authenticated": False,
                        "link_confirmation_required": True,
                        "error_code": "account_link_confirmation_required",
                        "detail": "An existing account with this email already exists. Confirm ownership to link your Google sign-in.",
                        "email": pending.email,
                        "link_token": link_token,
                        "csrf_token": csrf_token(request),
                    },
                    status=409,
                )
            except browser_auth.InvalidLogin:
                user = None
            except browser_auth.LoginUnavailable:
                return Response({"detail": "Google sign-in is temporarily unavailable"}, status=503)
            if user is None:
                return Response({"detail": "Google sign-in rejected"}, status=403)

        request._request.session.flush()
        login(request._request, user)
        request.user = user
        actor = browser_actor(request, self.user_repo)
        payload = {**actor.to_dict(), "csrf_token": csrf_token(request)}
        if linked_existing:
            payload["linked_existing_account"] = True
        return Response(payload)

    def delete(self, request: Request) -> Response:
        _, error = self._authenticate_gateway_and_actor(request, browser_only=True)
        if error is not None:
            return error
        try:
            verify_csrf(request)
        except CSRFVerificationError as exc:
            return Response({"detail": str(exc), "error_code": "csrf_failed"}, status=403)

        logout(request._request)
        response = Response({"authenticated": False, "logged_out": True})
        response.delete_cookie(settings.SESSION_COOKIE_NAME, samesite=settings.SESSION_COOKIE_SAMESITE)
        response.delete_cookie(settings.CSRF_COOKIE_NAME, samesite=settings.CSRF_COOKIE_SAMESITE)
        return response


# --- Queued Resource Views Bridging to Redis Streams ---


class GatewayHealthView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_operation(request, operation="health")


class GatewayCrawlPlanView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_operation(request, operation="crawl_plan")


class GatewayUserListCreateView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_operation(request, operation="users_list")

    def post(self, request: Request) -> Response:
        return self._dispatch_operation(request, operation="users_create")


class GatewayUserDetailView(BaseGatewayAdapterView):
    def get(self, request: Request, user_id: str) -> Response:
        return self._dispatch_operation(
            request, operation="users_get", path_params={"user_id": user_id}
        )

    def patch(self, request: Request, user_id: str) -> Response:
        return self._dispatch_operation(
            request, operation="users_update", path_params={"user_id": user_id}
        )

    def delete(self, request: Request, user_id: str) -> Response:
        return self._dispatch_operation(
            request, operation="users_delete", path_params={"user_id": user_id}
        )


class GatewayCompanyListCreateView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_operation(request, operation="companies_list")

    def post(self, request: Request) -> Response:
        return self._dispatch_operation(request, operation="companies_create")


class GatewayCompanyDetailView(BaseGatewayAdapterView):
    def get(self, request: Request, company_id: str) -> Response:
        return self._dispatch_operation(
            request, operation="companies_get", path_params={"company_id": company_id}
        )

    def patch(self, request: Request, company_id: str) -> Response:
        return self._dispatch_operation(
            request,
            operation="companies_update",
            path_params={"company_id": company_id},
        )

    def delete(self, request: Request, company_id: str) -> Response:
        return self._dispatch_operation(
            request,
            operation="companies_delete",
            path_params={"company_id": company_id},
        )


class GatewaySubscriptionListCreateView(BaseGatewayAdapterView):
    def get(self, request: Request) -> Response:
        return self._dispatch_operation(request, operation="subscriptions_list")

    def post(self, request: Request) -> Response:
        return self._dispatch_operation(request, operation="subscriptions_create")


class GatewaySubscriptionDetailView(BaseGatewayAdapterView):
    def get(self, request: Request, subscription_id: str) -> Response:
        return self._dispatch_operation(
            request,
            operation="subscriptions_get",
            path_params={"subscription_id": subscription_id},
        )

    def patch(self, request: Request, subscription_id: str) -> Response:
        return self._dispatch_operation(
            request,
            operation="subscriptions_update",
            path_params={"subscription_id": subscription_id},
        )

    def delete(self, request: Request, subscription_id: str) -> Response:
        return self._dispatch_operation(
            request,
            operation="subscriptions_delete",
            path_params={"subscription_id": subscription_id},
        )


class GatewayDiscoveryTaskListCreateView(BaseGatewayAdapterView):
    def post(self, request: Request) -> Response:
        return self._dispatch_operation(request, operation="discovery_create")


class GatewayDiscoveryTaskDetailView(BaseGatewayAdapterView):
    def get(self, request: Request, task_id: str) -> Response:
        return self._dispatch_operation(
            request, operation="discovery_get", path_params={"task_id": task_id}
        )


class GatewayDiscoveryTaskConfirmView(BaseGatewayAdapterView):
    def post(self, request: Request, task_id: str) -> Response:
        return self._dispatch_operation(
            request, operation="discovery_confirm", path_params={"task_id": task_id}
        )
