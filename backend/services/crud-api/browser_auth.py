"""Browser identity verification independent of the gateway service-account token."""

from __future__ import annotations

import hashlib
import os
import time

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from google.auth.exceptions import GoogleAuthError, TransportError
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from psycopg.errors import UniqueViolation
from pymysql.err import IntegrityError as MySQLIntegrityError

from databases.users.repository import DuplicateUserError


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class LoginUnavailable(Exception):
    pass


class InvalidLogin(Exception):
    pass


def verify_google(credential: object, csrf: str) -> tuple[str, str, int]:
    client = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    if not client:
        raise LoginUnavailable
    if not isinstance(credential, str) or not credential or len(credential) > 8192:
        raise InvalidLogin
    try:
        claims = id_token.verify_oauth2_token(credential, Request(), audience=client)
        email = claims.get("email")
        subject = claims.get("sub")
        if (
            claims.get("email_verified") is not True
            or claims.get("nonce") != digest(csrf)
            or not isinstance(subject, str)
            or not subject.strip()
            or not isinstance(email, str)
            or len(email) > 320
            or not isinstance(claims.get("exp"), int)
            or claims["exp"] <= int(time.time())
        ):
            raise InvalidLogin
        validate_email(email)
    except TransportError as exc:
        raise LoginUnavailable from exc
    except (GoogleAuthError, ValueError, ValidationError, TypeError) as exc:
        raise InvalidLogin from exc
    return digest(subject), email.lower(), claims["exp"]


def google_user(repo, credential: object, csrf: str) -> tuple[str, str]:
    subject, email, expires = verify_google(credential, csrf)
    try:
        bind_google_user(repo, subject, email, digest(str(credential)), expires)
    except (DuplicateUserError, UniqueViolation, MySQLIntegrityError) as exc:
        # The profile or identity was created by a concurrent request. Retry with a fresh token.
        raise InvalidLogin from exc
    return subject, email


def bind_google_user(
    repo, subject: str, email: str, credential_hash: str, expires: int
) -> None:
    with repo._connect() as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM auth_google_logins WHERE expires_at < %s", (int(time.time()),)
        )
        cur.execute(
            (
                "INSERT INTO auth_google_logins (credential_hash, expires_at) VALUES (%s, %s) "
                "ON CONFLICT DO NOTHING"
                if repo.config.is_postgres
                else "INSERT IGNORE INTO auth_google_logins (credential_hash, expires_at) VALUES (%s, %s)"
            ),
            (credential_hash, expires),
        )
        if cur.rowcount != 1:
            raise InvalidLogin
        cur.execute(
            "SELECT u.id, u.email, u.is_active FROM users u JOIN auth_google_identities g "
            "ON g.user_id = u.id WHERE g.subject_hash = %s",
            (subject,),
        )
        user = cur.fetchone()
        if user:
            if not user["is_active"] or user["email"].lower() != email:
                raise InvalidLogin
            return
        # Link an active pre-OAuth legacy profile if it has no Google subject binding yet,
        # while rejecting any attempt by a different Google subject to claim an already-linked account.
        cur.execute(
            "SELECT id, is_active FROM users WHERE email = %s FOR UPDATE",
            (email,),
        )
        existing = cur.fetchone()
        if existing:
            if not existing["is_active"]:
                raise InvalidLogin
            cur.execute(
                "SELECT subject_hash FROM auth_google_identities WHERE user_id = %s",
                (existing["id"],),
            )
            if cur.fetchone() is not None:
                raise InvalidLogin
            cur.execute(
                "INSERT INTO auth_google_identities (subject_hash, user_id) VALUES (%s, %s)",
                (subject, existing["id"]),
            )
            return
        created = repo.create_user(email=email, connection=conn)
        cur.execute(
            "INSERT INTO auth_google_identities (subject_hash, user_id) VALUES (%s, %s)",
            (subject, created["id"]),
        )


def get_google_profile(repo, subject: str):
    with repo._connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT u.id, u.email FROM users u JOIN auth_google_identities g "
            "ON g.user_id = u.id WHERE g.subject_hash = %s AND u.is_active = TRUE",
            (subject,),
        )
        return cur.fetchone()
