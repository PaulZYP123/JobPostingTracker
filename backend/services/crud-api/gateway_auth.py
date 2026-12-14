"""Gateway OIDC ID-token verification, Django database session/CSRF, and DRF authentication."""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from django.middleware.csrf import get_token
from rest_framework.authentication import CSRFCheck, SessionAuthentication
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.request import Request

from browser_auth import get_google_profile


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


class GatewayAuthError(PermissionError):
    """Raised when Google Cloud API Gateway OIDC ID-token verification fails."""


class CSRFVerificationError(PermissionError):
    """Raised when a state-changing browser session request fails CSRF checks."""


class GatewayAuthAPIException(APIException):
    status_code = 401
    default_code = "gateway_auth_failed"

    def __init__(self, detail: str, *, request_id: str) -> None:
        super().__init__(detail=detail)
        self.request_id = request_id


class CSRFAPIException(APIException):
    status_code = 403
    default_code = "csrf_failed"

    def __init__(self, detail: str, *, request_id: str = "") -> None:
        super().__init__(detail=detail)
        self.request_id = request_id


class GatewayTokenVerifier(Protocol):
    def verify_bearer_token(self, auth_header: Optional[str]) -> dict[str, Any]: ...


class GoogleOIDCTokenVerifier:
    """Verifies Google-signed OIDC ID tokens minted by Google Cloud API Gateway."""

    def __init__(
        self,
        *,
        expected_audiences: Optional[list[str]] = None,
        expected_service_account: Optional[str] = None,
    ) -> None:
        raw_aud = os.getenv(
            "GATEWAY_EXPECTED_AUDIENCE",
            "https://34-42-168-179.sslip.io/gateway",
        )
        self.expected_audiences = expected_audiences or [
            a.strip() for a in raw_aud.split(",") if a.strip()
        ]
        self.expected_service_account = (
            expected_service_account
            if expected_service_account is not None
            else os.getenv(
                "GATEWAY_EXPECTED_SERVICE_ACCOUNT",
                "jobalerts-gateway-sa@jobalerts-vm-7429.iam.gserviceaccount.com",
            ).strip()
        )
        self._request_adapter: Any = None

    def _get_google_request(self) -> Any:
        if self._request_adapter is None:
            from google.auth.transport import requests as google_requests

            self._request_adapter = google_requests.Request()
        return self._request_adapter

    def verify_bearer_token(self, auth_header: Optional[str]) -> dict[str, Any]:
        if not auth_header:
            raise GatewayAuthError("Missing Authorization header from API Gateway")
        parts = auth_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise GatewayAuthError("Invalid Authorization header; expected Bearer ID token")
        token = parts[1].strip()

        from google.oauth2 import id_token

        claims: Optional[dict[str, Any]] = None
        last_err: Optional[Exception] = None
        for aud in self.expected_audiences or [None]:  # type: ignore[list-item]
            try:
                claims = id_token.verify_oauth2_token(
                    token,
                    self._get_google_request(),
                    audience=aud,
                )
                break
            except Exception as exc:
                last_err = exc

        if claims is None:
            raise GatewayAuthError(
                f"Invalid Google OIDC ID token: {last_err}"
            ) from last_err

        issuer = str(claims.get("iss") or "")
        if issuer not in ("accounts.google.com", "https://accounts.google.com"):
            raise GatewayAuthError(f"Unexpected OIDC token issuer: {issuer}")

        if self.expected_service_account:
            token_email = str(claims.get("email") or "")
            if not hmac.compare_digest(token_email, self.expected_service_account):
                raise GatewayAuthError(
                    f"Unauthorized gateway service account: {token_email}"
                )
            if claims.get("email_verified") is False:
                raise GatewayAuthError("Gateway service account email is not verified")

        return claims


@dataclass(frozen=True)
class ActorContext:
    authenticated: bool = False
    user_id: Optional[str] = None
    email: Optional[str] = None
    is_staff: bool = False
    auth_method: str = "anonymous"

    def to_dict(self) -> dict[str, Any]:
        return {
            "authenticated": self.authenticated,
            "user_id": self.user_id,
            "email": self.email,
            "is_staff": self.is_staff,
            "auth_method": self.auth_method,
        }


class DjangoSessionAuthentication(SessionAuthentication):
    """DRF SessionAuthentication that preserves Django's session user and structured CSRF errors."""

    def authenticate(self, request: Request):
        user = getattr(request._request, "user", None)
        if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return None
        # Allow developer-key callers to bypass browser CSRF checks if a stale cookie is present.
        view = getattr(request, "parser_context", {}).get("view")
        if view is not None and not getattr(view, "browser_only_auth", False):
            dev_key = getattr(view, "developer_api_key", None)
            if matches_developer_key(request, developer_api_key=dev_key):
                return None
        try:
            self.enforce_csrf(request)
        except PermissionDenied as exc:
            req_id = getattr(request, "_gateway_request_id", "") or (
                request.headers.get("X-Request-ID") or ""
            ).strip()
            raise CSRFAPIException(str(exc), request_id=req_id) from exc
        return (user, None)


def csrf_token(request: Request) -> str:
    return get_token(request._request)


def verify_csrf(request: Request) -> None:
    # DRF APIView bypasses Django's default view check to support non-cookie clients.
    check = CSRFCheck(lambda req: None)
    check.process_request(request._request)
    reason = check.process_view(request._request, None, (), {})
    if reason:
        raise CSRFVerificationError(f"CSRF verification failed: {reason}")


def matches_developer_key(
    request: Request, *, developer_api_key: Optional[str] = None
) -> bool:
    configured_dev_key = (
        developer_api_key
        if developer_api_key is not None
        else os.getenv("GATEWAY_DEVELOPER_API_KEY", "").strip()
    )
    if not configured_dev_key:
        return False
    header_dev = (request.headers.get("X-Developer-Key") or "").strip()
    fwd_auth = (request.headers.get("X-Forwarded-Authorization") or "").strip()
    fwd_token = fwd_auth.split(" ", 1)[1].strip() if fwd_auth.lower().startswith("bearer ") else ""
    return bool(
        (header_dev and hmac.compare_digest(header_dev, configured_dev_key))
        or (fwd_token and hmac.compare_digest(fwd_token, configured_dev_key))
    )


def browser_actor(request: Request, user_repo) -> ActorContext:
    user = getattr(request._request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return ActorContext()
    username = user.get_username()
    if not username.startswith("google_"):
        return ActorContext()
    profile = get_google_profile(user_repo, username.removeprefix("google_"))
    if profile is None:
        return ActorContext()
    return ActorContext(
        authenticated=True,
        user_id=profile["id"],
        email=profile["email"],
        is_staff=bool(user.is_staff),
        auth_method="django_session",
    )


def resolve_actor_and_verify_csrf(
    request: Request,
    *,
    user_repo,
    developer_api_key: Optional[str] = None,
) -> ActorContext:
    """Resolve a developer credential or a Django browser session with CSRF."""
    if matches_developer_key(request, developer_api_key=developer_api_key):
        return ActorContext(
            authenticated=True,
            user_id="staff_developer",
            email="developer@jobtracker.fit",
            is_staff=True,
            auth_method="developer_key",
        )

    actor = browser_actor(request, user_repo)
    if actor.authenticated and request.method not in SAFE_METHODS:
        verify_csrf(request)
    return actor
