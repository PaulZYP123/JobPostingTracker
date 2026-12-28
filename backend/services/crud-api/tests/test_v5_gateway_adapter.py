"""Verification tests for V5 Google Cloud API Gateway + Django HTTP Adapter + Redis Streams."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
import sys
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from dotenv import load_dotenv

from databases.jobs.repository import MySQLConfig


REPO_ROOT = Path(__file__).resolve().parents[3]
CRUD_API_DIR = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")

VALID_GW_TOKEN = "valid-google-oidc-gateway-id-token"
DEV_API_KEY = "test-dev-secret-key"


def _load_crud_modules():
    if str(CRUD_API_DIR) not in sys.path:
        sys.path.insert(0, str(CRUD_API_DIR))
    spec = importlib.util.spec_from_file_location("crud_api_app_v5", CRUD_API_DIR / "app.py")
    assert spec and spec.loader
    app_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app_mod)
    import gateway_auth
    import redis_streams

    return app_mod.create_app, gateway_auth, redis_streams


class FakeOIDCVerifier:
    """Simulates Google OIDC ID-token verification for jobalerts-gateway-sa."""

    def __init__(self, expected_token: str = VALID_GW_TOKEN) -> None:
        self.expected_token = expected_token

    def verify_bearer_token(self, auth_header: Optional[str]) -> dict[str, Any]:
        from gateway_auth import GatewayAuthError

        if not auth_header or not auth_header.startswith("Bearer "):
            raise GatewayAuthError("Missing gateway Bearer ID token")
        token = auth_header.split(" ", 1)[1].strip()
        if token != self.expected_token:
            raise GatewayAuthError("Invalid or untrusted gateway OIDC ID token")
        return {
            "iss": "https://accounts.google.com",
            "aud": "https://34-42-168-179.sslip.io/gateway",
            "email": "jobalerts-gateway-sa@jobalerts-vm-7429.iam.gserviceaccount.com",
            "email_verified": True,
        }


def _build_stream_transport(redis_streams_mod):
    """Use real local Redis Streams if available on 127.0.0.1:6379, else InMemoryStreamTransport."""
    import uuid

    suffix = uuid.uuid4().hex[:8]
    try:
        transport = redis_streams_mod.RedisStreamTransport(
            redis_url=os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
            request_stream=f"jobalerts:test:req:{suffix}",
            response_stream=f"jobalerts:test:resp:{suffix}",
            consumer_group=f"jobalerts-test-grp-{suffix}",
        )
        transport.ping()
        return transport
    except Exception:
        return redis_streams_mod.InMemoryStreamTransport()


@pytest.fixture()
def gateway_env():
    create_app, _, redis_streams_mod = _load_crud_modules()
    user_cfg = MySQLConfig.from_env(
        database_override=os.getenv("MYSQL_USERS_TEST_DATABASE", "jobalerts_users_test")
    )
    sub_cfg = MySQLConfig.from_env(
        database_override=os.getenv(
            "MYSQL_SUBSCRIPTIONS_TEST_DATABASE", "jobalerts_subscriptions_test"
        )
    )
    transport = _build_stream_transport(redis_streams_mod)
    app = create_app(
        user_config=user_cfg,
        sub_config=sub_cfg,
        token_verifier=FakeOIDCVerifier(),
        stream_transport=transport,
        developer_api_key=DEV_API_KEY,
    )
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.contrib.sessions.models import Session
    from django.core.management import call_command

    assert settings.DATABASES["default"]["NAME"] == user_cfg.database
    call_command("migrate", verbosity=0)
    Session.objects.all().delete()
    get_user_model().objects.all().delete()
    app.state.user_repo.reset_tables()
    app.state.sub_repo.reset_tables()

    with httpx.Client(
        transport=httpx.WSGITransport(app=app),
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
    ) as client:
        yield client, app, transport

    app.close()
    if hasattr(transport, "clear_namespace"):
        transport.clear_namespace()
    Session.objects.all().delete()
    get_user_model().objects.all().delete()
    app.state.user_repo.reset_tables()
    app.state.sub_repo.reset_tables()


def _gw_headers(**extra: str) -> dict[str, str]:
    base = {"Authorization": f"Bearer {VALID_GW_TOKEN}"}
    base.update(extra)
    return base


def test_gateway_rejects_unauthenticated_or_forged_oidc_tokens(gateway_env) -> None:
    client, _, _ = gateway_env

    # Direct request without gateway Authorization Bearer token -> 401
    assert client.get("/gateway/api/v1/health").status_code == 401
    # Forged / wrong service account token -> 401
    assert (
        client.get(
            "/gateway/api/v1/health",
            headers={"Authorization": "Bearer wrong-token"},
        ).status_code
        == 401
    )

    # Valid gateway OIDC ID token -> 200 through Redis request/response streams
    ok = client.get("/gateway/api/v1/health", headers=_gw_headers())
    assert ok.status_code == 200
    assert ok.json()["gateway_adapter"] is True
    assert ok.headers.get("X-Request-ID")


def _sign_in_google(
    client: httpx.Client,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sub: str,
    email: str,
) -> dict[str, Any]:
    import browser_auth
    import time
    import uuid

    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "browser-client")
    challenge = client.get("/gateway/api/v1/auth/csrf", headers=_gw_headers()).json()
    claims = {
        "sub": sub,
        "email": email,
        "email_verified": True,
        "nonce": challenge["nonce"],
        "exp": int(time.time()) + 3600,
    }
    monkeypatch.setattr(
        browser_auth.id_token,
        "verify_oauth2_token",
        lambda token, transport, audience: claims,
    )
    login = client.post(
        "/gateway/api/v1/auth/session",
        headers=_gw_headers(**{"X-CSRFToken": challenge["csrf_token"]}),
        json={"credential": uuid.uuid4().hex},
    )
    assert login.status_code == 200
    return login.json()


def test_django_session_csrf_and_subscriber_vs_staff_permissions(
    gateway_env, monkeypatch
) -> None:
    client, app, _ = gateway_env
    app.state.user_repo.create_user(user_id="usr_bob", email="bob@example.com")

    # Developer creates two companies via X-Developer-Key
    for cid, cname in [("google", "Google"), ("stripe", "Stripe")]:
        res = client.post(
            "/gateway/api/v1/companies",
            headers=_gw_headers(**{"X-Developer-Key": DEV_API_KEY}),
            json={
                "company_id": cid,
                "name": cname,
                "career_url": f"https://careers.{cid}.com/jobs",
            },
        )
        assert res.status_code == 201

    # Bob already has a subscription to Stripe
    bob_sub = app.state.sub_repo.create_subscription(
        user_id="usr_bob", company_id="stripe", target_jobs=["Backend"]
    )

    # An OIDC token authenticates the gateway alone, never the supplied email.
    assert client.post(
        "/gateway/api/v1/auth/session", headers=_gw_headers(), json={"email": "alice@example.com"}
    ).status_code == 403
    for prefix, headers in [("/api/v1", {}), ("/gateway/api/v1", _gw_headers())]:
        assert client.get(prefix + "/users", headers=headers).status_code == 401
        assert client.get(prefix + "/subscriptions", headers=headers).status_code == 401
        assert client.patch(prefix + "/companies/google", headers=headers, json={"name": "X"}).status_code == 401
        catalog = client.get(prefix + "/companies?q=OoG", headers=headers).json()
        assert catalog == [{"id": "google", "name": "Google", "is_active": True,
                            "career_url": "https://careers.google.com/jobs"}]

    # Alice signs in via Django GoogleBackend -> receives HttpOnly jobalerts_session cookie + csrftoken
    login_data = _sign_in_google(
        client, monkeypatch, sub="google-sub-alice", email="alice@example.com"
    )
    alice_uid = login_data["user_id"]
    csrf_token = login_data["csrf_token"]
    assert login_data["is_staff"] is False

    # State-changing request with session cookie WITHOUT X-CSRFToken -> 403 Forbidden
    no_csrf = client.post(
        "/gateway/api/v1/subscriptions",
        headers=_gw_headers(),
        json={"company_id": "google", "target_jobs": ["SWE"]},
    )
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error_code"] == "csrf_failed"

    # Non-staff subscriber cannot create/modify companies even with valid CSRF -> 403
    comp_forbidden = client.post(
        "/gateway/api/v1/companies",
        headers=_gw_headers(**{"X-CSRFToken": csrf_token}),
        json={"name": "ForbiddenCo", "career_url": "https://forbiddenco.com/jobs"},
    )
    assert comp_forbidden.status_code == 403

    # Non-staff subscriber cannot create subscription for Bob -> 403
    impersonate = client.post(
        "/gateway/api/v1/subscriptions",
        headers=_gw_headers(**{"X-CSRFToken": csrf_token}),
        json={"user_id": "usr_bob", "company_id": "google", "target_jobs": ["SWE"]},
    )
    assert impersonate.status_code == 403

    # Subscriber creates own subscription (server assigns ownership automatically)
    alice_sub = client.post(
        "/gateway/api/v1/subscriptions",
        headers=_gw_headers(**{"X-CSRFToken": csrf_token}),
        json={"company_id": "google", "target_jobs": ["SWE"]},
    )
    assert alice_sub.status_code == 201
    assert alice_sub.json()["user_id"] == alice_uid

    # Listing subscriptions as Alice only returns Alice's records (even if ?user_id=usr_bob passed!)
    listed = client.get(
        "/gateway/api/v1/subscriptions?user_id=usr_bob", headers=_gw_headers()
    )
    assert listed.status_code == 200
    assert [s["user_id"] for s in listed.json()] == [alice_uid]

    headers = _gw_headers(**{"X-CSRFToken": csrf_token})
    prefs = {"followed_company_ids": ["stripe"], "locations": ["London"], "target_titles": ["QA"]}
    for prefix in ("/gateway/api/v1", "/api/v1"):
        assert client.patch(prefix + "/users/usr_bob", headers=headers, json=prefs).status_code == 403
        assert client.delete(prefix + "/companies/google", headers=headers).status_code == 403
        assert client.post(prefix + "/users", headers=headers, json={}).status_code == 403
        own = client.patch(prefix + f"/users/{alice_uid}", headers=headers, json=prefs)
        assert own.status_code == 200
        assert own.json()["followed_company_ids"] == ["google", "stripe"]
        assert own.json()["locations"] == ["London"]
        assert [u["id"] for u in client.get(prefix + "/users", headers=headers).json()] == [alice_uid]

    # Alice cannot read or delete Bob's subscription or user record -> 403
    assert (
        client.get(
            f"/gateway/api/v1/subscriptions/{bob_sub['id']}", headers=_gw_headers()
        ).status_code
        == 403
    )
    assert client.get("/gateway/api/v1/users/usr_bob", headers=_gw_headers()).status_code == 403


def test_redis_streams_out_of_order_correlation_and_write_idempotency(gateway_env) -> None:
    _, app, _ = gateway_env
    app.state.sub_repo.create_company(
        company_id="alpha", name="Alpha AI", career_url="https://alpha.ai/careers"
    )
    app.state.sub_repo.create_company(
        company_id="beta", name="Beta Labs", career_url="https://beta.io/careers"
    )

    def _call(path: str, req_id: str) -> tuple[str, int, Any]:
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="https://testserver"
        ) as c:
            r = c.get(path, headers=_gw_headers(**{"X-Request-ID": req_id}))
            return r.headers["X-Request-ID"], r.status_code, r.json()

    # Send slow Request A (300ms) and fast Request B (0ms) concurrently so B finishes before A!
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_slow = pool.submit(
            _call, "/gateway/api/v1/companies/alpha?_test_delay_ms=300", "req_slow_A"
        )
        fut_fast = pool.submit(
            _call, "/gateway/api/v1/companies/beta?_test_delay_ms=0", "req_fast_B"
        )
        rid_b, code_b, body_b = fut_fast.result(timeout=10)
        rid_a, code_a, body_a = fut_slow.result(timeout=10)

    assert rid_b == "req_fast_B" and code_b == 200 and body_b["id"] == "beta"
    assert rid_a == "req_slow_A" and code_a == 200 and body_a["id"] == "alpha"

    # Redeliver a write request with the same X-Idempotency-Key -> executes once and replays 201!
    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="https://testserver"
    ) as c:
        w1 = c.post(
            "/gateway/api/v1/users",
            headers=_gw_headers(**{"X-Developer-Key": DEV_API_KEY, "X-Idempotency-Key": "idem-user-create-1"}),
            json={"email": "once@example.com", "display_name": "Once Only"},
        )
        w2 = c.post(
            "/gateway/api/v1/users",
            headers=_gw_headers(**{"X-Developer-Key": DEV_API_KEY, "X-Idempotency-Key": "idem-user-create-1"}),
            json={"email": "once@example.com", "display_name": "Once Only"},
        )
    assert w1.status_code == 201
    assert w2.status_code == 201
    assert w2.headers.get("X-Idempotent-Replay") == "true"
    assert w1.json()["id"] == w2.json()["id"]
    assert len(app.state.user_repo.list_users(active_only=False)) == 1


def test_adapter_wait_timeout_returns_504_before_gateway_deadline() -> None:
    create_app, _, redis_streams_mod = _load_crud_modules()
    user_cfg = MySQLConfig.from_env(
        database_override=os.getenv("MYSQL_USERS_TEST_DATABASE", "jobalerts_users_test")
    )
    sub_cfg = MySQLConfig.from_env(
        database_override=os.getenv(
            "MYSQL_SUBSCRIPTIONS_TEST_DATABASE", "jobalerts_subscriptions_test"
        )
    )
    # Start app with start_stream_worker=False and 0.15s timeout to simulate worker stall
    app = create_app(
        user_config=user_cfg,
        sub_config=sub_cfg,
        token_verifier=FakeOIDCVerifier(),
        stream_transport=redis_streams_mod.InMemoryStreamTransport(),
        start_stream_worker=False,
        wait_timeout_seconds=0.15,
        gateway_deadline_seconds=30.0,
    )
    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="https://testserver"
    ) as client:
        res = client.get(
            "/gateway/api/v1/health",
            headers=_gw_headers(**{"X-Request-ID": "req_timeout_check"}),
        )
        assert res.status_code == 504
        body = res.json()
        assert "Timed out" in body["detail"]
        assert body["error_code"] == "adapter_timeout"
        assert body["retryable"] is True
        assert body["request_id"] == "req_timeout_check"
        assert res.headers.get("X-Request-ID") == "req_timeout_check"
        assert res.headers.get("X-Retryable") == "true"
        assert res.headers.get("Retry-After") == "2"
    app.close()

    # Adapter wait timeout is strictly clamped below gateway deadline even if misconfigured
    effective, deadline = redis_streams_mod.resolve_adapter_wait_timeout(
        wait_timeout_seconds=45.0, gateway_deadline_seconds=30.0
    )
    assert effective < deadline
    assert effective == 29.0


def test_write_idempotency_conflict_concurrent_dedupe_and_broker_503(gateway_env) -> None:
    client, app, _ = gateway_env
    create_app, _, redis_streams_mod = _load_crud_modules()

    # Health endpoint reports timeout budget strictly below gateway deadline
    health = client.get("/gateway/api/v1/health", headers=_gw_headers())
    assert health.status_code == 200
    assert health.json()["adapter_wait_timeout_seconds"] < health.json()["gateway_deadline_seconds"]

    # Concurrent duplicate writes with the same X-Idempotency-Key execute ONCE
    def _post_user(req_id: str, delay_ms: int) -> httpx.Response:
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="https://testserver"
        ) as c:
            return c.post(
                f"/gateway/api/v1/users?_test_delay_ms={delay_ms}",
                headers=_gw_headers(
                    **{
                        "X-Request-ID": req_id,
                        "X-Developer-Key": DEV_API_KEY,
                        "X-Idempotency-Key": "idem-concurrent-001",
                    }
                ),
                json={"email": "concurrent@example.com", "display_name": "Concurrent"},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_post_user, "req_conc_1", 250)
        f2 = pool.submit(_post_user, "req_conc_2", 0)
        r1 = f1.result(timeout=10)
        r2 = f2.result(timeout=10)

    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["id"] == r2.json()["id"]
    assert {r1.headers.get("X-Idempotent-Replay"), r2.headers.get("X-Idempotent-Replay")} == {
        None,
        "true",
    }
    assert len(app.state.user_repo.list_users(active_only=False)) == 1

    # Reusing the same X-Idempotency-Key with a DIFFERENT payload returns 409 non-retryable conflict
    conflict = client.post(
        "/gateway/api/v1/users",
        headers=_gw_headers(**{"X-Developer-Key": DEV_API_KEY, "X-Idempotency-Key": "idem-concurrent-001"}),
        json={"email": "different@example.com", "display_name": "Different"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error_code"] == "idempotency_conflict"
    assert conflict.json()["retryable"] is False
    assert conflict.headers.get("X-Retryable") == "false"

    # Broker outage returns coordinated 503 with Retry-After and X-Retryable: true
    class FailingTransport(redis_streams_mod.InMemoryStreamTransport):
        def publish_request(self, req):
            raise redis_streams_mod.AdapterStreamUnavailableError(
                "Simulated Redis outage", request_id=req.request_id
            )

    outage_app = create_app(
        user_config=app.state.user_repo.config,
        sub_config=app.state.sub_repo.config,
        token_verifier=FakeOIDCVerifier(),
        stream_transport=FailingTransport(),
        start_stream_worker=False,
    )
    with httpx.Client(
        transport=httpx.WSGITransport(app=outage_app), base_url="https://testserver"
    ) as outage_client:
        outage = outage_client.get(
            "/gateway/api/v1/health",
            headers=_gw_headers(**{"X-Request-ID": "req_outage_503"}),
        )
        assert outage.status_code == 503
        assert outage.json()["error_code"] == "stream_broker_unavailable"
        assert outage.json()["retryable"] is True
        assert outage.headers.get("X-Request-ID") == "req_outage_503"
        assert outage.headers.get("X-Retryable") == "true"
        assert outage.headers.get("Retry-After") == "2"
    outage_app.close()


def test_xautoclaim_recovers_stalled_pending_write_at_most_once() -> None:
    _, _, redis_streams_mod = _load_crud_modules()
    transport = redis_streams_mod.InMemoryStreamTransport()
    exec_count = 0

    def _handler(req):
        nonlocal exec_count
        exec_count += 1
        return 201, {"created": True, "request_id": req.request_id, "count": exec_count}

    # Enqueue a write without X-Idempotency-Key and simulate consumer crash before XACK
    cursor = transport.snapshot_response_cursor()
    req = redis_streams_mod.StreamOperationRequest(
        request_id="req_crash_recovery_1",
        operation="users_create",
        method="POST",
        path="/gateway/api/v1/users",
        path_params={},
        query_params={},
        body={"email": "recover@example.com"},
        actor={"authenticated": False},
        idempotency_key=None,
    )
    entry_id = transport.publish_request(req)
    crashed_batch = transport.read_worker_batch(consumer_name="dead-worker", block_ms=10)
    assert len(crashed_batch) == 1 and crashed_batch[0][0] == entry_id
    # Dead worker never calls ack_request -> entry remains pending!

    # Healthy worker starts with min_idle_ms=0 so XAUTOCLAIM immediately reclaims the stalled entry
    worker = redis_streams_mod.AdapterStreamWorker(
        transport=transport,
        handler=_handler,
        max_workers=2,
        consumer_name="healthy-worker",
        claim_min_idle_ms=0,
        claim_interval_seconds=0.05,
    )
    worker.start()
    try:
        resp = transport.wait_for_response(
            "req_crash_recovery_1", cursor=cursor, timeout_seconds=3.0
        )
        assert resp.status_code == 201
        assert resp.body["count"] == 1

        # Simulate a second redelivery of the exact same request_id -> replayed, handler NOT re-run
        worker._process_one(entry_id, req)
        assert exec_count == 1
    finally:
        worker.stop()


def test_google_session_lifecycle(gateway_env, monkeypatch):
    import browser_auth
    import time
    import uuid

    client, app, _ = gateway_env
    path = "/gateway/api/v1/auth/session"
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "browser-client")
    claims = dict(sub="stable-id", email="new@example.com", email_verified=True,
                  exp=int(time.time()) + 3600)

    def verify(token, transport, audience):
        assert audience == "browser-client"
        return claims

    monkeypatch.setattr(browser_auth.id_token, "verify_oauth2_token", verify)
    challenge = client.get("/gateway/api/v1/auth/csrf", headers=_gw_headers()).json()
    body = {"credential": uuid.uuid4().hex, "is_staff": True, "user_id": "spoof"}
    headers = _gw_headers(**{"X-CSRFToken": challenge["csrf_token"]})
    assert client.post(path, headers=_gw_headers(), json=body).status_code == 403
    assert client.post(path, headers=headers, json=body).status_code == 403
    claims.update(nonce=challenge["nonce"], email_verified=False)
    assert client.post(path, headers=headers, json=body).status_code == 403
    claims["email_verified"] = True
    login = client.post(path, headers=headers, json=body)
    assert login.status_code == 200
    assert login.json()["is_staff"] is False
    uid = login.json()["user_id"]
    assert uid != "spoof"
    assert "HttpOnly" in login.headers["set-cookie"]
    assert "Secure" in login.headers["set-cookie"]
    token = client.cookies["jobalerts_session"]
    assert client.get(path, headers=_gw_headers()).json()["user_id"] == uid
    assert client.delete(path, headers=_gw_headers()).status_code == 403
    logout = _gw_headers(**{"X-CSRFToken": login.json()["csrf_token"]})
    assert client.delete(path, headers=logout).status_code == 200
    stolen = _gw_headers(Cookie=f"jobalerts_session={token}")
    assert not client.get(path, headers=stolen).json()["authenticated"]
    replay = dict(headers, Cookie="csrftoken=" + challenge["csrf_token"])
    assert client.post(path, headers=replay, json=body).status_code == 403

    body["credential"] = uuid.uuid4().hex
    claims["sub"] = "other-google-account"
    assert client.post(path, headers=replay, json=body).status_code == 403
    claims["sub"] = "stable-id"
    assert client.post(path, headers=replay, json=body).json()["user_id"] == uid
    app.state.user_repo.update_user(uid, is_active=False)
    assert not client.get(path, headers=_gw_headers()).json()["authenticated"]

    # Pre-OAuth unlinked active user requires explicit owner confirmation before linking and keeps existing user_id
    app.state.user_repo.create_user(user_id="usr_legacy", email="legacy@example.com")
    ch_legacy = client.get("/gateway/api/v1/auth/csrf", headers=_gw_headers()).json()
    monkeypatch.setattr(
        browser_auth.id_token,
        "verify_oauth2_token",
        lambda t, tr, audience: {
            "sub": "legacy-google-sub",
            "email": "legacy@example.com",
            "email_verified": True,
            "nonce": ch_legacy["nonce"],
            "exp": int(time.time()) + 3600,
        },
    )
    pending_legacy = client.post(
        path,
        headers=_gw_headers(**{"X-CSRFToken": ch_legacy["csrf_token"]}),
        json={"credential": uuid.uuid4().hex},
    )
    assert pending_legacy.status_code == 409
    assert pending_legacy.json()["link_confirmation_required"] is True
    assert not client.get(path, headers=_gw_headers()).json()["authenticated"]
    confirm_legacy = client.post(
        path,
        headers=_gw_headers(**{"X-CSRFToken": pending_legacy.json()["csrf_token"]}),
        json={"confirm_link": True, "link_token": pending_legacy.json()["link_token"]},
    )
    assert confirm_legacy.status_code == 200
    assert confirm_legacy.json()["user_id"] == "usr_legacy"
    # Once linked, a different Google account with the same email is still rejected
    ch2 = client.get("/gateway/api/v1/auth/csrf", headers=_gw_headers()).json()
    monkeypatch.setattr(
        browser_auth.id_token,
        "verify_oauth2_token",
        lambda t, tr, audience: {
            "sub": "attacker-google-sub",
            "email": "legacy@example.com",
            "email_verified": True,
            "nonce": ch2["nonce"],
            "exp": int(time.time()) + 3600,
        },
    )
    assert (
        client.post(
            path,
            headers=_gw_headers(**{"X-CSRFToken": ch2["csrf_token"]}),
            json={"credential": uuid.uuid4().hex},
        ).status_code
        == 403
    )


def test_v5_company_discovery_gateway_workflow_and_admin(gateway_env, monkeypatch) -> None:
    import time

    client, app, _ = gateway_env

    # Django Admin is mounted for staff (redirects anonymous user to login)
    admin_res = client.get("/admin/")
    assert admin_res.status_code == 302
    assert "/admin/login/" in admin_res.headers.get("location", "")

    # Anonymous user cannot start discovery -> 401
    assert (
        client.post(
            "/gateway/api/v1/discovery/tasks",
            headers=_gw_headers(),
            json={"name": "Northwind"},
        ).status_code
        == 401
    )

    # Inject fake Agent A / Agent B into discovery workflow
    class FakeDiscoveryAgent:
        def propose(self, company_name: str):
            if company_name.lower() == "unknownco":
                return None
            return f"https://careers.{company_name.lower().replace(' ', '')}.example.org/jobs"

        def verify(self, company_name: str, candidate_url: str):
            if "invalid" in candidate_url:
                return False, "Try the company's official jobs page."
            return True, None

    app.state.discovery_workflow.agent_client = FakeDiscoveryAgent()
    app.state.sub_repo.create_company(
        company_id="acme",
        name="Acme Corp",
        career_url="https://careers.acme.example.org/jobs",
    )

    login_data = _sign_in_google(
        client, monkeypatch, sub="google-sub-disc", email="disc@example.com"
    )
    csrf_headers = _gw_headers(**{"X-CSRFToken": login_data["csrf_token"]})

    # Missing CSRF -> 403
    assert (
        client.post(
            "/gateway/api/v1/discovery/tasks",
            headers=_gw_headers(),
            json={"name": "Northwind"},
        ).status_code
        == 403
    )

    def _wait_task(task_id: str) -> dict[str, Any]:
        for _ in range(50):
            res = client.get(f"/gateway/api/v1/discovery/tasks/{task_id}", headers=_gw_headers())
            assert res.status_code == 200
            data = res.json()
            if data["status"] in ("Awaiting confirmation", "Completed", "Failed"):
                return data
            time.sleep(0.02)
        raise AssertionError("Discovery task timed out")

    # 1. Automatic mode -> proposes URL -> verifies -> awaits confirmation -> confirm creates & subscribes
    sub_auto = client.post(
        "/gateway/api/v1/discovery/tasks",
        headers=csrf_headers,
        json={"name": "Northwind"},
    )
    assert sub_auto.status_code == 202
    task_id = sub_auto.json()["id"]
    done = _wait_task(task_id)
    assert done["status"] == "Awaiting confirmation"
    assert done["review"]["name"] == "Northwind"
    assert done["review"]["url"] == "https://careers.northwind.example.org/jobs"
    assert done["review"]["existing_id"] is None

    confirmed = client.post(
        f"/gateway/api/v1/discovery/tasks/{task_id}/confirm",
        headers=csrf_headers,
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["name"] == "Northwind"
    subs = client.get("/gateway/api/v1/subscriptions", headers=_gw_headers()).json()
    assert [s["company_id"] for s in subs] == [confirmed.json()["id"]]

    # 2. Manual mode matching existing company reuses existing record without duplicating
    sub_existing = client.post(
        "/gateway/api/v1/discovery/tasks",
        headers=csrf_headers,
        json={"name": "  acme corp ", "url": "https://careers.acme.example.org/jobs"},
    )
    assert sub_existing.status_code == 202
    done_existing = _wait_task(sub_existing.json()["id"])
    assert done_existing["status"] == "Awaiting confirmation"
    assert done_existing["review"]["existing_id"] == "acme"
    conf_existing = client.post(
        f"/gateway/api/v1/discovery/tasks/{sub_existing.json()['id']}/confirm",
        headers=csrf_headers,
    )
    assert conf_existing.status_code == 200
    assert conf_existing.json()["id"] == "acme"

    # 3. Failed verification returns hint for manual retry
    sub_fail = client.post(
        "/gateway/api/v1/discovery/tasks",
        headers=csrf_headers,
        json={"name": "BadSite", "url": "https://badsite.example.org/invalid"},
    )
    assert sub_fail.status_code == 202
    failed = _wait_task(sub_fail.json()["id"])
    assert failed["status"] == "Failed"
    assert "official jobs page" in (failed["error"] or "")
