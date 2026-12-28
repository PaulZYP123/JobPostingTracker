"""Verification tests for V2 Roadmap Step 5: GCP Cloud Tasks Queues & Scheduling against MySQL."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from databases.jobs.repository import JobRepository, MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.extractors import CareerSiteFetcher, DiscoveryResult, RawJobCandidate
from services.crawler.tests.legacy_service import LegacyCrawlerService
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


def _gh_candidate(company_slug: str, job_id: int, title: str, published="2026-12-01T00:00:00Z") -> RawJobCandidate:
    payload = {
        "id": job_id,
        "title": title,
        "absolute_url": f"https://boards.greenhouse.io/{company_slug}/jobs/{job_id}",
        "location": {"name": "Remote"},
        "departments": [{"name": "Engineering"}],
        "first_published": published,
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


def test_daily_crawl_and_independent_odd_hour_digests(env_repos) -> None:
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
        ),
    )

    assert not scheduler.tick(now=datetime(2026, 12, 7, 8, 59, tzinfo=tz))["crawl_triggered"]

    r1 = scheduler.tick(now=datetime(2026, 12, 7, 9, 0, tzinfo=tz))
    assert r1["crawl_triggered"] and r1["crawl_enqueued"] == 1
    assert r1["digest_triggered"] and r1["digest_enqueued"] == 2
    assert isinstance(r1["unix_time"], int)
    assert r1["unix_time"] == int(datetime(2026, 12, 7, 9, 0, tzinfo=tz).timestamp())

    # Repeated tick at 09:05 does NOT double-enqueue
    r2 = scheduler.tick(now=datetime(2026, 12, 7, 9, 5, tzinfo=tz))
    assert not r2["crawl_triggered"] and not r2["digest_triggered"]

    # 10:00 NY is an even hour. The next digest is due at 11:00.
    r3 = scheduler.tick(now=datetime(2026, 12, 7, 10, 0, tzinfo=tz))
    assert not r3["digest_triggered"]
    assert not scheduler.tick(now=datetime(2026, 12, 7, 10, 15, tzinfo=tz))["digest_triggered"]

    again = scheduler.tick(now=datetime(2026, 12, 7, 11, 0, tzinfo=tz))
    assert again["digest_enqueued"] == 2 and not again["crawl_triggered"]
    assert len(dispatcher.list_pending_tasks("crawl")) == 1
    assert len(dispatcher.list_pending_tasks("notification")) == 4
    triggers = queue_repo.list_triggers(limit=10)
    assert len(triggers) == 3
    assert all(isinstance(t["triggered_at"], int) for t in triggers)


def test_digest_scheduling_paginates_active_users(env_repos) -> None:
    _, user_repo, sub_repo, queue_repo = env_repos
    active_ids = {f"usr_{index:03d}" for index in range(102)}
    sub_repo.upsert_company(company_id="acme", name="Acme", career_url="https://example.org/jobs")
    for user_id in sorted(active_ids):
        user_repo.upsert_user(user_id=user_id, email=f"{user_id}@example.com")
    with sub_repo._connect() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO subscriptions (id, user_id, company_id, target_jobs, subscribed_at, updated_at)
            VALUES (%s, %s, 'acme', '[]', 1, 1)
            """,
            [(uid, uid) for uid in active_ids],
        )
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
        ),
    )

    r0 = scheduler.tick(now=datetime(2026, 12, 7, 18, 54, tzinfo=tz))
    assert not r0["crawl_triggered"] and not r0["digest_triggered"]

    r1 = scheduler.tick(now=datetime(2026, 12, 7, 18, 55, tzinfo=tz))
    assert r1["crawl_triggered"] and r1["crawl_enqueued"] == 1
    assert not r1["digest_triggered"]

    r2 = scheduler.tick(now=datetime(2026, 12, 7, 18, 59, tzinfo=tz))
    assert not r2["crawl_triggered"] and not r2["digest_triggered"]

    r3 = scheduler.tick(now=datetime(2026, 12, 7, 18, 59, 30, tzinfo=tz))
    assert not r3["crawl_triggered"] and not r3["digest_triggered"]

    assert scheduler.tick(now=datetime(2026, 12, 7, 19, 0, tzinfo=tz))["digest_enqueued"] == 1
    r4 = scheduler.tick(now=datetime(2026, 12, 7, 19, 55, tzinfo=tz))
    assert r4["crawl_triggered"] and r4["window_key"] == "2026-12-07-19"
    r5 = scheduler.tick(now=datetime(2026, 12, 7, 19, 59, tzinfo=tz))
    assert not r5["digest_triggered"] and r5["window_key"] == "2026-12-07-19"

    assert len(dispatcher.list_pending_tasks("crawl")) == 2
    assert len(dispatcher.list_pending_tasks("notification")) == 1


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
        crawler_service=LegacyCrawlerService(repository=job_repo, fetcher=fetcher),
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


def test_slow_crawl_and_duplicate_delivery_safety_over_cloud_tasks(env_repos, monkeypatch) -> None:
    from unittest.mock import Mock
    import time
    clock = Mock(wraps=time)
    clock.time.return_value = datetime.fromisoformat("2026-12-07T10:00:00+00:00").timestamp()
    monkeypatch.setattr("services.notification.service.time", clock)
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
                    candidates=[_gh_candidate("slowco", 602, "Slow Late-Crawled Role", "2026-12-07T12:00:00Z")],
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
        crawler_service=LegacyCrawlerService(repository=job_repo, fetcher=fetcher),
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

    clock.time.return_value += 86400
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
        crawler_service=LegacyCrawlerService(repository=job_repo, fetcher=CountingRetryFetcher()),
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


def test_scheduled_crawl_reads_active_career_sites_without_subscriptions(env_repos):
    job_repo, user_repo, sub_repo, queue_repo = env_repos
    url = "https://acme.wd5.myworkdayjobs.com/en-US/External"
    sub_repo.upsert_company(company_id="acme", name="Acme Group", career_url=url)
    sub_repo.upsert_company(company_id="idle", name="Idle", career_url=url)
    sub_repo.update_company("idle", is_active=False)
    assert sub_repo.list_companies_to_crawl() == []

    def handle(request):
        assert request.method == "POST"
        assert request.url.path == "/wday/cxs/acme/External/jobs"
        fixture = REPO_ROOT / "services/crawler/tests/fixtures/workday/single.json"
        return httpx.Response(200, content=fixture.read_bytes())

    dispatcher = InMemoryCloudTasksDispatcher()
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        app = create_app(
            job_config=job_repo.config,
            user_config=user_repo.config,
            sub_config=sub_repo.config,
            queue_config=queue_repo.config,
            cloud_tasks_config=CloudTasksConfig(project_id="test", auth_token=TEST_TOKEN),
            dispatcher=dispatcher,
            crawler_service=LegacyCrawlerService(job_repo, CareerSiteFetcher(http)),
            email_provider=MockEmailProvider(),
            start_background_loops=False,
        )
        client = TestClient(app)
        for date, expected_created in [("2026-12-07", 1), ("2026-12-08", 0)]:
            plan = client.post("/schedule/trigger-crawl", json={"schedule_date": date}).json()
            assert plan["companies_considered"] == plan["enqueued_new"] == 1
            result = _dispatch_next_cloud_task(client, dispatcher, "crawl").json()
            assert result["crawl_status"] == "completed"
            assert result["created_count"] == expected_created
    job, = job_repo.list_jobs(company_id="acme")
    assert job["company_name"] == ["Acme Group"]
    assert job["extraction_method"] == "structured_api:workday"


def test_odd_hour_groups_active_preferences_and_survives_restart(env_repos):
    _, users, subs, queue = env_repos
    for uid in ("alice", "bob", "charlie"):
        users.upsert_user(user_id=uid, email=f"{uid}@example.org")
    for company in ("alpha", "beta", "inactive"):
        subs.upsert_company(company_id=company, name=company, career_url="https://example.org/jobs")
    subs.subscribe(user_id="alice", company_id="alpha", target_jobs=["Analyst"])
    subs.subscribe(user_id="alice", company_id="beta", target_locations=["London"])
    subs.subscribe(user_id="bob", company_id="inactive")
    subs.update_company("inactive", is_active=False)
    subs.subscribe(user_id="charlie", company_id="alpha")
    subs.unsubscribe(user_id="charlie", company_id="alpha")

    def scheduler():
        return SchedulerService(
            queue_repo=queue, user_repo=users, sub_repo=subs, dispatcher=InMemoryCloudTasksDispatcher(),
            config=SchedulerConfig(timezone_name="America/New_York", crawl_hour=8),
        )

    # Both UTC times map to the same local 01:00 when the clocks fall back.
    first = scheduler()
    utc = ZoneInfo("UTC")
    assert not first.tick(datetime(2026, 11, 1, 4, tzinfo=utc))["digest_triggered"]
    slot = first.tick(datetime(2026, 11, 1, 5, tzinfo=utc))
    assert slot["digest_enqueued"] == 1
    task, = first.dispatcher.list_pending_tasks("notification")
    assert task["payload"]["user_id"] == "alice"
    assert task["payload"]["digest_key"] == "2026-11-01-01"
    restarted = scheduler()
    assert not restarted.tick(datetime(2026, 11, 1, 6, tzinfo=utc))["digest_triggered"]
    assert restarted.tick(datetime(2026, 11, 1, 8, tzinfo=utc))["digest_enqueued"] == 1


def test_v5_even_odd_schedule_across_midnight_and_restart_dedup(env_repos) -> None:
    _, user_repo, sub_repo, queue_repo = env_repos
    user_repo.upsert_user(user_id="usr_1", email="u1@example.com")
    # Include both a subscribed career site and an unsubscribed active career site
    sub_repo.upsert_company(
        company_id="google", name="Google", career_url="https://boards.greenhouse.io/google"
    )
    sub_repo.upsert_company(
        company_id="stripe", name="Stripe", career_url="https://boards.greenhouse.io/stripe"
    )
    sub_repo.upsert_company(
        company_id="archived", name="Archived", career_url="https://boards.greenhouse.io/archived"
    )
    sub_repo.update_company("archived", is_active=False)
    sub_repo.subscribe(user_id="usr_1", company_id="google")

    tz = ZoneInfo("America/New_York")
    dispatcher = InMemoryCloudTasksDispatcher()

    def make_scheduler() -> SchedulerService:
        return SchedulerService(
            queue_repo=queue_repo,
            sub_repo=sub_repo,
            user_repo=user_repo,
            dispatcher=dispatcher,
            config=SchedulerConfig(timezone_name="America/New_York"),
        )

    sched = make_scheduler()
    assert sched.config.mode == "even_odd"
    desc = sched.config.describe_schedule()
    assert "0 0-22/2 * * *" in desc["crawl"]
    assert "0 1-23/2 * * *" in desc["digest"]

    # 23:00 (11 p.m., odd) -> digest ONLY
    t23 = sched.tick(now=datetime(2026, 12, 7, 23, 0, tzinfo=tz))
    assert not t23["crawl_triggered"] and t23["digest_triggered"] and t23["digest_enqueued"] == 1
    assert t23["digest_key"] == "2026-12-07-23"

    # Repeat tick + restart at 23:15 -> NO second digest batch
    assert not sched.tick(now=datetime(2026, 12, 7, 23, 15, tzinfo=tz))["digest_triggered"]
    restarted_23 = make_scheduler()
    r23 = restarted_23.tick(now=datetime(2026, 12, 7, 23, 30, tzinfo=tz))
    assert not r23["crawl_triggered"] and not r23["digest_triggered"]

    # 00:00 (midnight, even) -> crawl ONLY (2 active career sites: google + stripe)
    t00 = restarted_23.tick(now=datetime(2026, 12, 8, 0, 0, tzinfo=tz))
    assert t00["crawl_triggered"] and t00["crawl_enqueued"] == 2 and not t00["digest_triggered"]
    assert t00["window_key"] == "2026-12-08-00"

    # Repeat tick + restart at 00:20 -> NO second crawl batch
    restarted_00 = make_scheduler()
    r00 = restarted_00.tick(now=datetime(2026, 12, 8, 0, 20, tzinfo=tz))
    assert not r00["crawl_triggered"] and not r00["digest_triggered"]

    # 01:00 (1 a.m., odd) -> digest ONLY
    t01 = restarted_00.tick(now=datetime(2026, 12, 8, 1, 0, tzinfo=tz))
    assert not t01["crawl_triggered"] and t01["digest_triggered"] and t01["digest_enqueued"] == 1
    assert t01["digest_key"] == "2026-12-08-01"

    # 02:00 (2 a.m., even) -> crawl ONLY
    t02 = restarted_00.tick(now=datetime(2026, 12, 8, 2, 0, tzinfo=tz))
    assert t02["crawl_triggered"] and t02["crawl_enqueued"] == 2 and not t02["digest_triggered"]
    assert t02["window_key"] == "2026-12-08-02"

    assert len(dispatcher.list_pending_tasks("crawl")) == 4
    assert len(dispatcher.list_pending_tasks("notification")) == 2


def test_v5_even_odd_schedule_across_dst_spring_forward_and_fall_back(env_repos) -> None:
    _, user_repo, sub_repo, queue_repo = env_repos
    user_repo.upsert_user(user_id="usr_dst", email="dst@example.com")
    sub_repo.upsert_company(
        company_id="acme", name="Acme", career_url="https://boards.greenhouse.io/acme"
    )
    sub_repo.subscribe(user_id="usr_dst", company_id="acme")

    utc = ZoneInfo("UTC")
    dispatcher = InMemoryCloudTasksDispatcher()

    def make_scheduler() -> SchedulerService:
        return SchedulerService(
            queue_repo=queue_repo,
            sub_repo=sub_repo,
            user_repo=user_repo,
            dispatcher=dispatcher,
            config=SchedulerConfig(mode="even_odd", timezone_name="America/New_York"),
        )

    sched = make_scheduler()

    # Spring-forward (2026-03-08 America/New_York: 01:59 EST -> 03:00 EDT; 02:00 does not exist)
    s0 = sched.tick(now=datetime(2026, 3, 8, 5, 0, tzinfo=utc))  # 00:00 EST (even) -> crawl
    assert s0["crawl_triggered"] and not s0["digest_triggered"] and s0["window_key"] == "2026-03-08-00"

    s1 = sched.tick(now=datetime(2026, 3, 8, 6, 0, tzinfo=utc))  # 01:00 EST (odd) -> digest
    assert not s1["crawl_triggered"] and s1["digest_triggered"] and s1["digest_key"] == "2026-03-08-01"

    s3 = sched.tick(now=datetime(2026, 3, 8, 7, 0, tzinfo=utc))  # 03:00 EDT (odd) -> digest
    assert not s3["crawl_triggered"] and s3["digest_triggered"] and s3["digest_key"] == "2026-03-08-03"

    s4 = sched.tick(now=datetime(2026, 3, 8, 8, 0, tzinfo=utc))  # 04:00 EDT (even) -> crawl
    assert s4["crawl_triggered"] and not s4["digest_triggered"] and s4["window_key"] == "2026-03-08-04"

    # Fall-back (2026-11-01 America/New_York: 01:00 occurs twice: 05:00 UTC EDT & 06:00 UTC EST)
    f0 = sched.tick(now=datetime(2026, 11, 1, 4, 0, tzinfo=utc))  # 00:00 EDT (even) -> crawl
    assert f0["crawl_triggered"] and not f0["digest_triggered"] and f0["window_key"] == "2026-11-01-00"

    f1_edt = sched.tick(now=datetime(2026, 11, 1, 5, 0, tzinfo=utc))  # 01:00 EDT (odd) -> digest
    assert not f1_edt["crawl_triggered"] and f1_edt["digest_triggered"] and f1_edt["digest_key"] == "2026-11-01-01"

    # Second 01:00 (EST) after a scheduler restart must NOT double-enqueue the 2026-11-01-01 slot
    restarted = make_scheduler()
    f1_est = restarted.tick(now=datetime(2026, 11, 1, 6, 0, tzinfo=utc))
    assert not f1_est["crawl_triggered"] and not f1_est["digest_triggered"]

    f2 = restarted.tick(now=datetime(2026, 11, 1, 7, 0, tzinfo=utc))  # 02:00 EST (even) -> crawl
    assert f2["crawl_triggered"] and not f2["digest_triggered"] and f2["window_key"] == "2026-11-01-02"
