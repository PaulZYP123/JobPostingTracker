"""Standalone Google OIDC ID-token verification for Cloud Scheduler and Cloud Tasks on Cloud Run."""
from __future__ import annotations

import hmac
import os
from typing import Any, Optional, Protocol


class OIDCAuthError(PermissionError):
    """Raised when an incoming Cloud Scheduler or Cloud Tasks OIDC bearer token fails verification."""


class BearerTokenVerifier(Protocol):
    def verify_bearer_token(self, auth_header: Optional[str]) -> dict[str, Any]: ...


class GoogleOIDCVerifier:
    """Verifies Google-signed OIDC ID tokens without requiring Django."""

    def __init__(
        self,
        *,
        expected_audiences: Optional[list[str]] = None,
        expected_service_account: Optional[str] = None,
    ) -> None:
        self.expected_audiences = [
            a.strip().rstrip("/") for a in (expected_audiences or []) if a and a.strip()
        ]
        self.expected_service_account = (expected_service_account or "").strip()
        self._request_adapter: Any = None

    @classmethod
    def from_env(
        cls,
        *,
        audience_env: str,
        service_account_env: str,
        fallback_audience_env: Optional[str] = None,
        fallback_service_account_env: Optional[str] = None,
    ) -> Optional["GoogleOIDCVerifier"]:
        raw_aud = os.getenv(audience_env, "").strip()
        if not raw_aud and fallback_audience_env:
            raw_aud = os.getenv(fallback_audience_env, "").strip()
        raw_sa = os.getenv(service_account_env, "").strip()
        if not raw_sa and fallback_service_account_env:
            raw_sa = os.getenv(fallback_service_account_env, "").strip()
        if not raw_aud and not raw_sa:
            return None
        audiences = [a.strip() for a in raw_aud.split(",") if a.strip()]
        return cls(expected_audiences=audiences, expected_service_account=raw_sa)

    def _get_google_request(self) -> Any:
        if self._request_adapter is None:
            from google.auth.transport import requests as google_requests

            self._request_adapter = google_requests.Request()
        return self._request_adapter

    def verify_bearer_token(self, auth_header: Optional[str]) -> dict[str, Any]:
        if not auth_header:
            raise OIDCAuthError("Missing Authorization header")
        parts = auth_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise OIDCAuthError("Invalid Authorization header; expected Bearer OIDC token")
        token = parts[1].strip()

        from google.oauth2 import id_token

        audiences_to_try: list[Optional[str]] = []
        for aud in self.expected_audiences:
            audiences_to_try.append(aud)
            if not aud.endswith("/"):
                audiences_to_try.append(aud + "/")
        if not audiences_to_try:
            audiences_to_try = [None]

        claims: Optional[dict[str, Any]] = None
        last_err: Optional[Exception] = None
        for aud in audiences_to_try:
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
            raise OIDCAuthError(f"Invalid Google OIDC ID token: {last_err}") from last_err

        issuer = str(claims.get("iss") or "")
        if issuer not in ("accounts.google.com", "https://accounts.google.com"):
            raise OIDCAuthError(f"Unexpected OIDC issuer: {issuer}")

        if self.expected_service_account:
            token_email = str(claims.get("email") or "")
            if not hmac.compare_digest(token_email, self.expected_service_account):
                raise OIDCAuthError(f"Unauthorized service account: {token_email}")
            if claims.get("email_verified") is False:
                raise OIDCAuthError("Service account email is not verified")

        return claims
