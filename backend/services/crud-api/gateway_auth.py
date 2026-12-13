"""Gateway OIDC ID-token verification, Django signed session/CSRF, and permissions."""

from __future__ import annotations

import hmac
import os
import secrets
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from django.core import signing
from rest_framework.request import Request


SESSION_COOKIE_NAME = "jobalerts_session"
CSRF_COOKIE_NAME = "csrftoken"
SESSION_SALT = "jobalerts.v5.session"
SESSION_MAX_AGE_SECONDS = 86400 * 7
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class GatewayAuthError(PermissionError):
    """Raised when Google Cloud API Gateway OIDC ID-token verification fails."""


class CSRFVerificationError(PermissionError):
    """Raised when a state-changing browser session request fails CSRF checks."""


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


def issue_csrf_token(existing: Optional[str] = None) -> str:
    if existing and len(existing) >= 32:
        return existing
    return secrets.token_urlsafe(32)


def dump_session_cookie(*, user_id: str, email: str, is_staff: bool) -> str:
    payload = {
        "user_id": user_id,
        "email": email,
        "is_staff": bool(is_staff),
    }
    return signing.dumps(payload, salt=SESSION_SALT)


def load_session_cookie(raw_cookie: Optional[str]) -> Optional[dict[str, Any]]:
    if not raw_cookie:
        return None
    try:
        data = signing.loads(
            raw_cookie,
            salt=SESSION_SALT,
            max_age=SESSION_MAX_AGE_SECONDS,
        )
        if isinstance(data, dict) and data.get("user_id"):
            return data
    except signing.BadSignature:
        return None
    return None


def resolve_actor_and_verify_csrf(
    request: Request,
    *,
    developer_api_key: Optional[str] = None,
    enforce_csrf_on_session: bool = True,
) -> ActorContext:
    """Resolve user/staff identity from Django signed session cookie or developer key, and enforce CSRF."""
    configured_dev_key = (
        developer_api_key
        if developer_api_key is not None
        else os.getenv("GATEWAY_DEVELOPER_API_KEY", "").strip()
    )

    # 1. Developer CLI credential (X-Developer-Key or X-Forwarded-Authorization: Bearer <key>)
    if configured_dev_key:
        header_dev = (request.headers.get("X-Developer-Key") or "").strip()
        fwd_auth = (request.headers.get("X-Forwarded-Authorization") or "").strip()
        if fwd_auth.lower().startswith("bearer "):
            fwd_token = fwd_auth.split(" ", 1)[1].strip()
        else:
            fwd_token = ""
        if (header_dev and hmac.compare_digest(header_dev, configured_dev_key)) or (
            fwd_token and hmac.compare_digest(fwd_token, configured_dev_key)
        ):
            return ActorContext(
                authenticated=True,
                user_id="staff_developer",
                email="developer@jobtracker.fit",
                is_staff=True,
                auth_method="developer_key",
            )

    # 2. Same-origin Django signed session cookie + CSRF validation
    raw_session = request.COOKIES.get(SESSION_COOKIE_NAME)
    session_data = load_session_cookie(raw_session)
    if session_data is not None:
        if enforce_csrf_on_session and request.method.upper() in UNSAFE_METHODS:
            csrf_cookie = (request.COOKIES.get(CSRF_COOKIE_NAME) or "").strip()
            csrf_header = (
                request.headers.get("X-CSRFToken")
                or request.headers.get("X-Csrf-Token")
                or ""
            ).strip()
            if (
                not csrf_cookie
                or not csrf_header
                or not hmac.compare_digest(csrf_cookie, csrf_header)
            ):
                raise CSRFVerificationError(
                    "CSRF verification failed: missing or mismatched X-CSRFToken header"
                )
        return ActorContext(
            authenticated=True,
            user_id=str(session_data["user_id"]),
            email=str(session_data.get("email") or ""),
            is_staff=bool(session_data.get("is_staff")),
            auth_method="django_session",
        )

    return ActorContext()
