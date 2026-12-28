"""V6 Task 10 automated tests: Google auth, account-link confirmation, cross-instance sessions,
CSRF, idempotency, V6 preferences, unsubscribe, and Angular/Nginx/rollback contracts."""

from __future__ import annotations

from datetime import timedelta
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Optional
import uuid

import httpx
import psycopg
import pytest

from databases.db import DatabaseConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.notification.unsubscribe import unsubscribe_url


REPO_ROOT = Path(__file__).resolve().parents[4]
CRUD_API_DIR = REPO_ROOT / "backend" / "services" / "crud-api"
ANGULAR_DIR = REPO_ROOT / "frontend-angular"
REACT_DIR = REPO_ROOT / "frontend"

VALID_GW_TOKEN = "task10-valid-gateway-oidc-token"
DEV_API_KEY = "task10-dev-secret"


class FakeGatewayOIDCVerifier:
    """Simulates Google Cloud API Gateway OIDC verification."""

    def verify_bearer_token(self, auth_header: Optional[str]) -> dict[str, Any]:
        from gateway_auth import GatewayAuthError

        if not auth_header or auth_header.strip() != f"Bearer {VALID_GW_TOKEN}":
            raise GatewayAuthError("Invalid gateway bearer token")
        return {
            "iss": "https://accounts.google.com",
            "aud": "https://staging.jobtracker.test/gateway",
            "email": "v6-stg-gateway@project.iam.gserviceaccount.com",
            "email_verified": True,
        }


def _gw_headers(**extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {VALID_GW_TOKEN}"}
    headers.update(extra)
    return headers


def _create_isolated_db(cluster_socket: str, db_name: str) -> DatabaseConfig:
    with psycopg.connect(
        host=cluster_socket, port=5432, user="tester", dbname="postgres", autocommit=True
    ) as conn:
        conn.execute(f'CREATE DATABASE "{db_name}"')
    return DatabaseConfig(
        host=cluster_socket,
        port=5432,
        user="tester",
        password="",
        database=db_name,
        engine="postgres",
    )


def _drop_isolated_db(cluster_socket: str, db_name: str) -> None:
    with psycopg.connect(
        host=cluster_socket, port=5432, user="tester", dbname="postgres", autocommit=True
    ) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (db_name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')


@pytest.fixture()
def auth_cluster(cluster, monkeypatch):
    """Spin up two independent Django WSGI instances sharing one isolated PostgreSQL database."""
    if str(CRUD_API_DIR) not in sys.path:
        sys.path.insert(0, str(CRUD_API_DIR))

    suffix = uuid.uuid4().hex[:8]
    users_db = f"v6_t10_users_{suffix}"
    subs_db = f"v6_t10_subs_{suffix}"
    user_cfg = _create_isolated_db(cluster, users_db)
    sub_cfg = _create_isolated_db(cluster, subs_db)

    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "settings")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "task10-google-client.apps.googleusercontent.com")
    monkeypatch.setenv("EMAIL_UNSUBSCRIBE_SECRET", "u" * 40)
    monkeypatch.setenv("EMAIL_UNSUBSCRIBE_URL", "https://testserver/api/v1/unsubscribe")
    monkeypatch.delenv("CRUD_SCHEMA_MANAGED", raising=False)

    import django
    from django.apps import apps

    if not apps.ready:
        django.setup()

    from django.conf import settings
    from django.core.management import call_command
    from django.db import connections

    prev_db_cfg = dict(connections.databases["default"])
    prev_settings_db = dict(settings.DATABASES["default"])
    new_db_cfg = {
        **prev_db_cfg,
        "ENGINE": "django.db.backends.postgresql",
        "NAME": user_cfg.database,
        "HOST": user_cfg.host,
        "PORT": user_cfg.port,
        "USER": user_cfg.user,
        "PASSWORD": user_cfg.password,
        "OPTIONS": {},
    }
    connections["default"].close()
    connections.databases["default"] = dict(new_db_cfg)
    settings.DATABASES["default"] = dict(new_db_cfg)

    call_command("migrate", verbosity=0)

    import app as crud_app_mod
    import redis_streams

    transport = redis_streams.InMemoryStreamTransport()
    app_a = crud_app_mod.create_app(
        user_config=user_cfg,
        sub_config=sub_cfg,
        token_verifier=FakeGatewayOIDCVerifier(),
        stream_transport=transport,
        developer_api_key=DEV_API_KEY,
    )
    app_b = crud_app_mod.create_app(
        user_config=user_cfg,
        sub_config=sub_cfg,
        token_verifier=FakeGatewayOIDCVerifier(),
        stream_transport=transport,
        start_stream_worker=False,
        developer_api_key=DEV_API_KEY,
    )

    try:
        yield {
            "app_a": app_a,
            "app_b": app_b,
            "user_repo": app_a.state.user_repo,
            "sub_repo": app_a.state.sub_repo,
            "user_cfg": user_cfg,
            "sub_cfg": sub_cfg,
        }
    finally:
        app_b.close()
        app_a.close()
        connections["default"].close()
        connections.databases["default"] = prev_db_cfg
        settings.DATABASES["default"] = prev_settings_db
        _drop_isolated_db(cluster, users_db)
        _drop_isolated_db(cluster, subs_db)


def _new_client(wsgi_app) -> httpx.Client:
    return httpx.Client(
        transport=httpx.WSGITransport(app=wsgi_app),
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
    )


def _mock_google_sign_in(
    client: httpx.Client,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sub: str,
    email: str,
    exp_offset: int = 3600,
    email_verified: bool = True,
    nonce_override: Optional[str] = None,
    issuer: Optional[str] = "https://accounts.google.com",
    credential: Optional[str] = None,
) -> tuple[httpx.Response, dict[str, Any]]:
    import browser_auth

    challenge = client.get("/gateway/api/v1/auth/csrf", headers=_gw_headers()).json()
    claims: dict[str, Any] = {
        "sub": sub,
        "email": email,
        "email_verified": email_verified,
        "nonce": challenge["nonce"] if nonce_override is None else nonce_override,
        "exp": int(time.time()) + exp_offset,
    }
    if issuer is not None:
        claims["iss"] = issuer

    def _verify(token, transport, audience):
        assert audience == "task10-google-client.apps.googleusercontent.com"
        return claims

    monkeypatch.setattr(browser_auth.id_token, "verify_oauth2_token", _verify)
    resp = client.post(
        "/gateway/api/v1/auth/session",
        headers=_gw_headers(**{"X-CSRFToken": challenge["csrf_token"]}),
        json={"credential": credential or f"jwt-{uuid.uuid4().hex}"},
    )
    return resp, challenge


def test_google_id_token_validation_expiry_and_account_creation(auth_cluster, monkeypatch) -> None:
    """Valid Google ID tokens create an account and DB session; expired/bad tokens are rejected."""
    import browser_auth
    from django.contrib.sessions.models import Session

    app_a = auth_cluster["app_a"]
    user_repo: UserRepository = auth_cluster["user_repo"]

    with _new_client(app_a) as client:
        # Expired Google ID token -> 403, no user created
        expired_resp, _ = _mock_google_sign_in(
            client, monkeypatch, sub="sub-expired", email="expired@example.org", exp_offset=-30
        )
        assert expired_resp.status_code == 403
        assert user_repo.get_user_by_email("expired@example.org") is None

        # Unverified email -> 403
        unverified_resp, _ = _mock_google_sign_in(
            client, monkeypatch, sub="sub-unv", email="unv@example.org", email_verified=False
        )
        assert unverified_resp.status_code == 403

        # Wrong nonce -> 403
        bad_nonce_resp, _ = _mock_google_sign_in(
            client, monkeypatch, sub="sub-nonce", email="nonce@example.org", nonce_override="wrong"
        )
        assert bad_nonce_resp.status_code == 403

        # Wrong issuer -> 403
        bad_iss_resp, _ = _mock_google_sign_in(
            client, monkeypatch, sub="sub-iss", email="iss@example.org", issuer="https://evil.example"
        )
        assert bad_iss_resp.status_code == 403

        # Signature / audience error from Google library -> 403
        ch = client.get("/gateway/api/v1/auth/csrf", headers=_gw_headers()).json()
        monkeypatch.setattr(
            browser_auth.id_token,
            "verify_oauth2_token",
            lambda *a, **kw: (_ for _ in ()).throw(ValueError("Token expired or invalid signature")),
        )
        assert (
            client.post(
                "/gateway/api/v1/auth/session",
                headers=_gw_headers(**{"X-CSRFToken": ch["csrf_token"]}),
                json={"credential": "forged-jwt"},
            ).status_code
            == 403
        )

        # Valid Google ID token -> creates subscriber profile + DB session + secure HttpOnly cookie
        token_value = f"valid-jwt-{uuid.uuid4().hex}"
        ok_resp, challenge = _mock_google_sign_in(
            client,
            monkeypatch,
            sub="google-sub-new-user",
            email="NewUser@Example.org",
            credential=token_value,
        )
        assert ok_resp.status_code == 200
        body = ok_resp.json()
        assert body["authenticated"] is True
        assert body["email"] == "newuser@example.org"
        assert body["is_staff"] is False
        assert body["auth_method"] == "django_session"
        assert body["csrf_token"]
        uid = body["user_id"]
        assert user_repo.get_user(uid) is not None

        set_cookie = ok_resp.headers.get("set-cookie", "")
        assert "jobalerts_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "Secure" in set_cookie
        assert "SameSite=Lax" in set_cookie

        session_key = client.cookies.get("jobalerts_session")
        assert session_key
        assert Session.objects.filter(session_key=session_key).exists()

        # Restores session from PostgreSQL
        restored = client.get("/gateway/api/v1/auth/session", headers=_gw_headers())
        assert restored.status_code == 200
        assert restored.json()["authenticated"] is True
        assert restored.json()["user_id"] == uid

        # Replaying the exact same Google ID token is rejected (403)
        replay = client.post(
            "/gateway/api/v1/auth/session",
            headers=_gw_headers(
                **{
                    "X-CSRFToken": challenge["csrf_token"],
                    "Cookie": f"csrftoken={challenge['csrf_token']}",
                }
            ),
            json={"credential": token_value},
        )
        assert replay.status_code == 403


def test_owner_confirmation_required_before_linking_existing_account(auth_cluster, monkeypatch) -> None:
    """Existing unlinked account is NEVER auto-linked; requires explicit owner confirmation."""
    app_a = auth_cluster["app_a"]
    app_b = auth_cluster["app_b"]
    user_repo: UserRepository = auth_cluster["user_repo"]
    sub_repo: SubscriptionRepository = auth_cluster["sub_repo"]

    # Seed an existing pre-OAuth account with preferences and an active subscription
    user_repo.create_user(
        user_id="usr_legacy_owner",
        email="owner@example.org",
        display_name="Legacy Owner",
        target_titles=["Backend Engineer"],
        target_employment_type=["Full-time"],
        locations=["Toronto"],
    )
    sub_repo.create_company(
        company_id="mozilla", name="Mozilla", career_url="https://job-boards.greenhouse.io/mozilla"
    )
    sub_repo.create_subscription(user_id="usr_legacy_owner", company_id="mozilla")

    with _new_client(app_a) as client_a, _new_client(app_b) as client_b:
        # Step 1: First Google sign-in matching existing email MUST NOT log in or link yet -> 409
        pending_resp, _ = _mock_google_sign_in(
            client_a, monkeypatch, sub="google-sub-owner", email="owner@example.org"
        )
        assert pending_resp.status_code == 409
        pending_body = pending_resp.json()
        assert pending_body["authenticated"] is False
        assert pending_body["link_confirmation_required"] is True
        assert pending_body["error_code"] == "account_link_confirmation_required"
        assert pending_body["email"] == "owner@example.org"
        link_token = pending_body["link_token"]
        confirm_csrf = pending_body["csrf_token"]
        assert link_token and confirm_csrf

        # Before confirmation: session is unauthenticated and protected APIs return 401
        sess = client_a.get("/gateway/api/v1/auth/session", headers=_gw_headers()).json()
        assert sess["authenticated"] is False
        assert sess["user_id"] is None
        assert (
            client_a.get("/gateway/api/v1/subscriptions", headers=_gw_headers()).status_code == 401
        )
        # No identity row created yet
        import browser_auth

        assert browser_auth.get_google_profile(user_repo, browser_auth.digest("google-sub-owner")) is None

        # Step 2: Tampered link token or another browser session cannot hijack the confirmation
        other_csrf = client_b.get("/gateway/api/v1/auth/csrf", headers=_gw_headers()).json()["csrf_token"]
        hijack = client_b.post(
            "/gateway/api/v1/auth/session",
            headers=_gw_headers(**{"X-CSRFToken": other_csrf}),
            json={"confirm_link": True, "link_token": link_token},
        )
        assert hijack.status_code == 403

        # Missing CSRF fails with 403
        no_csrf = client_a.post(
            "/gateway/api/v1/auth/session",
            headers=_gw_headers(),
            json={"confirm_link": True, "link_token": link_token},
        )
        assert no_csrf.status_code == 403

        # Wrong token invalidates pending challenge and stays unlinked
        wrong_token = client_a.post(
            "/gateway/api/v1/auth/session",
            headers=_gw_headers(**{"X-CSRFToken": confirm_csrf}),
            json={"confirm_link": True, "link_token": "tampered-token"},
        )
        assert wrong_token.status_code == 403
        assert browser_auth.get_google_profile(user_repo, browser_auth.digest("google-sub-owner")) is None

        # Step 3: Cancel flow leaves account unlinked
        pending_cancel, _ = _mock_google_sign_in(
            client_a, monkeypatch, sub="google-sub-owner", email="owner@example.org"
        )
        assert pending_cancel.status_code == 409
        cancel_resp = client_a.post(
            "/gateway/api/v1/auth/session",
            headers=_gw_headers(**{"X-CSRFToken": pending_cancel.json()["csrf_token"]}),
            json={"cancel_link": True},
        )
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["authenticated"] is False
        assert browser_auth.get_google_profile(user_repo, browser_auth.digest("google-sub-owner")) is None

        # Step 4: Fresh sign-in + explicit owner confirmation across Instance B links the account!
        pending_ok, _ = _mock_google_sign_in(
            client_a, monkeypatch, sub="google-sub-owner", email="owner@example.org"
        )
        assert pending_ok.status_code == 409
        pre_session = client_a.cookies.get("jobalerts_session")
        pre_csrf_cookie = client_a.cookies.get("csrftoken")
        assert pre_session and pre_csrf_cookie

        # Forward the pre-auth session & CSRF cookie to Instance B to verify cross-instance confirmation
        client_b.cookies.clear()
        client_b.cookies.set("jobalerts_session", pre_session, domain="testserver.local")
        client_b.cookies.set("csrftoken", pre_csrf_cookie, domain="testserver.local")
        confirmed = client_b.post(
            "/gateway/api/v1/auth/session",
            headers=_gw_headers(**{"X-CSRFToken": pending_ok.json()["csrf_token"]}),
            json={"confirm_link": True, "link_token": pending_ok.json()["link_token"]},
        )
        assert confirmed.status_code == 200
        conf_body = confirmed.json()
        assert conf_body["authenticated"] is True
        assert conf_body["user_id"] == "usr_legacy_owner"
        assert conf_body["email"] == "owner@example.org"
        assert conf_body["linked_existing_account"] is True
        # Session key rotated after confirmation (prevents session fixation)
        rotated_session = confirmed.cookies.get("jobalerts_session")
        assert rotated_session and rotated_session != pre_session

        # Existing subscriptions and preferences remain intact!
        subs = client_b.get("/gateway/api/v1/subscriptions", headers=_gw_headers()).json()
        assert [s["company_id"] for s in subs] == ["mozilla"]
        profile = client_b.get("/gateway/api/v1/users/usr_legacy_owner", headers=_gw_headers()).json()
        assert profile["target_titles"] == ["Backend Engineer"]
        assert profile["target_employment_type"] == ["Full-time"]

        # Step 5: Returning login with same Google sub succeeds directly without re-prompting
        returning, _ = _mock_google_sign_in(
            client_b, monkeypatch, sub="google-sub-owner", email="owner@example.org"
        )
        assert returning.status_code == 200
        assert returning.json()["user_id"] == "usr_legacy_owner"

        # Step 6: A different Google subject with the same email is rejected (403, no hijack)
        attacker, _ = _mock_google_sign_in(
            client_a, monkeypatch, sub="google-sub-attacker", email="owner@example.org"
        )
        assert attacker.status_code == 403


def test_cross_instance_session_restoration_logout_cookie_removal_and_expiry(
    auth_cluster, monkeypatch
) -> None:
    """DB-backed sessions restore across instances, revoke immediately across instances on logout,
    clear cookies on logout, and stop working once expired in PostgreSQL."""
    from django.contrib.sessions.models import Session
    from django.utils import timezone

    app_a = auth_cluster["app_a"]
    app_b = auth_cluster["app_b"]

    with _new_client(app_a) as client_a, _new_client(app_b) as client_b:
        login_resp, _ = _mock_google_sign_in(
            client_a, monkeypatch, sub="sub-cross-inst", email="cross@example.org"
        )
        assert login_resp.status_code == 200
        uid = login_resp.json()["user_id"]
        csrf_a = login_resp.json()["csrf_token"]
        session_cookie = client_a.cookies.get("jobalerts_session")
        assert session_cookie

        # Instance B restores the exact same session from PostgreSQL
        client_b.cookies.clear()
        client_b.cookies.set("jobalerts_session", session_cookie, domain="testserver.local")
        restored_b = client_b.get("/gateway/api/v1/auth/session", headers=_gw_headers())
        assert restored_b.status_code == 200
        assert restored_b.json()["authenticated"] is True
        assert restored_b.json()["user_id"] == uid
        assert (
            client_b.get(f"/gateway/api/v1/users/{uid}", headers=_gw_headers()).status_code == 200
        )

        # Logout on Instance A removes cookies and deletes PostgreSQL session row
        logout_resp = client_a.delete(
            "/gateway/api/v1/auth/session",
            headers=_gw_headers(**{"X-CSRFToken": csrf_a}),
        )
        assert logout_resp.status_code == 200
        assert logout_resp.json() == {"authenticated": False, "logged_out": True}

        set_cookies = logout_resp.headers.get_list("set-cookie")
        joined_cookies = "\n".join(set_cookies)
        assert "jobalerts_session=" in joined_cookies
        assert "csrftoken=" in joined_cookies
        assert any("jobalerts_session=\"\"" in c or "Max-Age=0" in c for c in set_cookies)
        assert not Session.objects.filter(session_key=session_cookie).exists()

        # Cross-instance logout: Instance B immediately rejects the old session cookie!
        b_after_logout = client_b.get("/gateway/api/v1/auth/session", headers=_gw_headers())
        assert b_after_logout.status_code == 200
        assert b_after_logout.json()["authenticated"] is False
        assert (
            client_b.get(f"/gateway/api/v1/users/{uid}", headers=_gw_headers()).status_code == 401
        )

        # Sign in again, then expire the DB session row -> rejected immediately on both instances
        login2, _ = _mock_google_sign_in(
            client_a, monkeypatch, sub="sub-cross-inst", email="cross@example.org"
        )
        assert login2.status_code == 200
        expiring_key = client_a.cookies.get("jobalerts_session")
        assert expiring_key
        Session.objects.filter(session_key=expiring_key).update(
            expire_date=timezone.now() - timedelta(minutes=5)
        )

        assert (
            client_a.get("/gateway/api/v1/auth/session", headers=_gw_headers()).json()[
                "authenticated"
            ]
            is False
        )
        assert (
            client_a.get(f"/gateway/api/v1/users/{uid}", headers=_gw_headers()).status_code == 401
        )
        client_b.cookies.clear()
        client_b.cookies.set("jobalerts_session", expiring_key, domain="testserver.local")
        assert (
            client_b.get("/gateway/api/v1/auth/session", headers=_gw_headers()).json()[
                "authenticated"
            ]
            is False
        )


def test_cross_user_isolation_csrf_idempotency_and_v6_preferences(auth_cluster, monkeypatch) -> None:
    """Verify denial of another user's records, CSRF checks, write idempotency, editable V6
    preferences (titles, locations, employment types), notification toggle, and public unsubscribe."""
    app_a = auth_cluster["app_a"]
    sub_repo: SubscriptionRepository = auth_cluster["sub_repo"]

    sub_repo.create_company(
        company_id="stripe", name="Stripe", career_url="https://stripe.com/jobs"
    )
    sub_repo.create_company(
        company_id="shopify", name="Shopify", career_url="https://www.shopify.com/careers"
    )

    with _new_client(app_a) as alice_client, _new_client(app_a) as bob_client:
        alice_login, _ = _mock_google_sign_in(
            alice_client, monkeypatch, sub="sub-alice", email="alice@example.org"
        )
        bob_login, _ = _mock_google_sign_in(
            bob_client, monkeypatch, sub="sub-bob", email="bob@example.org"
        )
        alice_id = alice_login.json()["user_id"]
        alice_csrf = alice_login.json()["csrf_token"]
        bob_id = bob_login.json()["user_id"]
        bob_csrf = bob_login.json()["csrf_token"]

        # Bob subscribes to Shopify
        bob_sub = bob_client.post(
            "/gateway/api/v1/subscriptions",
            headers=_gw_headers(**{"X-CSRFToken": bob_csrf, "X-Idempotency-Key": "bob-sub-1"}),
            json={"company_id": "shopify"},
        )
        assert bob_sub.status_code == 201
        bob_sub_id = bob_sub.json()["id"]

        # Alice subscribes to Stripe with write idempotency key; replay executes once
        idem_sub = f"idem-alice-sub-{uuid.uuid4().hex}"
        s1 = alice_client.post(
            "/gateway/api/v1/subscriptions",
            headers=_gw_headers(**{"X-CSRFToken": alice_csrf, "X-Idempotency-Key": idem_sub}),
            json={"company_id": "stripe"},
        )
        s2 = alice_client.post(
            "/gateway/api/v1/subscriptions",
            headers=_gw_headers(**{"X-CSRFToken": alice_csrf, "X-Idempotency-Key": idem_sub}),
            json={"company_id": "stripe"},
        )
        assert s1.status_code == 201 and s2.status_code == 201
        assert s1.json()["id"] == s2.json()["id"]
        assert s2.headers.get("X-Idempotent-Replay") == "true"

        # Reusing the same idempotency key with a different payload -> 409 idempotency_conflict
        conflict = alice_client.post(
            "/gateway/api/v1/subscriptions",
            headers=_gw_headers(**{"X-CSRFToken": alice_csrf, "X-Idempotency-Key": idem_sub}),
            json={"company_id": "shopify"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["error_code"] == "idempotency_conflict"

        # Alice is denied access to Bob's profile and subscriptions
        assert alice_client.get(f"/gateway/api/v1/users/{bob_id}", headers=_gw_headers()).status_code == 403
        assert (
            alice_client.patch(
                f"/gateway/api/v1/users/{bob_id}",
                headers=_gw_headers(**{"X-CSRFToken": alice_csrf}),
                json={"notification_turned_on": False},
            ).status_code
            == 403
        )
        assert (
            alice_client.get(
                f"/gateway/api/v1/subscriptions/{bob_sub_id}", headers=_gw_headers()
            ).status_code
            == 403
        )
        assert (
            alice_client.delete(
                f"/gateway/api/v1/subscriptions/{bob_sub_id}",
                headers=_gw_headers(**{"X-CSRFToken": alice_csrf}),
            ).status_code
            == 403
        )
        assert (
            alice_client.post(
                "/gateway/api/v1/subscriptions",
                headers=_gw_headers(**{"X-CSRFToken": alice_csrf}),
                json={"user_id": bob_id, "company_id": "stripe"},
            ).status_code
            == 403
        )
        # Even passing ?user_id=<bob_id> returns only Alice's subscriptions
        alice_list = alice_client.get(
            f"/gateway/api/v1/subscriptions?user_id={bob_id}", headers=_gw_headers()
        ).json()
        assert [s["user_id"] for s in alice_list] == [alice_id]
        assert [s["company_id"] for s in alice_list] == ["stripe"]

        # Alice updates V6 preferences (titles, locations, employment types) with CSRF + idempotency
        pref_payload = {
            "display_name": "Alice Dev",
            "target_titles": ["Software Engineer", "Backend Engineer"],
            "locations": ["Toronto", "Remote"],
            "target_employment_type": ["Full-time", "Co-op"],
            "notification_turned_on": True,
        }
        pref_idem = f"idem-pref-{uuid.uuid4().hex}"
        pref_resp = alice_client.patch(
            f"/gateway/api/v1/users/{alice_id}",
            headers=_gw_headers(**{"X-CSRFToken": alice_csrf, "X-Idempotency-Key": pref_idem}),
            json=pref_payload,
        )
        assert pref_resp.status_code == 200
        saved = pref_resp.json()
        assert saved["target_titles"] == ["Software Engineer", "Backend Engineer"]
        assert saved["locations"] == ["Toronto", "Remote"]
        assert saved["target_employment_type"] == ["Full-time", "Co-op"]
        assert saved["notification_turned_on"] is True

        # Turning off notifications preserves preferences and subscriptions intact
        toggle_off = alice_client.patch(
            f"/gateway/api/v1/users/{alice_id}",
            headers=_gw_headers(**{"X-CSRFToken": alice_csrf}),
            json={"notification_turned_on": False},
        )
        assert toggle_off.status_code == 200
        off_data = toggle_off.json()
        assert off_data["notification_turned_on"] is False
        assert off_data["target_titles"] == ["Software Engineer", "Backend Engineer"]
        assert off_data["locations"] == ["Toronto", "Remote"]
        assert off_data["target_employment_type"] == ["Full-time", "Co-op"]
        assert off_data["followed_company_ids"] == ["stripe"]

        # Re-enable, then verify anonymous signed unsubscribe link works without a dashboard session
        assert (
            alice_client.patch(
                f"/gateway/api/v1/users/{alice_id}",
                headers=_gw_headers(**{"X-CSRFToken": alice_csrf}),
                json={"notification_turned_on": True},
            ).status_code
            == 200
        )

    alice_row = auth_cluster["user_repo"].get_user(alice_id)
    assert alice_row is not None
    link = unsubscribe_url(alice_row, int(time.time()))
    with _new_client(app_a) as anon:
        # Anonymous catalog search works while signed out
        hits = anon.get("/gateway/api/v1/companies?active_only=true&q=STRI", headers=_gw_headers())
        assert hits.status_code == 200
        assert [c["id"] for c in hits.json()] == ["stripe"]

        # Signed unsubscribe GET renders form without mutating consent
        get_unsub = anon.get(link)
        assert get_unsub.status_code == 200
        assert "Turn off all job alerts?" in get_unsub.text
        assert auth_cluster["user_repo"].get_user(alice_id)["notification_turned_on"] is True


def test_angular_workspace_nginx_deep_links_and_react_rollback_intact() -> None:
    """Verify Angular dashboard packaging, Nginx deep-link/same-origin proxy rules, and intact React rollback."""
    # 1. Angular workspace uses TypeScript, Angular Material, Reactive Forms, and RxJS
    pkg_path = ANGULAR_DIR / "package.json"
    assert pkg_path.is_file(), "frontend-angular/package.json must exist"
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    deps = pkg.get("dependencies", {})
    for required in (
        "@angular/core",
        "@angular/router",
        "@angular/forms",
        "@angular/material",
        "rxjs",
    ):
        assert required in deps, f"Missing Angular dependency: {required}"
    assert "typescript" in pkg.get("devDependencies", {}) or "typescript" in deps
    assert (ANGULAR_DIR / "angular.json").is_file()
    assert (ANGULAR_DIR / "Dockerfile").is_file()

    # 2. Nginx config handles deep links, excludes API/static assets, and proxies same-origin /api/
    nginx_conf = ANGULAR_DIR / "nginx" / "jobalerts-angular.conf"
    assert nginx_conf.is_file(), "frontend-angular/nginx/jobalerts-angular.conf must exist"
    conf_text = nginx_conf.read_text(encoding="utf-8")
    assert "try_files $uri $uri/ /index.html;" in conf_text
    assert "location /api/" in conf_text
    for header in ("Cookie", "X-CSRFToken", "X-Idempotency-Key", "Origin", "Referer", "X-Forwarded-Proto"):
        assert header in conf_text, f"Nginx proxy must forward {header}"

    # 3. React frontend remains untouched and available for independent rollback
    react_pkg = json.loads((REACT_DIR / "package.json").read_text(encoding="utf-8"))
    assert "react" in react_pkg.get("dependencies", {})
    assert (REACT_DIR / "src" / "App.tsx").is_file()
    assert (REACT_DIR / "nginx" / "jobalerts-frontend.conf").is_file()
