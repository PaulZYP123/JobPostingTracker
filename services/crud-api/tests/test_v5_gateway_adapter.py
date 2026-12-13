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
    app.state.user_repo.reset_tables()
    app.state.sub_repo.reset_tables()

    with httpx.Client(
        transport=httpx.WSGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        yield client, app, transport

    app.close()
    if hasattr(transport, "clear_namespace"):
        transport.clear_namespace()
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


def test_django_session_csrf_and_subscriber_vs_staff_permissions(gateway_env) -> None:
    client, app, _ = gateway_env
    app.state.user_repo.create_user(user_id="usr_alice", email="alice@example.com")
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

    # Alice signs in -> receives HttpOnly jobalerts_session cookie + csrftoken cookie
    login = client.post(
        "/gateway/api/v1/auth/session",
        headers=_gw_headers(),
        json={"user_id": "usr_alice"},
    )
    assert login.status_code == 200
    csrf_token = login.json()["csrf_token"]
    assert login.json()["is_staff"] is False

    # State-changing request with session cookie WITHOUT X-CSRFToken -> 403 Forbidden
    no_csrf = client.post(
        "/gateway/api/v1/subscriptions",
        headers=_gw_headers(),
        json={"company_id": "google", "target_jobs": ["SWE"]},
    )
    assert no_csrf.status_code == 403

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

    # Subscriber creates own subscription (server assigns ownership usr_alice automatically)
    alice_sub = client.post(
        "/gateway/api/v1/subscriptions",
        headers=_gw_headers(**{"X-CSRFToken": csrf_token}),
        json={"company_id": "google", "target_jobs": ["SWE"]},
    )
    assert alice_sub.status_code == 201
    assert alice_sub.json()["user_id"] == "usr_alice"

    # Listing subscriptions as Alice only returns Alice's records (even if ?user_id=usr_bob passed!)
    listed = client.get(
        "/gateway/api/v1/subscriptions?user_id=usr_bob", headers=_gw_headers()
    )
    assert listed.status_code == 200
    assert [s["user_id"] for s in listed.json()] == ["usr_alice"]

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
            transport=httpx.WSGITransport(app=app), base_url="http://testserver"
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
        transport=httpx.WSGITransport(app=app), base_url="http://testserver"
    ) as c:
        w1 = c.post(
            "/gateway/api/v1/users",
            headers=_gw_headers(**{"X-Idempotency-Key": "idem-user-create-1"}),
            json={"email": "once@example.com", "display_name": "Once Only"},
        )
        w2 = c.post(
            "/gateway/api/v1/users",
            headers=_gw_headers(**{"X-Idempotency-Key": "idem-user-create-1"}),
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
    )
    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = client.get("/gateway/api/v1/health", headers=_gw_headers())
        assert res.status_code == 504
        assert "Timed out" in res.json()["detail"]
    app.close()
