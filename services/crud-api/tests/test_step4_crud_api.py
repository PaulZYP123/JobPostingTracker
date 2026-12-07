"""Verification tests for V2 Roadmap Step 4: CRUD API + Digest Impact against MySQL."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from databases.jobs.repository import JobRepository, MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.notification.providers import OutboundEmail, SendResult
from services.notification.service import NotificationService


REPO_ROOT = Path(__file__).resolve().parents[3]
CRUD_API_DIR = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")


def _load_crud_create_app():
    if str(CRUD_API_DIR) not in sys.path:
        sys.path.insert(0, str(CRUD_API_DIR))
    spec = importlib.util.spec_from_file_location("crud_api_app", CRUD_API_DIR / "app.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.create_app


class MemoryEmailProvider:
    name = "memory_email"

    def __init__(self) -> None:
        self.sent: list[OutboundEmail] = []

    def send(self, message: OutboundEmail) -> SendResult:
        self.sent.append(message)
        return SendResult(provider_name=self.name, provider_message_id=f"mem-{len(self.sent)}")


@pytest.fixture()
def test_env():
    job_cfg = MySQLConfig.from_env(
        database_override=os.getenv("MYSQL_TEST_DATABASE", "jobalerts_jobs_test")
    )
    user_cfg = MySQLConfig.from_env(
        database_override=os.getenv("MYSQL_USERS_TEST_DATABASE", "jobalerts_users_test")
    )
    sub_cfg = MySQLConfig.from_env(
        database_override=os.getenv(
            "MYSQL_SUBSCRIPTIONS_TEST_DATABASE", "jobalerts_subscriptions_test"
        )
    )
    job_repo = JobRepository(config=job_cfg)
    user_repo = UserRepository(config=user_cfg)
    sub_repo = SubscriptionRepository(config=sub_cfg)
    job_repo.reset_tables()
    user_repo.reset_tables()
    sub_repo.reset_tables()

    create_app = _load_crud_create_app()
    app = create_app(user_config=user_cfg, sub_config=sub_cfg)
    client = TestClient(app)

    yield client, job_repo, user_repo, sub_repo

    job_repo.reset_tables()
    user_repo.reset_tables()
    sub_repo.reset_tables()


def test_users_crud_and_validation(test_env) -> None:
    client, _, _, _ = test_env

    # Invalid inputs rejected with 422
    assert client.post("/users", json={"email": "not-an-email"}).status_code == 422
    assert (
        client.post(
            "/users", json={"email": "a@example.com", "timezone": "Mars/Olympus"}
        ).status_code
        == 422
    )
    assert (
        client.post("/users", json={"email": "a@example.com", "digest_hour": 25}).status_code
        == 422
    )

    # Create
    res = client.post(
        "/users",
        json={
            "user_id": "usr_diana",
            "email": "Diana@Example.com",
            "display_name": "Diana",
            "timezone": "America/New_York",
            "digest_hour": 10,
        },
    )
    assert res.status_code == 201
    user = res.json()
    assert user["id"] == "usr_diana"
    assert user["email"] == "diana@example.com"
    assert isinstance(user["created_at"], int)
    assert isinstance(user["updated_at"], int)
    assert user["last_notified_at"] is None

    # Duplicate email prevented (409 Conflict)
    dup = client.post("/users", json={"email": "diana@example.com"})
    assert dup.status_code == 409

    # Read & Update
    assert client.get("/users/usr_diana").status_code == 200
    upd = client.patch("/users/usr_diana", json={"display_name": "Diana Prince", "digest_hour": 9})
    assert upd.status_code == 200
    assert upd.json()["display_name"] == "Diana Prince"
    assert upd.json()["digest_hour"] == 9

    # Delete & 404 afterward
    assert client.delete("/users/usr_diana").status_code == 200
    assert client.get("/users/usr_diana").status_code == 404


def test_companies_and_subscriptions_crud_reference_validation_and_duplicate_prevention(
    test_env,
) -> None:
    client, _, _, _ = test_env

    # Invalid URL rejected
    assert (
        client.post("/companies", json={"name": "BadCo", "career_url": "ftp://bad"}).status_code
        == 422
    )

    # Create user and company
    assert (
        client.post(
            "/users", json={"user_id": "usr_u1", "email": "u1@example.com"}
        ).status_code
        == 201
    )
    comp = client.post(
        "/companies",
        json={
            "company_id": "google",
            "name": "Google",
            "career_url": "https://www.google.com/about/careers/applications/jobs/results/",
        },
    )
    assert comp.status_code == 201
    assert client.post(
        "/companies",
        json={
            "company_id": "google",
            "name": "Google Dup",
            "career_url": "https://www.google.com/careers",
        },
    ).status_code == 409

    # Reference validation: missing user or missing company -> 404
    assert (
        client.post(
            "/subscriptions", json={"user_id": "usr_missing", "company_id": "google"}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/subscriptions", json={"user_id": "usr_u1", "company_id": "missing-co"}
        ).status_code
        == 404
    )

    # Create subscription
    sub_res = client.post(
        "/subscriptions",
        json={
            "user_id": "usr_u1",
            "company_id": "google",
            "target_jobs": ["Software Engineer"],
            "include_existing_jobs": True,
        },
    )
    assert sub_res.status_code == 201
    sub = sub_res.json()
    assert sub["target_jobs"] == ["Software Engineer"]
    assert isinstance(sub["subscribed_at"], int)
    assert isinstance(sub["updated_at"], int)
    assert isinstance(comp.json()["created_at"], int)

    # Prevent duplicate subscription (409 Conflict)
    dup_sub = client.post(
        "/subscriptions",
        json={"user_id": "usr_u1", "company_id": "google", "target_jobs": ["ML Engineer"]},
    )
    assert dup_sub.status_code == 409

    # Crawl plan reflects active subscription
    plan = client.get("/crawl-plan").json()
    assert len(plan) == 1
    assert plan[0]["company_id"] == "google"

    # Deleting user cleans up their subscriptions too
    del_res = client.delete("/users/usr_u1")
    assert del_res.status_code == 200
    assert del_res.json()["removed_subscriptions"] == 1
    assert client.get("/subscriptions").json() == []


def test_subscription_changes_via_crud_api_affect_subsequent_digests(test_env) -> None:
    """Proves Step 4 requirement: subscription edits & deletions immediately affect subsequent digests."""
    client, job_repo, user_repo, sub_repo = test_env

    # 1. Create user, company, and subscription via CRUD API (targeting Backend only)
    assert (
        client.post(
            "/users",
            json={
                "user_id": "usr_eva",
                "email": "eva@example.com",
                "new_subscriber_policy": "include_existing",
            },
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/companies",
            json={
                "company_id": "google",
                "name": "Google",
                "career_url": "https://www.google.com/about/careers/applications/jobs/results/",
            },
        ).status_code
        == 201
    )
    sub_id = client.post(
        "/subscriptions",
        json={
            "user_id": "usr_eva",
            "company_id": "google",
            "target_jobs": ["Backend"],
            "include_existing_jobs": True,
        },
    ).json()["id"]

    # Seed two Google jobs in Job DB: one Backend, one ML
    run_id = job_repo.start_crawl_run(
        company_id="google",
        company_name=["Google"],
        career_url="https://www.google.com/about/careers/applications/jobs/results/",
    )
    job_repo.upsert_job(
        company_id="google",
        company_name=["Google"],
        target_job=["Backend"],
        unique_key="google:1",
        source_job_id="1",
        canonical_url="https://www.google.com/jobs/1",
        title="Backend Software Engineer",
        location="Mountain View, CA",
        department="Cloud",
        employment_type=None,
        description_snippet=None,
        details={},
        content_hash="1" * 64,
        extraction_method="html_heuristic",
        posted_at="2026-12-01T00:00:00Z",
        crawl_run_id=run_id,
    )
    job_repo.upsert_job(
        company_id="google",
        company_name=["Google"],
        target_job=["ML"],
        unique_key="google:2",
        source_job_id="2",
        canonical_url="https://www.google.com/jobs/2",
        title="ML Research Engineer",
        location="New York, NY",
        department="DeepMind",
        employment_type=None,
        description_snippet=None,
        details={},
        content_hash="2" * 64,
        extraction_method="html_heuristic",
        posted_at="2026-12-01T00:00:00Z",
        crawl_run_id=run_id,
    )

    provider = MemoryEmailProvider()
    notifier = NotificationService(
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
    )

    # Digest 1: only Backend matches
    d1 = notifier.send_digest_for_user(user_id="usr_eva", digest_key="2026-12-06")
    assert d1.status == "sent"
    assert isinstance(d1.sent_at, int)
    assert [j.title for j in d1.jobs] == ["Backend Software Engineer"]
    eva_after = client.get("/users/usr_eva").json()
    assert isinstance(eva_after["last_notified_at"], int)
    assert eva_after["last_notified_at"] == d1.sent_at

    # 2. Update subscription via CRUD API to also follow ML roles
    upd = client.patch(f"/subscriptions/{sub_id}", json={"target_jobs": ["Backend", "ML"]})
    assert upd.status_code == 200
    assert upd.json()["target_jobs"] == ["Backend", "ML"]

    # Digest 2: immediately picks up ML Research Engineer (without duplicating Backend!)
    d2 = notifier.send_digest_for_user(user_id="usr_eva", digest_key="2026-12-07")
    assert d2.status == "sent"
    assert [j.title for j in d2.jobs] == ["ML Research Engineer"]

    # 3. Delete subscription via CRUD API -> new job does NOT trigger a digest
    assert client.delete(f"/subscriptions/{sub_id}").status_code == 200
    job_repo.upsert_job(
        company_id="google",
        company_name=["Google"],
        target_job=["ML"],
        unique_key="google:3",
        source_job_id="3",
        canonical_url="https://www.google.com/jobs/3",
        title="Staff ML Engineer",
        location="Remote",
        department="DeepMind",
        employment_type=None,
        description_snippet=None,
        details={},
        content_hash="3" * 64,
        extraction_method="html_heuristic",
        posted_at="2026-12-08T00:00:00Z",
        crawl_run_id=run_id,
    )
    d3 = notifier.send_digest_for_user(user_id="usr_eva", digest_key="2026-12-08")
    assert d3.status == "no_new_jobs"
    assert d3.job_count == 0
