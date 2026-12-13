"""Manual CLI runner for V2 Step 3: crawl -> extract -> store -> match -> email."""

from __future__ import annotations

import argparse
from pathlib import Path

from dotenv import load_dotenv

from databases.jobs.repository import JobRepository
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository

from .models import ManualPipelineRequest
from .providers import build_default_provider
from .service import NotificationService


REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run manual crawl -> match -> email flow")
    parser.add_argument("--no-crawl", action="store_true", help="Skip crawling and match existing jobs")
    parser.add_argument("--user-id", default=None, help="Notify only a specific user_id")
    parser.add_argument("--digest-key", default=None, help="Stable digest window key (e.g. 2026-12-06)")
    parser.add_argument("--max-jobs", type=int, default=None, help="Optional cap per company crawl")
    args = parser.parse_args()

    service = NotificationService(
        job_repo=JobRepository(),
        user_repo=UserRepository(),
        sub_repo=SubscriptionRepository(),
        email_provider=build_default_provider(Path(__file__).resolve().parent / "outbox"),
    )
    res = service.run_manual_pipeline(
        ManualPipelineRequest(
            crawl_companies=not args.no_crawl,
            user_id=args.user_id,
            digest_key=args.digest_key,
            max_jobs_per_company=args.max_jobs,
        )
    )
    print(f"\n=== MANUAL PIPELINE COMPLETE (digest_key={res.digest_key}) ===")
    for c in res.crawled_companies:
        print(
            f"[CRAWL] {c.company_id} {c.company_name} (subs={c.subscriber_count}): "
            f"status={c.crawl_status} discovered={c.discovered_count} created={c.created_count}"
        )
    for d in res.deliveries:
        print(
            f"[DIGEST] {d.digest_id} -> {d.email} | status={d.status} | jobs={d.job_count} | "
            f"provider={d.provider_name} | msg_id={d.provider_message_id}"
        )


if __name__ == "__main__":
    main()
