"""Verification tests for V2 Step 2: Job DB list fields + User & Subscription DBs."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from dotenv import load_dotenv

from databases.jobs.repository import JobRepository, MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository


REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")


@pytest.fixture()
def job_repo() -> JobRepository:
    cfg = MySQLConfig.from_env(
        database_override=os.getenv("MYSQL_TEST_DATABASE", "jobalerts_jobs_test")
    )
    repo = JobRepository(config=cfg)
    repo.reset_tables()
    yield repo
    repo.reset_tables()


@pytest.fixture()
def user_repo() -> UserRepository:
    cfg = MySQLConfig.from_env(
        database_override=os.getenv("MYSQL_USERS_TEST_DATABASE", "jobalerts_users_test")
    )
    repo = UserRepository(config=cfg)
    repo.reset_tables()
    yield repo
    repo.reset_tables()


@pytest.fixture()
def sub_repo() -> SubscriptionRepository:
    cfg = MySQLConfig.from_env(
        database_override=os.getenv(
            "MYSQL_SUBSCRIPTIONS_TEST_DATABASE", "jobalerts_subscriptions_test"
        )
    )
    repo = SubscriptionRepository(config=cfg)
    repo.reset_tables()
    yield repo
    repo.reset_tables()


def test_job_db_stores_company_name_and_target_job_as_lists(job_repo: JobRepository) -> None:
    run_id = job_repo.start_crawl_run(
        company_id="stripe",
        company_name=["Stripe", "Stripe Inc."],
        career_url="https://boards.greenhouse.io/stripe",
    )
    action, created = job_repo.upsert_job(
        company_id="stripe",
        company_name=["Stripe", "Stripe Inc."],
        target_job=["Backend Engineer", "Software Engineer"],
        unique_key="greenhouse:9001",
        source_job_id="9001",
        canonical_url="https://stripe.com/jobs/9001",
        title="Backend Software Engineer",
        location="San Francisco, CA",
        department="Engineering",
        employment_type="Full-time",
        description_snippet="Build payment systems.",
        details={"ats": "greenhouse"},
        content_hash="a" * 64,
        extraction_method="structured_api:greenhouse",
        posted_at="2026-12-01T00:00:00Z",
        crawl_run_id=run_id,
    )
    assert action == "created"
    assert isinstance(created["company_name"], list)
    assert isinstance(created["target_job"], list)
    assert created["company_name"] == ["Stripe", "Stripe Inc."]
    assert created["target_job"] == ["Backend Engineer", "Software Engineer"]
    assert isinstance(created["posted_at"], int)
    assert isinstance(created["first_seen_at"], int)
    assert isinstance(created["last_seen_at"], int)
    assert isinstance(created["content_updated_at"], int)

    # Touching unchanged job merges any new target_job tags cleanly without duplicates.
    job_repo.touch_unchanged_job(
        company_id="stripe",
        unique_key="greenhouse:9001",
        crawl_run_id=run_id,
        company_name=["Stripe"],
        target_job=["ML Engineer", "Backend Engineer"],
    )
    refreshed = job_repo.get_job_by_unique_key("stripe", "greenhouse:9001")
    assert refreshed is not None
    assert refreshed["company_name"] == ["Stripe", "Stripe Inc."]
    assert refreshed["target_job"] == ["Backend Engineer", "Software Engineer", "ML Engineer"]


def test_multi_user_subscriptions_deduplicate_company_crawls(
    user_repo: UserRepository,
    sub_repo: SubscriptionRepository,
) -> None:
    alice = user_repo.upsert_user(
        user_id="usr_alice",
        email="alice@example.com",
        display_name="Alice",
        new_subscriber_policy="only_new",
    )
    bob = user_repo.upsert_user(
        user_id="usr_bob",
        email="bob@example.com",
        display_name="Bob",
        new_subscriber_policy="include_existing",
    )

    sub_repo.upsert_company(
        company_id="stripe",
        name="Stripe",
        career_url="https://boards.greenhouse.io/stripe",
    )
    sub_repo.upsert_company(
        company_id="idle-co",
        name="Idle Co",
        career_url="https://boards.greenhouse.io/idle",
    )

    # Both Alice and Bob subscribe to Stripe (and subscribing twice does not create duplicates).
    sub_repo.subscribe(
        user_id=alice["id"],
        company_id="stripe",
        target_jobs=["Backend Engineer"],
        include_existing_jobs=False,
    )
    sub_repo.subscribe(
        user_id=alice["id"],
        company_id="stripe",
        target_jobs=["Platform Engineer"],
        include_existing_jobs=False,
    )
    sub_repo.subscribe(
        user_id=bob["id"],
        company_id="stripe",
        target_jobs=["ML Engineer"],
        include_existing_jobs=True,
    )

    stripe_subs = sub_repo.list_subscribers_for_company("stripe")
    assert len(stripe_subs) == 2
    assert {s["user_id"] for s in stripe_subs} == {"usr_alice", "usr_bob"}

    # Crawl planner returns ONLY 1 crawl entry for Stripe (skipping idle-co with 0 subscribers).
    crawl_plan = sub_repo.list_companies_to_crawl()
    assert len(crawl_plan) == 1
    assert crawl_plan[0]["company_id"] == "stripe"
    assert crawl_plan[0]["company_name"] == ["Stripe"]
    assert crawl_plan[0]["subscriber_count"] == 2
    assert set(crawl_plan[0]["target_job"]) == {
        "Backend Engineer",
        "Platform Engineer",
        "ML Engineer",
    }


def test_new_subscriber_policy_only_new_vs_include_existing(
    job_repo: JobRepository,
    user_repo: UserRepository,
    sub_repo: SubscriptionRepository,
) -> None:
    alice = user_repo.upsert_user(
        user_id="usr_alice", email="alice@example.com", new_subscriber_policy="only_new"
    )
    bob = user_repo.upsert_user(
        user_id="usr_bob", email="bob@example.com", new_subscriber_policy="include_existing"
    )
    sub_repo.upsert_company(
        company_id="stripe", name="Stripe", career_url="https://boards.greenhouse.io/stripe"
    )

    run_id = job_repo.start_crawl_run(
        company_id="stripe", company_name=["Stripe"], career_url="https://boards.greenhouse.io/stripe"
    )
    # Job discovered BEFORE subscription
    job_repo.upsert_job(
        company_id="stripe",
        company_name=["Stripe"],
        target_job=["Backend Engineer"],
        unique_key="greenhouse:old1",
        source_job_id="old1",
        canonical_url="https://stripe.com/jobs/old1",
        title="Existing Backend Role",
        location="Remote",
        department="Eng",
        employment_type=None,
        description_snippet=None,
        details={},
        content_hash="1" * 64,
        extraction_method="structured_api:greenhouse",
        posted_at="2026-11-01T00:00:00Z",
        crawl_run_id=run_id,
        observed_at="2026-12-01T08:00:00+00:00",
    )

    # Both subscribe at 2026-12-02T09:00:00+00:00
    sub_time = "2026-12-02T09:00:00+00:00"
    alice_sub = sub_repo.subscribe(
        user_id=alice["id"],
        company_id="stripe",
        target_jobs=["Backend Engineer"],
        include_existing_jobs=False,
        subscribed_at=sub_time,
    )
    bob_sub = sub_repo.subscribe(
        user_id=bob["id"],
        company_id="stripe",
        target_jobs=["Backend Engineer"],
        include_existing_jobs=True,
        subscribed_at=sub_time,
    )

    # Job discovered AFTER subscription
    job_repo.upsert_job(
        company_id="stripe",
        company_name=["Stripe"],
        target_job=["Backend Engineer"],
        unique_key="greenhouse:new1",
        source_job_id="new1",
        canonical_url="https://stripe.com/jobs/new1",
        title="New Backend Role",
        location="Remote",
        department="Eng",
        employment_type=None,
        description_snippet=None,
        details={},
        content_hash="2" * 64,
        extraction_method="structured_api:greenhouse",
        posted_at="2026-12-03T00:00:00Z",
        crawl_run_id=run_id,
        observed_at="2026-12-03T09:00:00+00:00",
    )

    # Alice (only_new) receives only jobs discovered after subscribed_at.
    alice_jobs = job_repo.list_jobs(
        company_id="stripe",
        active_only=True,
        discovered_after=None if alice_sub["include_existing_jobs"] else alice_sub["subscribed_at"],
    )
    assert [j["source_job_id"] for j in alice_jobs] == ["new1"]
    assert isinstance(alice["created_at"], int)
    assert alice["last_notified_at"] is None
    assert isinstance(alice_sub["subscribed_at"], int)
    assert isinstance(alice_jobs[0]["first_seen_at"], int)
    assert alice_jobs[0]["first_seen_at"] > alice_sub["subscribed_at"]

    # Bob (include_existing) receives both existing and newly discovered active jobs.
    bob_jobs = job_repo.list_jobs(
        company_id="stripe",
        active_only=True,
        discovered_after=None if bob_sub["include_existing_jobs"] else bob_sub["subscribed_at"],
    )
    assert {j["source_job_id"] for j in bob_jobs} == {"old1", "new1"}
