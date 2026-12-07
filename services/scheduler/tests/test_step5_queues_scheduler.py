"""Verification tests for V2 Roadmap Step 5: Independent Queues & Scheduling against MySQL."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from databases.jobs.repository import JobRepository, MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.extractors import DiscoveryResult, RawJobCandidate
from services.crawler.service import CrawlerService
from services.crawler.utils import compute_content_hash
from services.notification.providers import (
    EmailDeliveryError,
    OutboundEmail,
    SendResult,
)
from services.notification.service import NotificationService, make_digest_id
from services.scheduler.app import create_app
from services.scheduler.queue_repository import QueueRepository
from services.scheduler.scheduler import SchedulerConfig, SchedulerService
from services.scheduler.workers import CrawlWorker, NotificationWorker


REPO_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(REPO_ROOT / ".env")


@pytest.fixture()
def env_repos():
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
    queue_cfg = MySQLConfig.from_env(
        database_override=os.getenv("MYSQL_QUEUES_TEST_DATABASE", "jobalerts_queues_test")
    )
    job_repo = JobRepository(config=job_cfg)
    user_repo = UserRepository(config=user_cfg)
    sub_repo = SubscriptionRepository(config=sub_cfg)
    queue_repo = QueueRepository(config=queue_cfg)

    for repo in (job_repo, user_repo, sub_repo, queue_repo):
        repo.reset_tables()

    yield job_repo, user_repo, sub_repo, queue_repo

    for repo in (job_repo, user_repo, sub_repo, queue_repo):
        repo.reset_tables()


class RoutingFetcher:
    """Returns canned DiscoveryResults or exceptions per website URL."""

    def __init__(self, responses_by_url: dict[str, list[DiscoveryResult | Exception]]) -> None:
        self._map = {k: list(v) for k, v in responses_by_url.items()}

    def discover(self, website: str, max_jobs: int | None = None) -> DiscoveryResult:
        seq = self._map[website]
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, Exception):
            raise item
        return item


class MockEmailProvider:
    name = "mock_email"

    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.sent: list[OutboundEmail] = []

    def send(self, message: OutboundEmail) -> SendResult:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise EmailDeliveryError("Transient SMTP 421 error")
        self.sent.append(message)
        return SendResult(provider_name=self.name, provider_message_id=f"mock-{len(self.sent)}")


def _gh_candidate(company_slug: str, job_id: int, title: str) -> RawJobCandidate:
    payload = {
        "id": job_id,
        "title": title,
        "absolute_url": f"https://boards.greenhouse.io/{company_slug}/jobs/{job_id}",
        "location": {"name": "Remote"},
        "departments": [{"name": "Engineering"}],
        "first_published": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
        "content": f"<p>{title}</p>",
    }
    raw = json.dumps(payload, sort_keys=True)
    return RawJobCandidate(
        unique_key=f"greenhouse:{job_id}",
        canonical_url=payload["absolute_url"],
        content_type="json",
        raw_content=raw,
        content_hash=compute_content_hash(raw),
        source_job_id=str(job_id),
        parser_hint="greenhouse",
    )


def test_timezone_schedule_9am_crawl_and_10am_digest_once_per_day(env_repos) -> None:
    _, user_repo, sub_repo, queue_repo = env_repos
    user_repo.upsert_user(user_id="usr_1", email="u1@example.com")
    user_repo.upsert_user(user_id="usr_2", email="u2@example.com")
    sub_repo.upsert_company(
        company_id="google", name="Google", career_url="https://boards.greenhouse.io/google"
    )
    # Two users follow Google -> still only 1 company crawl task at 9 a.m.
    sub_repo.subscribe(user_id="usr_1", company_id="google", include_existing_jobs=True)
    sub_repo.subscribe(user_id="usr_2", company_id="google", include_existing_jobs=True)

    tz = ZoneInfo("America/New_York")
    scheduler = SchedulerService(
        queue_repo=queue_repo,
        sub_repo=sub_repo,
        user_repo=user_repo,
        config=SchedulerConfig(
            mode="daily",
            timezone_name="America/New_York",
            crawl_hour=9,
            crawl_minute=0,
            digest_hour=10,
            digest_minute=0,
        ),
    )

    # 08:59 NY -> neither fires
    t_859 = datetime(2026, 12, 7, 8, 59, tzinfo=tz)
    r0 = scheduler.tick(now=t_859)
    assert not r0["crawl_triggered"] and not r0["digest_triggered"]

    # 09:00 NY -> 1 crawl task enqueued for Google; digest not yet
    t_900 = datetime(2026, 12, 7, 9, 0, tzinfo=tz)
    r1 = scheduler.tick(now=t_900)
    assert r1["crawl_triggered"] and r1["crawl_enqueued"] == 1
    assert not r1["digest_triggered"]

    # 09:05 NY -> idempotent, does NOT double-enqueue
    t_905 = datetime(2026, 12, 7, 9, 5, tzinfo=tz)
    r2 = scheduler.tick(now=t_905)
    assert not r2["crawl_triggered"] and not r2["digest_triggered"]

    # 10:00 NY -> 2 user digest tasks enqueued (1 per active user)
    t_1000 = datetime(2026, 12, 7, 10, 0, tzinfo=tz)
    r3 = scheduler.tick(now=t_1000)
    assert not r3["crawl_triggered"]
    assert r3["digest_triggered"] and r3["digest_enqueued"] == 2

    # 10:15 NY -> idempotent, does NOT double-enqueue
    t_1015 = datetime(2026, 12, 7, 10, 15, tzinfo=tz)
    r4 = scheduler.tick(now=t_1015)
    assert not r4["digest_triggered"]

    assert queue_repo.queue_stats("crawl")["pending"] == 1
    assert queue_repo.queue_stats("notification")["pending"] == 2


def test_hourly_end_of_hour_schedule_triggers_once_per_hour(env_repos) -> None:
    _, user_repo, sub_repo, queue_repo = env_repos
    user_repo.upsert_user(user_id="usr_allan", email="allan@example.com")
    sub_repo.upsert_company(
        company_id="google", name="Google", career_url="https://boards.greenhouse.io/google"
    )
    sub_repo.subscribe(user_id="usr_allan", company_id="google", include_existing_jobs=True)

    tz = ZoneInfo("America/New_York")
    scheduler = SchedulerService(
        queue_repo=queue_repo,
        sub_repo=sub_repo,
        user_repo=user_repo,
        config=SchedulerConfig(
            mode="hourly",
            timezone_name="America/New_York",
            crawl_minute=55,
            digest_minute=59,
        ),
    )

    # 18:54 -> neither fires
    r0 = scheduler.tick(now=datetime(2026, 12, 7, 18, 54, tzinfo=tz))
    assert not r0["crawl_triggered"] and not r0["digest_triggered"]

    # 18:55 -> hourly crawl fires once for 2026-12-07-18
    r1 = scheduler.tick(now=datetime(2026, 12, 7, 18, 55, tzinfo=tz))
    assert r1["crawl_triggered"] and r1["crawl_enqueued"] == 1
    assert not r1["digest_triggered"]

    # 18:59 -> hourly digest fires once for 2026-12-07-18; crawl does NOT re-fire
    r2 = scheduler.tick(now=datetime(2026, 12, 7, 18, 59, tzinfo=tz))
    assert not r2["crawl_triggered"]
    assert r2["digest_triggered"] and r2["digest_enqueued"] == 1

    # 18:59:30 -> idempotent, neither re-fires
    r3 = scheduler.tick(now=datetime(2026, 12, 7, 18, 59, 30, tzinfo=tz))
    assert not r3["crawl_triggered"] and not r3["digest_triggered"]

    # Next hour 19:55 and 19:59 -> fires again for 2026-12-07-19!
    r4 = scheduler.tick(now=datetime(2026, 12, 7, 19, 55, tzinfo=tz))
    assert r4["crawl_triggered"] and r4["window_key"] == "2026-12-07-19"
    r5 = scheduler.tick(now=datetime(2026, 12, 7, 19, 59, tzinfo=tz))
    assert r5["digest_triggered"] and r5["window_key"] == "2026-12-07-19"

    assert queue_repo.queue_stats("crawl")["pending"] == 2
    assert queue_repo.queue_stats("notification")["pending"] == 2


def test_bounded_retries_and_dead_letter_requeue(env_repos) -> None:
    job_repo, user_repo, sub_repo, queue_repo = env_repos
    sub_repo.upsert_company(
        company_id="flakyco", name="FlakyCo", career_url="https://boards.greenhouse.io/flakyco"
    )
    user_repo.upsert_user(user_id="usr_1", email="u1@example.com")
    sub_repo.subscribe(user_id="usr_1", company_id="flakyco", include_existing_jobs=True)

    c1 = _gh_candidate("flakyco", 501, "Site Reliability Engineer")
    fetcher = RoutingFetcher(
        {
            "https://boards.greenhouse.io/flakyco": [
                RuntimeError("503 down #1"),
                RuntimeError("503 down #2"),
                RuntimeError("503 down #3"),
                DiscoveryResult(strategy_used="structured_api:greenhouse", candidates=[c1], is_complete=True),
            ]
        }
    )
    crawler = CrawlerService(repository=job_repo, fetcher=fetcher)
    worker = CrawlWorker(
        queue_repo=queue_repo,
        crawler_service=crawler,
        base_backoff_seconds=0,
    )

    _, task = queue_repo.enqueue_crawl_task(
        company_id="flakyco",
        schedule_date="2026-12-07",
        payload={
            "company_id": "flakyco",
            "company_name": ["FlakyCo"],
            "website": "https://boards.greenhouse.io/flakyco",
            "target_job": [],
        },
        max_attempts=3,
    )

    # Attempt 1 & 2 fail -> still pending for retry
    a1 = worker.process_one()
    assert a1 is not None and a1["status"] == "pending" and a1["attempts"] == 1
    a2 = worker.process_one()
    assert a2 is not None and a2["status"] == "pending" and a2["attempts"] == 2
    # Attempt 3 exhausts max_attempts=3 -> terminal 'failed' (dead-letter)
    a3 = worker.process_one()
    assert a3 is not None and a3["status"] == "failed" and a3["attempts"] == 3
    assert "503 down #3" in (a3["last_error"] or "")
    assert a3["crawl_run_id"] is not None

    # No more automatic retries once in dead-letter
    assert worker.process_one() is None

    # Manual requeue succeeds on attempt 4 and tracks completed crawl_run_id
    requeued = queue_repo.requeue_failed_task("crawl", task["id"], extra_attempts=1)
    assert requeued is not None and requeued["status"] == "pending"
    a4 = worker.process_one()
    assert a4 is not None and a4["status"] == "completed"
    assert a4["crawl_status"] == "completed"
    assert len(job_repo.list_jobs(company_id="flakyco")) == 1


def test_slow_crawl_at_digest_time_carries_late_discoveries_to_next_digest(env_repos) -> None:
    """10 a.m. digest sends available results immediately; slow crawl's jobs appear in next digest."""
    job_repo, user_repo, sub_repo, queue_repo = env_repos
    user_repo.upsert_user(user_id="usr_allan", email="allan@example.com")
    sub_repo.upsert_company(
        company_id="fastco", name="FastCo", career_url="https://boards.greenhouse.io/fastco"
    )
    sub_repo.upsert_company(
        company_id="slowco", name="SlowCo", career_url="https://boards.greenhouse.io/slowco"
    )
    sub_repo.subscribe(user_id="usr_allan", company_id="fastco", include_existing_jobs=True)
    sub_repo.subscribe(user_id="usr_allan", company_id="slowco", include_existing_jobs=True)

    fetcher = RoutingFetcher(
        {
            "https://boards.greenhouse.io/fastco": [
                DiscoveryResult(
                    strategy_used="structured_api:greenhouse",
                    candidates=[_gh_candidate("fastco", 601, "Fast Backend Role")],
                    is_complete=True,
                )
            ],
            "https://boards.greenhouse.io/slowco": [
                DiscoveryResult(
                    strategy_used="structured_api:greenhouse",
                    candidates=[_gh_candidate("slowco", 602, "Slow Late-Crawled Role")],
                    is_complete=True,
                )
            ],
        }
    )
    crawler = CrawlerService(repository=job_repo, fetcher=fetcher)
    provider = MockEmailProvider()
    notifier = NotificationService(
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
        crawler_service=crawler,
    )
    scheduler = SchedulerService(queue_repo=queue_repo, sub_repo=sub_repo, user_repo=user_repo)
    crawl_worker = CrawlWorker(queue_repo=queue_repo, crawler_service=crawler, base_backoff_seconds=0)
    notify_worker = NotificationWorker(
        queue_repo=queue_repo, notification_service=notifier, base_backoff_seconds=0
    )

    # 09:00 a.m.: enqueue both company crawls, but only fastco finishes before 10:00 a.m.
    scheduler.enqueue_scheduled_crawls(schedule_date="2026-12-07")
    first_crawl = crawl_worker.process_one()
    assert first_crawl is not None and first_crawl["company_id"] == "fastco"
    assert first_crawl["status"] == "completed"

    # 10:00 a.m.: digest runs while slowco is STILL pending/running -> delivers fastco immediately!
    scheduler.enqueue_scheduled_digests(digest_key="2026-12-07")
    d1_task = notify_worker.process_one()
    assert d1_task is not None and d1_task["status"] == "completed"
    assert d1_task["delivery_status"] == "sent"
    assert len(provider.sent) == 1
    assert "Fast Backend Role" in provider.sent[0].text_body
    assert "Slow Late-Crawled Role" not in provider.sent[0].text_body

    # 10:20 a.m.: slow crawl finally finishes!
    second_crawl = crawl_worker.process_one()
    assert second_crawl is not None and second_crawl["company_id"] == "slowco"
    assert second_crawl["status"] == "completed"

    # Next day 10:00 a.m.: digest automatically carries slowco's late-discovered job without duplicating fastco!
    scheduler.enqueue_scheduled_digests(digest_key="2026-12-08")
    d2_task = notify_worker.process_one()
    assert d2_task is not None and d2_task["status"] == "completed"
    assert d2_task["delivery_status"] == "sent"
    assert len(provider.sent) == 2
    assert "Slow Late-Crawled Role" in provider.sent[1].text_body
    assert "Fast Backend Role" not in provider.sent[1].text_body


def test_duplicate_task_delivery_and_worker_restart_do_not_lose_jobs_or_resend_digests(
    env_repos,
) -> None:
    job_repo, user_repo, sub_repo, queue_repo = env_repos
    user_repo.upsert_user(user_id="usr_allan", email="allan@example.com")
    sub_repo.upsert_company(
        company_id="google", name="Google", career_url="https://boards.greenhouse.io/google"
    )
    sub_repo.subscribe(user_id="usr_allan", company_id="google", include_existing_jobs=True)

    fetcher = RoutingFetcher(
        {
            "https://boards.greenhouse.io/google": [
                DiscoveryResult(
                    strategy_used="structured_api:greenhouse",
                    candidates=[_gh_candidate("google", 701, "Staff Cloud Engineer")],
                    is_complete=True,
                )
            ]
        }
    )
    crawler = CrawlerService(repository=job_repo, fetcher=fetcher)
    provider = MockEmailProvider()
    notifier = NotificationService(
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
        crawler_service=crawler,
    )

    t0 = datetime(2026, 12, 7, 14, 0, tzinfo=ZoneInfo("UTC"))
    # Enqueue crawl task (duplicate enqueue with same task_key is a no-op)
    c_new1, crawl_task = queue_repo.enqueue_crawl_task(
        company_id="google",
        schedule_date="2026-12-07",
        payload={
            "company_id": "google",
            "company_name": ["Google"],
            "website": "https://boards.greenhouse.io/google",
            "target_job": [],
        },
        now=t0,
    )
    c_new2, _ = queue_repo.enqueue_crawl_task(
        company_id="google",
        schedule_date="2026-12-07",
        payload={"company_id": "google", "website": "https://boards.greenhouse.io/google"},
        now=t0,
    )
    assert c_new1 is True and c_new2 is False

    # Worker 1 claims crawl task and CRASHES before completing (never acks)
    claimed_by_dead_worker = queue_repo.claim_next_task(
        "crawl", worker_id="dead-worker-1", lease_seconds=60, now=t0
    )
    assert claimed_by_dead_worker is not None and claimed_by_dead_worker["status"] == "processing"

    # After lease expires (t0 + 61s), Worker 2 starts up, reclaims task, and persists job without losing it
    t_after_lease = t0 + timedelta(seconds=61)
    recovered_worker = CrawlWorker(
        queue_repo=queue_repo,
        crawler_service=crawler,
        worker_id="restarted-worker-2",
        lease_seconds=60,
        base_backoff_seconds=0,
    )
    finished = recovered_worker.process_one(now=t_after_lease)
    assert finished is not None and finished["status"] == "completed"
    assert finished["attempts"] == 2
    assert len(job_repo.list_jobs(company_id="google")) == 1

    # Now enqueue notification task and deliver once
    digest_id = make_digest_id("usr_allan", "2026-12-07")
    queue_repo.enqueue_notification_task(
        user_id="usr_allan",
        digest_key="2026-12-07",
        digest_id=digest_id,
        payload={"user_id": "usr_allan", "digest_key": "2026-12-07"},
        now=t_after_lease,
    )
    notify_worker = NotificationWorker(
        queue_repo=queue_repo, notification_service=notifier, base_backoff_seconds=0
    )
    n1 = notify_worker.process_one(now=t_after_lease)
    assert n1 is not None and n1["status"] == "completed" and n1["delivery_status"] == "sent"
    assert len(provider.sent) == 1

    # Simulate duplicate task delivery with a different task_key targeting the SAME digest_key
    queue_repo.enqueue_notification_task(
        user_id="usr_allan",
        digest_key="2026-12-07",
        digest_id=digest_id,
        task_key="notify:usr_allan:2026-12-07:dup-delivery",
        payload={"user_id": "usr_allan", "digest_key": "2026-12-07"},
        now=t_after_lease,
    )
    n2 = notify_worker.process_one(now=t_after_lease)
    assert n2 is not None and n2["status"] == "completed"
    assert n2["delivery_status"] == "skipped_already_sent"
    assert len(provider.sent) == 1  # Completed digest was NOT recreated or resent!


def test_scheduler_http_api_health_and_queues(env_repos) -> None:
    job_repo, user_repo, sub_repo, queue_repo = env_repos
    app = create_app(
        job_config=job_repo.config,
        user_config=user_repo.config,
        sub_config=sub_repo.config,
        queue_config=queue_repo.config,
        email_provider=MockEmailProvider(),
        start_background_loops=False,
    )
    client = TestClient(app)

    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["service"] == "scheduler"
    assert "crawl" in body["queues"] and "notification" in body["queues"]

    dlq = client.get("/queues/dead-letter")
    assert dlq.status_code == 200
    assert dlq.json() == {"crawl_failed": [], "notification_failed": []}
