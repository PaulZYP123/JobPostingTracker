"""Verification tests for the Django REST Framework CRUD API + Digest Impact against MySQL."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import httpx
import pytest
from dotenv import load_dotenv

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
    app = create_app(user_config=user_cfg, sub_config=sub_cfg, developer_api_key="test-developer")
    with httpx.Client(
        transport=httpx.WSGITransport(app=app),
        headers={"X-Developer-Key": "test-developer"},
        base_url="http://testserver",
    ) as client:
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
            "target_locations": ["Toronto", "Remote"],
            "include_existing_jobs": True,
        },
    )
    assert sub_res.status_code == 201
    sub = sub_res.json()
    assert sub["target_jobs"] == ["Software Engineer"]
    assert sub["target_locations"] == ["Toronto", "Remote"]
    patch = client.patch(f"/subscriptions/{sub['id']}", json={"locations": "New York"})
    assert patch.json()["target_locations"] == ["New York"]
    assert patch.json()["target_jobs"] == ["Software Engineer"]
    assert client.patch(f"/subscriptions/{sub['id']}", json={"target_locations": [23]}).status_code == 422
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
        legacy_matching=True,
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
    )

    # User-level filters apply when a company has no override. Eva's existing
    # subscription keeps its own title filter, even after a profile edit.
    profile = client.post("/users", json={
        "user_id": "usr_test", "email": "profile@example.org", "company_ids": ["google"],
        "target_titles": ["engineer"], "locations": ["new york"],
    })
    assert profile.status_code == 201
    assert [job["title"] for job in notifier.select_eligible_jobs_for_user("usr_test")] == [
        "ML Research Engineer"
    ]
    client.patch("/users/usr_test", json={"target_titles": ["backend"]})
    assert notifier.select_eligible_jobs_for_user("usr_test") == []
    client.patch("/users/usr_eva", json={"target_titles": ["ML"]})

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


def test_django_drf_aliases_filtering_and_pagination_limits(test_env) -> None:
    """Verify /health, /api/v1 aliases, field aliases, filtering, and limit bounds on DRF."""
    client, _, _, _ = test_env

    # Health endpoints (both root and /api/v1 alias)
    for health_path in ("/health", "/api/v1/health"):
        h = client.get(health_path)
        assert h.status_code == 200
        body = h.json()
        assert body["status"] == "ok"
        assert body["service"] == "crud-api"
        assert "users" in body["databases"] and "subscriptions" in body["databases"]

    # Create 3 users via /api/v1/users (one inactive)
    for idx in range(1, 4):
        res = client.post(
            "/api/v1/users",
            json={"user_id": f"usr_p{idx}", "email": f"p{idx}@example.com"},
        )
        assert res.status_code == 201
    assert client.patch("/api/v1/users/usr_p3", json={"is_active": False}).status_code == 200
    assert client.patch("/api/v1/users/usr_p2", json={"email": "p1@example.com"}).status_code == 409
    assert client.patch("/api/v1/users/usr_p2", json={"email": "not-valid"}).status_code == 422

    # Pagination limit & active_only filtering on /users
    assert len(client.get("/api/v1/users?limit=2").json()) == 2
    assert len(client.get("/api/v1/users?active_only=true").json()) == 2
    assert client.get("/users?limit=0").status_code == 422
    assert client.get("/users?limit=501").status_code == 422
    assert client.get("/users?active_only=maybe").status_code == 422

    # Company field aliases (id, company_name, website) & PATCH via /api/v1/companies
    comp = client.post(
        "/api/v1/companies",
        json={
            "id": "acme",
            "company_name": "Acme Corp",
            "website": "https://careers.acme.com/jobs",
        },
    )
    assert comp.status_code == 201
    assert comp.json()["id"] == "acme"
    assert comp.json()["name"] == "Acme Corp"
    assert comp.json()["career_url"] == "https://careers.acme.com/jobs"

    comp_upd = client.patch(
        "/api/v1/companies/acme",
        json={"url": "https://jobs.acme.com/openings"},
    )
    assert comp_upd.status_code == 200
    assert comp_upd.json()["career_url"] == "https://jobs.acme.com/openings"
    assert client.get("/api/v1/companies/missing").status_code == 404

    # Case-insensitive company search (?q= and ?search=)
    search_res = client.get("/api/v1/companies?q=ACME")
    assert search_res.status_code == 200
    assert [c["id"] for c in search_res.json()] == ["acme"]
    search_res2 = client.get("/api/v1/companies?search=corp")
    assert search_res2.status_code == 200
    assert [c["id"] for c in search_res2.json()] == ["acme"]
    assert client.get("/api/v1/companies?q=doesnotexist").json() == []

    # Subscriptions with target_job alias, filtering, limit, and /api/v1/crawl-plan
    sub1 = client.post(
        "/api/v1/subscriptions",
        json={"user_id": "usr_p1", "company_id": "acme", "target_job": "Backend Engineer"},
    )
    sub2 = client.post(
        "/api/v1/subscriptions",
        json={"user_id": "usr_p2", "company_id": "acme", "target_jobs": ["ML Engineer"]},
    )
    assert sub1.status_code == 201 and sub2.status_code == 201
    assert sub1.json()["target_jobs"] == ["Backend Engineer"]
    assert len(client.get("/api/v1/subscriptions?user_id=usr_p1").json()) == 1
    assert len(client.get("/api/v1/subscriptions?company_id=acme&limit=1").json()) == 1
    assert client.get("/api/v1/subscriptions?limit=999").status_code == 422

    plan = client.get("/api/v1/crawl-plan").json()
    assert len(plan) == 1
    assert plan[0]["company_id"] == "acme"
    assert plan[0]["subscriber_count"] == 2
    assert set(plan[0]["target_job"]) == {"Backend Engineer", "ML Engineer"}



def test_v5_company_search_and_developer_edits(test_env) -> None:
    client, _, _, _ = test_env
    url = "https://jobs.example.org/careers"
    create = client.post("/api/v1/companies", json={
        "company_id": "example", "name": "  North_100% Labs  ",
        "website_url": url, "human_review_needed": True,
    })
    assert create.status_code == 201
    assert create.json()["human_review_needed"] is True
    assert client.post("/companies", json={
        "company_id": "other", "name": "north_100% LABS", "career_url": url,
    }).status_code == 409
    assert client.post("/companies", json={
        "company_id": "other", "name": "NorthX1000 Labs", "career_url": url,
    }).status_code == 201
    for term in ["rTh_1", "100%", "_", "%"]:
        hits = client.get("/api/v1/companies", params={"q": term}).json()
        assert [(hit["id"], hit["name"], hit["career_url"]) for hit in hits] == [
            ("example", "North_100% Labs", url)
        ]
    assert client.patch("/companies/other", json={"name": "NORTH_100% labs"}).status_code == 409
    assert client.get("/companies/other").json()["name"] == "NorthX1000 Labs"
    for invalid in ["https://bad host.com", "https://x.com:bogus", "https://user:pass@example.org"]:
        assert client.patch("/companies/example", json={"career_url": invalid}).status_code == 422
    assert client.patch("/companies/example", json={
        "name": "North Labs", "website": url + "/jobs", "human_review_needed": False,
    }).status_code == 200
    saved = client.get("/companies/example").json()
    assert (saved["name"], saved["career_url"], saved["human_review_needed"]) == (
        "North Labs", url + "/jobs", False
    )
    assert client.delete("/companies/example").status_code == 200
    assert client.get("/companies/example").status_code == 404


def test_v5_profile_selections_preserve_existing_subscriptions(test_env) -> None:
    client, _, users, subs = test_env
    for cid in ["acme", "beta", "legacy"]:
        subs.create_company(company_id=cid, name=cid.title(), career_url=f"https://{cid}.example.org")
    selected = client.get("/companies?q=cmE").json()[0]["id"]
    profile = client.post("/api/v1/users", json={
        "user_id": "usr_v5", "email": "V5@example.org",
        "followed_company_ids": ["beta", selected, selected],
        "target_titles": [" Backend ", "QA", "QA"], "locations": ["London", "Remote"],
    })
    assert profile.status_code == 201
    saved = profile.json()
    assert saved["followed_company_ids"] == ["acme", "beta"]
    assert saved["target_titles"] == ["Backend", "QA"]
    assert saved["last_notified_at"] is None
    old = subs.create_subscription(
        user_id="usr_v5", company_id="legacy", target_jobs=["Data"], target_locations=["NYC"],
        include_existing_jobs=True, subscribed_at=1234567890,
    )
    path = "/api/v1/users/usr_v5"
    update = client.patch(path, json={
        "email": "changed@example.org", "followed_company_ids": ["legacy", "acme"],
        "target_titles": ["ML", "QA"],
    })
    assert update.status_code == 200
    assert update.json() == client.get(path).json() == client.get("/users").json()[0]
    assert update.json()["followed_company_ids"] == ["acme", "beta", "legacy"]
    assert update.json()["locations"] == ["London", "Remote"]
    assert update.json()["target_titles"] == ["ML", "QA"]
    assert subs.get_subscription(old["id"]) == old
    assert client.delete("/companies/legacy").status_code == 409
    assert client.patch(path, json={"locations": []}).json()["locations"] == []
    assert client.patch(path, json={"last_notified_at": 47}).status_code == 422
    assert users.get_user("usr_v5")["last_notified_at"] is None

    # Legacy subscription changes are immediately reflected by user CRUD.
    assert client.patch(f"/subscriptions/{old['id']}", json={"is_active": False}).status_code == 200
    assert client.get(path).json()["followed_company_ids"] == ["acme", "beta"]
    assert client.patch(path, json={"company_ids": ["legacy"]}).status_code == 200
    restored = subs.get_subscription(old["id"])
    assert restored["is_active"] and restored["subscribed_at"] == old["subscribed_at"]
    assert restored["target_jobs"] == ["Data"] and restored["target_locations"] == ["NYC"]


def test_v5_invalid_selection_rolls_back_profile_and_follows(test_env) -> None:
    client, _, users, subs = test_env
    for cid in ("available", "archived"):
        subs.create_company(company_id=cid, name=cid, career_url=f"https://{cid}.example.org")
    subs.update_company("archived", is_active=False)
    data = {"user_id": "usr_invalid", "email": "original@example.org"}
    for bad in (["available", "missing"], ["archived"], "available", [False], [None]):
        res = client.post("/users", json={**data, "followed_company_ids": bad})
        assert res.status_code == 422
        assert users.get_user("usr_invalid") is None
    assert client.post("/users", json=data).status_code == 201
    for invalid in [{"target_titles": [123]}, {"locations": {}}, {"company_ids": ["available", "missing"]}]:
        res = client.patch("/users/usr_invalid", json={**invalid, "email": "new@example.org"})
        assert res.status_code == 422
    assert users.get_user("usr_invalid")["email"] == data["email"]
    assert subs.list_subscriptions(user_id="usr_invalid") == []
