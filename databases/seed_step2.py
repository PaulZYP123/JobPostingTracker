"""Seed script for V2 Roadmap Step 2: test users, company sources, and subscriptions.

New-subscriber policy (default):
    `only_new` (`include_existing_jobs=False`) — new subscribers receive only jobs
    discovered (`first_seen_at`) AFTER their `subscribed_at` timestamp, avoiding a
    noisy backlog blast on first sign-up. Subscribers can opt into
    `include_existing_jobs=True` if they want active historical postings included.
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository


REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")


def seed() -> None:
    user_repo = UserRepository()
    sub_repo = SubscriptionRepository()

    # 1. Seed test users with stable identifiers
    alice = user_repo.upsert_user(
        user_id="usr_alice",
        email="alice@example.com",
        display_name="Alice Chen",
        timezone="America/New_York",
        digest_hour=10,
        new_subscriber_policy="only_new",
    )
    bob = user_repo.upsert_user(
        user_id="usr_bob",
        email="bob@example.com",
        display_name="Bob Patel",
        timezone="America/Los_Angeles",
        digest_hour=10,
        new_subscriber_policy="include_existing",
    )
    charlie = user_repo.upsert_user(
        user_id="usr_charlie",
        email="charlie@example.com",
        display_name="Charlie Kim",
        timezone="America/Chicago",
        digest_hour=10,
        new_subscriber_policy="only_new",
    )

    # 2. Seed company sources using stable identifiers
    stripe = sub_repo.upsert_company(
        company_id="stripe",
        name="Stripe",
        career_url="https://boards.greenhouse.io/stripe",
    )
    python_org = sub_repo.upsert_company(
        company_id="python-org",
        name="Python Job Board",
        career_url="https://www.python.org/jobs/",
    )
    # Seed an unsubscribed company to verify crawl planner skips companies with 0 subscribers
    sub_repo.upsert_company(
        company_id="unsubscribed-co",
        name="Unsubscribed Co",
        career_url="https://boards.greenhouse.io/example",
    )

    # 3. Seed user-to-company subscriptions (multiple users follow the same companies)
    sub_repo.subscribe(
        user_id=alice["id"],
        company_id=stripe["id"],
        target_jobs=["Software Engineer", "Backend Engineer"],
        include_existing_jobs=False,
    )
    sub_repo.subscribe(
        user_id=bob["id"],
        company_id=stripe["id"],
        target_jobs=["ML Engineer", "AI Sales"],
        include_existing_jobs=True,
    )
    sub_repo.subscribe(
        user_id=bob["id"],
        company_id=python_org["id"],
        target_jobs=["Python Developer"],
        include_existing_jobs=False,
    )
    sub_repo.subscribe(
        user_id=charlie["id"],
        company_id=python_org["id"],
        target_jobs=["Software Developer Intern", "Researcher"],
        include_existing_jobs=False,
    )

    print("=== SEEDED USERS ===")
    for u in user_repo.list_users():
        print(
            f"- {u['id']} | {u['email']} | tz={u['timezone']} | "
            f"digest_hour={u['digest_hour']} | policy={u['new_subscriber_policy']}"
        )

    print("\n=== DEDUPLICATED CRAWL PLAN (1 CRAWL PER FOLLOWED COMPANY) ===")
    crawl_plan = sub_repo.list_companies_to_crawl()
    for item in crawl_plan:
        print(
            f"- company_id={item['company_id']} | company_name={item['company_name']} | "
            f"subscribers={item['subscriber_count']} | target_job={item['target_job']} | "
            f"url={item['career_url']}"
        )

    print(
        f"\nSeed complete: {len(user_repo.list_users())} users, "
        f"{len(sub_repo.list_companies())} companies registered, "
        f"{len(crawl_plan)} unique companies need crawling."
    )


if __name__ == "__main__":
    seed()
