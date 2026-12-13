"""Verification tests for V2 Roadmap Step 5: GCP Cloud Tasks Queues & Scheduling against MySQL."""

from __future__ import annotations

import json
import os
from datetime import datetime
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
from services.scheduler.app import create_app
from services.scheduler.cloud_tasks_client import (
    CloudTasksConfig,
    InMemoryCloudTasksDispatcher,
)
from services.scheduler.queue_repository import QueueRepository
from services.scheduler.scheduler import SchedulerConfig, SchedulerService


REPO_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(REPO_ROOT / ".env")
TEST_TOKEN = "test-cloud-tasks-secret-token"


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


def _dispatch_next_cloud_task(
    client: TestClient,
    dispatcher: InMemoryCloudTasksDispatcher,
    queue: str,
):
    """Simulate GCP Cloud Tasks pushing the next queued HTTP task to /tasks/{queue}."""
    task = dispatcher.pop_next(queue)
    assert task is not None
    res = client.post(
        f"/tasks/{queue}",
        json=task["payload"],
        headers={
            "X-CloudTasks-Token": TEST_TOKEN,
            "X-CloudTasks-TaskRetryCount": str(task["retry_count"]),
            "X-CloudTasks-TaskName": task["cloud_task_name"],
        },
    )
    if res.status_code >= 500:
        dispatcher.requeue_on_failure(queue, task, res.text)
    return res


def test_timezone_schedule_9am_crawl_and_10am_digest_once_per_day(env_repos) -> None:
    _, user_repo, sub_repo, queue_repo = env_repos
    user_repo.upsert_user(user_id="usr_1", email="u1@example.com")
    user_repo.upsert_user(user_id="usr_2", email="u2@example.com")
    sub_repo.upsert_company(
        company_id="google", name="Google", career_url="https://boards.greenhouse.io/google"
    )
    sub_repo.subscribe(user_id="usr_1", company_id="google", include_existing_jobs=True)
    sub_repo.subscribe(user_id="usr_2", company_id="google", include_existing_jobs=True)

    tz = ZoneInfo("America/New_York")
    dispatcher = InMemoryCloudTasksDispatcher()
    scheduler = SchedulerService(
        queue_repo=queue_repo,
        sub_repo=sub_repo,
        user_repo=user_repo,
        dispatcher=dispatcher,
        config=SchedulerConfig(
            mode="daily",
            timezone_name="America/New_York",
            crawl_hour=9,
            crawl_minute=0,
            digest_hour=10,
            digest_minute=0,
        ),
    )

    assert not scheduler.tick(now=datetime(2026, 12, 7, 8, 59, tzinfo=tz))["crawl_triggered"]

    r1 = scheduler.tick(now=datetime(2026, 12, 7, 9, 0, tzinfo=tz))
    assert r1["crawl_triggered"] and r1["crawl_enqueued"] == 1
    assert not r1["digest_triggered"]
    assert isinstance(r1["unix_time"], int)
    assert r1["unix_time"] == int(datetime(2026, 12, 7, 9, 0, tzinfo=tz).timestamp())

    # Repeated tick at 09:05 does NOT double-enqueue
    r2 = scheduler.tick(now=datetime(2026, 12, 7, 9, 5, tzinfo=tz))
    assert not r2["crawl_triggered"] and not r2["digest_triggered"]

    # 10:00 NY -> 2 independent user notification Cloud Tasks enqueued
    r3 = scheduler.tick(now=datetime(2026, 12, 7, 10, 0, tzinfo=tz))
    assert r3["digest_triggered"] and r3["digest_enqueued"] == 2
    assert not scheduler.tick(now=datetime(2026, 12, 7, 10, 15, tzinfo=tz))["digest_triggered"]

    assert len(dispatcher.list_pending_tasks("crawl")) == 1
    assert len(dispatcher.list_pending_tasks("notification")) == 2
    triggers = queue_repo.list_triggers(limit=10)
    assert len(triggers) == 2
    assert all(isinstance(t["triggered_at"], int) for t in triggers)


def test_digest_scheduling_paginates_active_users(env_repos) -> None:
    _, user_repo, sub_repo, queue_repo = env_repos
    active_ids = {f"usr_{index:03d}" for index in range(102)}
    for user_id in sorted(active_ids):
        user_repo.upsert_user(user_id=user_id, email=f"{user_id}@example.com")
    inactive_id = "usr_050"
    user_repo.update_user(inactive_id, is_active=False)
    active_ids.remove(inactive_id)

    dispatcher = InMemoryCloudTasksDispatcher()
    scheduler = SchedulerService(
        queue_repo=queue_repo,
        sub_repo=sub_repo,
        user_repo=user_repo,
        dispatcher=dispatcher,
    )
    result = scheduler.enqueue_scheduled_digests(digest_key="2026-12-07")
    assert result["users_considered"] == result["enqueued_new"] == len(active_ids)
    assert {task["payload"]["user_id"] for task in result["tasks"]} == active_ids

    # Cloud Tasks task-name deduplication prevents duplicates on repeat enqueue
    repeated = scheduler.enqueue_scheduled_digests(digest_key="2026-12-07")
    assert repeated["users_considered"] == len(active_ids)
    assert repeated["enqueued_new"] == 0
    assert len(dispatcher.list_pending_tasks("notification", limit=200)) == len(active_ids)


def test_hourly_end_of_hour_schedule_triggers_once_per_hour(env_repos) -> None:
    _, user_repo, sub_repo, queue_repo = env_repos
    user_repo.upsert_user(user_id="usr_allan", email="allan@example.com")
    sub_repo.upsert_company(
        company_id="google", name="Google", career_url="https://boards.greenhouse.io/google"
    )
    sub_repo.subscribe(user_id="usr_allan", company_id="google", include_existing_jobs=True)

    tz = ZoneInfo("America/New_York")
    dispatcher = InMemoryCloudTasksDispatcher()
    scheduler = SchedulerService(
        queue_repo=queue_repo,
        sub_repo=sub_repo,
        user_repo=user_repo,
        dispatcher=dispatcher,
        config=SchedulerConfig(
            mode="hourly",
            timezone_name="America/New_York",
            crawl_minute=55,
            digest_minute=59,
        ),
    )

    r0 = scheduler.tick(now=datetime(2026, 12, 7, 18, 54, tzinfo=tz))
    assert not r0["crawl_triggered"] and not r0["digest_triggered"]

    r1 = scheduler.tick(now=datetime(2026, 12, 7, 18, 55, tzinfo=tz))
    assert r1["crawl_triggered"] and r1["crawl_enqueued"] == 1
    assert not r1["digest_triggered"]

    r2 = scheduler.tick(now=datetime(2026, 12, 7, 18, 59, tzinfo=tz))
    assert not r2["crawl_triggered"] and r2["digest_triggered"] and r2["digest_enqueued"] == 1

    r3 = scheduler.tick(now=datetime(2026, 12, 7, 18, 59, 30, tzinfo=tz))
    assert not r3["crawl_triggered"] and not r3["digest_triggered"]

    r4 = scheduler.tick(now=datetime(2026, 12, 7, 19, 55, tzinfo=tz))
    assert r4["crawl_triggered"] and r4["window_key"] == "2026-12-07-19"
    r5 = scheduler.tick(now=datetime(2026, 12, 7, 19, 59, tzinfo=tz))
    assert r5["digest_triggered"] and r5["window_key"] == "2026-12-07-19"

    assert len(dispatcher.list_pending_tasks("crawl")) == 2
    assert len(dispatcher.list_pending_tasks("notification")) == 2


def test_cloud_tasks_bounded_retries_auth_and_dead_letter_requeue(env_repos) -> None:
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
                DiscoveryResult(
                    strategy_used="structured_api:greenhouse", candidates=[c1], is_complete=True
                ),
            ]
        }
    )
    dispatcher = InMemoryCloudTasksDispatcher(max_attempts=3)
    app = create_app(
        job_config=job_repo.config,
        user_config=user_repo.config,
        sub_config=sub_repo.config,
        queue_config=queue_repo.config,
        scheduler_config=SchedulerConfig(max_attempts=3),
        cloud_tasks_config=CloudTasksConfig(project_id="test", auth_token=TEST_TOKEN),
        dispatcher=dispatcher,
        crawler_service=CrawlerService(repository=job_repo, fetcher=fetcher),
        email_provider=MockEmailProvider(),
        start_background_loops=False,
    )
    client = TestClient(app)

    # Unauthorized request to /tasks/crawl is rejected with 401
    unauth = client.post(
        "/tasks/crawl",
        json={
            "task_key": "crawl:flakyco:2026-12-07",
            "company_id": "flakyco",
            "company_name": ["FlakyCo"],
            "website": "https://boards.greenhouse.io/flakyco",
        },
    )
    assert unauth.status_code == 401

    # Enqueue via API -> fails 3 times returning HTTP 503 (triggering Cloud Tasks retries)
    client.post("/schedule/trigger-crawl", json={"schedule_date": "2026-12-07"})
    assert _dispatch_next_cloud_task(client, dispatcher, "crawl").status_code == 503
    assert _dispatch_next_cloud_task(client, dispatcher, "crawl").status_code == 503
    assert _dispatch_next_cloud_task(client, dispatcher, "crawl").status_code == 503

    # After 3 attempts -> exhausted in Cloud Tasks & recorded in dead-letter audit
    assert len(dispatcher.dead_letter["crawl"]) == 1
    dlq = client.get("/queues/dead-letter").json()
    assert len(dlq["crawl_failed"]) == 1
    failed_id = dlq["crawl_failed"][0]["id"]

    # Manual requeue pushes a fresh Cloud Task and succeeds on next dispatch
    req_res = client.post(f"/queues/requeue/crawl/{failed_id}")
    assert req_res.status_code == 200 and req_res.json()["requeued"] is True
    assert _dispatch_next_cloud_task(client, dispatcher, "crawl").status_code == 200
    assert len(job_repo.list_jobs(company_id="flakyco")) == 1


def test_slow_crawl_and_duplicate_delivery_safety_over_cloud_tasks(env_repos) -> None:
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
    provider = MockEmailProvider()
    dispatcher = InMemoryCloudTasksDispatcher()
    app = create_app(
        job_config=job_repo.config,
        user_config=user_repo.config,
        sub_config=sub_repo.config,
        queue_config=queue_repo.config,
        cloud_tasks_config=CloudTasksConfig(project_id="test", auth_token=TEST_TOKEN),
        dispatcher=dispatcher,
        crawler_service=CrawlerService(repository=job_repo, fetcher=fetcher),
        email_provider=provider,
        start_background_loops=False,
    )
    client = TestClient(app)

    # 1. Enqueue both crawls; only fastco finishes before 10 a.m. digest
    client.post("/schedule/trigger-crawl", json={"schedule_date": "2026-12-07"})
    assert _dispatch_next_cloud_task(client, dispatcher, "crawl").status_code == 200

    # 2. 10 a.m. digest runs independently while slowco is still pending -> sends fastco now!
    client.post("/schedule/trigger-digest", json={"digest_key": "2026-12-07"})
    d1_res = _dispatch_next_cloud_task(client, dispatcher, "notification")
    assert d1_res.status_code == 200 and d1_res.json()["delivery_status"] == "sent"
    assert len(provider.sent) == 1
    allan_user = user_repo.get_user("usr_allan")
    assert allan_user is not None and isinstance(allan_user["last_notified_at"], int)
    assert "Fast Backend Role" in provider.sent[0].text_body
    assert "Slow Late-Crawled Role" not in provider.sent[0].text_body

    # 3. Simulate duplicate Cloud Tasks delivery of the SAME digest after worker restart -> NEVER resends!
    dup_delivery = client.post(
        "/tasks/notification",
        json={
            "task_key": "notify:usr_allan:2026-12-07",
            "user_id": "usr_allan",
            "digest_key": "2026-12-07",
        },
        headers={"X-CloudTasks-Token": TEST_TOKEN, "X-CloudTasks-TaskRetryCount": "1"},
    )
    assert dup_delivery.status_code == 200
    assert dup_delivery.json()["delivery_status"] == "skipped_already_sent"
    assert len(provider.sent) == 1

    # 4. Slow crawl finishes later -> next digest automatically delivers slowco without duplicating fastco!
    assert _dispatch_next_cloud_task(client, dispatcher, "crawl").status_code == 200
    client.post("/schedule/trigger-digest", json={"digest_key": "2026-12-08"})
    d2_res = _dispatch_next_cloud_task(client, dispatcher, "notification")
    assert d2_res.status_code == 200 and d2_res.json()["delivery_status"] == "sent"
    assert len(provider.sent) == 2
    assert "Slow Late-Crawled Role" in provider.sent[1].text_body
    assert "Fast Backend Role" not in provider.sent[1].text_body


def test_cloud_tasks_auth_rejection_forced_crawl_retry_and_duplicate_skip(env_repos) -> None:
    job_repo, user_repo, sub_repo, queue_repo = env_repos
    sub_repo.upsert_company(
        company_id="retryco", name="RetryCo", career_url="https://boards.greenhouse.io/retryco"
    )
    user_repo.upsert_user(user_id="usr_r1", email="r1@example.com")
    sub_repo.subscribe(user_id="usr_r1", company_id="retryco", include_existing_jobs=True)

    discover_calls = 0

    class CountingRetryFetcher:
        def discover(self, website: str, max_jobs: int | None = None) -> DiscoveryResult:
            nonlocal discover_calls
            discover_calls += 1
            if discover_calls == 1:
                raise RuntimeError("Transient 503 upstream error on attempt 0")
            return DiscoveryResult(
                strategy_used="structured_api:greenhouse",
                candidates=[_gh_candidate("retryco", 701, "Distributed Systems Engineer")],
                is_complete=True,
            )

    ct_cfg = CloudTasksConfig(
        project_id="test",
        auth_token=TEST_TOKEN,
        crawl_dispatch_deadline_seconds=300,
        notification_dispatch_deadline_seconds=120,
    )
    assert ct_cfg.dispatch_deadline_seconds("crawl") == 300
    assert ct_cfg.dispatch_deadline_seconds("notification") == 120

    dispatcher = InMemoryCloudTasksDispatcher(max_attempts=4)
    app = create_app(
        job_config=job_repo.config,
        user_config=user_repo.config,
        sub_config=sub_repo.config,
        queue_config=queue_repo.config,
        scheduler_config=SchedulerConfig(max_attempts=4),
        cloud_tasks_config=ct_cfg,
        dispatcher=dispatcher,
        crawler_service=CrawlerService(repository=job_repo, fetcher=CountingRetryFetcher()),
        email_provider=MockEmailProvider(),
        start_background_loops=False,
    )
    client = TestClient(app)

    # Unauthorized requests to BOTH crawl and notification endpoints are rejected (401)
    assert (
        client.post(
            "/tasks/crawl",
            json={
                "task_key": "crawl:retryco:2026-12-14",
                "company_id": "retryco",
                "company_name": ["RetryCo"],
                "website": "https://boards.greenhouse.io/retryco",
            },
            headers={"X-CloudTasks-Token": "wrong-token"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/tasks/notification",
            json={
                "task_key": "notify:usr_r1:2026-12-14",
                "user_id": "usr_r1",
                "digest_key": "2026-12-14",
            },
        ).status_code
        == 401
    )

    # Enqueue crawl task: attempt 0 fails (503) -> Cloud Tasks retries -> attempt 1 succeeds (200)
    client.post("/schedule/trigger-crawl", json={"schedule_date": "2026-12-14"})
    first_try = _dispatch_next_cloud_task(client, dispatcher, "crawl")
    assert first_try.status_code == 503

    second_try = _dispatch_next_cloud_task(client, dispatcher, "crawl")
    assert second_try.status_code == 200
    body = second_try.json()
    assert body["status"] == "completed"
    assert body["deduplicated"] is False
    assert body["retry_count"] == 1
    assert body["execution_duration_ms"] >= 0
    assert len(job_repo.list_jobs(company_id="retryco")) == 1
    assert discover_calls == 2

    # Redelivering the exact same already-completed task_key skips without duplicating side effects
    dup_crawl = client.post(
        "/tasks/crawl",
        json={
            "task_key": "crawl:retryco:2026-12-14",
            "company_id": "retryco",
            "company_name": ["RetryCo"],
            "website": "https://boards.greenhouse.io/retryco",
        },
        headers={"X-CloudTasks-Token": TEST_TOKEN, "X-CloudTasks-TaskRetryCount": "2"},
    )
    assert dup_crawl.status_code == 200
    assert dup_crawl.json()["status"] == "skipped_already_completed"
    assert dup_crawl.json()["deduplicated"] is True
    assert discover_calls == 2
    assert len(job_repo.list_jobs(company_id="retryco")) == 1
