"""Automated tests for V6 Task 11: Cloud Scheduler, Cloud Tasks OIDC, and Cloud Run workers."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from databases.db import DatabaseConfig, db_connection
from databases.jobs.repository import JobRepository
from databases.jobs.workflow import CrawlWorkflow
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.models import CrawlRequest
from services.crawler.pagination import InMemoryPaginationCheckpointStore
from services.crawler.service import CrawlerService
from services.notification.providers import (
    EmailDeliveryError,
    OutboundEmail,
    SendResult,
    UncertainDeliveryError,
)
# Avoid opening the configured application database during test collection.
with pytest.MonkeyPatch.context() as _env:
    _env.setenv("SCHEMA_MANAGED", "1")
    from services.scheduler.app import create_app
from services.scheduler.cloud_tasks_client import (
    CloudTasksConfig,
    CloudTasksDispatcher,
    InMemoryCloudTasksDispatcher,
)
from services.scheduler.oidc_auth import OIDCAuthError
from services.scheduler.queue_repository import QueueRepository
from services.scheduler.scheduler import SchedulerConfig, SchedulerService, compare_dispatch_targets
from services.site_access import PublicTransport


REPO_ROOT = Path(__file__).resolve().parents[4]
CLOUDRUN_DIR = REPO_ROOT / "backend" / "services" / "scheduler" / "cloudrun"

SCHED_SA = "v6-stg-sched-invoker@test-proj.iam.gserviceaccount.com"
CRAWL_SA = "v6-stg-crawl-invoker@test-proj.iam.gserviceaccount.com"
BROWSER_SA = "v6-stg-browser-invoker@test-proj.iam.gserviceaccount.com"
NOTIFY_SA = "v6-stg-notify-invoker@test-proj.iam.gserviceaccount.com"

DISPATCHER_URL = "https://v6-stg-dispatcher.run.app"
CRAWL_HTTP_URL = "https://v6-stg-crawl-http.run.app"
CRAWL_BROWSER_URL = "https://v6-stg-crawl-browser.run.app"
NOTIFY_URL = "https://v6-stg-notification.run.app"

SITE_STATIC = "https://example.org/jobs"
SITE_JS = "https://spa.example.org/jobs"
HTML_STATIC_CARD = (
    '<article class="job" data-id="101"><b>Backend Engineer</b>'
    '<a href="/jobs/101">Apply</a><span class="loc">Toronto</span>'
    '<span class="emp">Full-time</span></article>'
)
HTML_STATIC_RULE = {
    "type": "html_list",
    "allowed_hosts": ["example.org"],
    "max_pages": 5,
    "selector": ".job",
    "fields": {
        "title": "b",
        "url": "a@href",
        "id": "@data-id",
        "location": ".loc",
        "employment_type": ".emp",
    },
}
HTML_JS_RULE = {
    "type": "html_list",
    "allowed_hosts": ["spa.example.org"],
    "max_pages": 2,
    "selector": ".job",
    "render": True,
    "fields": {
        "title": "b",
        "url": "a@href",
        "id": "@data-id",
    },
}
API_PAGINATED_RULE = {
    "type": "json_api",
    "allowed_hosts": ["example.org"],
    "max_pages": 10,
    "items": "jobs",
    "total": "total",
    "fields": {"id": "id", "title": "title", "url": "url", "location": "location"},
    "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1, "location": "query"},
}


class StubOIDCVerifier:
    """Deterministic Bearer OIDC token verifier for tests (checks exact audience and email)."""

    def __init__(self, expected_audience: str, expected_service_account: str) -> None:
        self.expected_audience = expected_audience
        self.expected_service_account = expected_service_account

    @staticmethod
    def make_header(service_account: str, audience: str) -> dict[str, str]:
        token = json.dumps({"email": service_account, "aud": audience, "iss": "https://accounts.google.com"})
        return {"Authorization": f"Bearer {token}"}

    def verify_bearer_token(self, auth_header: str | None) -> dict[str, Any]:
        if not auth_header or not auth_header.startswith("Bearer "):
            raise OIDCAuthError("Missing Bearer OIDC token")
        raw = auth_header.split(" ", 1)[1].strip()
        try:
            claims = json.loads(raw)
        except Exception as exc:
            raise OIDCAuthError("Malformed OIDC token") from exc
        if claims.get("aud") != self.expected_audience:
            raise OIDCAuthError("OIDC audience mismatch")
        if claims.get("email") != self.expected_service_account:
            raise OIDCAuthError("OIDC service account mismatch")
        return claims


class StubEmailProvider:
    name = "stub_resend"

    def __init__(self, *, fail_times: int = 0, ambiguous: bool = False) -> None:
        self.fail_times = fail_times
        self.ambiguous = ambiguous
        self.sent: list[OutboundEmail] = []

    def send(self, message: OutboundEmail) -> SendResult:
        if self.ambiguous:
            raise UncertainDeliveryError("Provider timed out after sending request")
        if self.fail_times > 0:
            self.fail_times -= 1
            raise EmailDeliveryError("Transient 503 from email provider")
        self.sent.append(message)
        return SendResult(provider_name=self.name, provider_message_id=f"msg-{len(self.sent)}")


@pytest.fixture
def pg_env(cluster, monkeypatch):
    """Isolated PostgreSQL repos for jobs, users, subscriptions, and queues."""
    for key in ("PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("services.site_access.sleep", lambda _s: None)
    monkeypatch.setattr(
        "services.site_access.getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    cfg = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    jobs = JobRepository(config=cfg)
    users = UserRepository(config=cfg)
    subs = SubscriptionRepository(config=cfg)
    queues = QueueRepository(config=cfg)
    for repo in (jobs, users, subs, queues):
        repo.reset_tables()
    wf = CrawlWorkflow(cfg)
    checkpoints = InMemoryPaginationCheckpointStore()
    wire = Mock()
    monkeypatch.setattr(PublicTransport, "handle_request", wire)
    return {
        "config": cfg,
        "jobs": jobs,
        "users": users,
        "subs": subs,
        "queues": queues,
        "wf": wf,
        "checkpoints": checkpoints,
        "wire": wire,
    }


def _ct_config() -> CloudTasksConfig:
    return CloudTasksConfig(
        project_id="test-proj",
        location="us-central1",
        crawl_queue="v6-staging-crawl",
        browser_crawl_queue="v6-staging-crawl-browser",
        notification_queue="v6-staging-notification",
        crawl_target_url=f"{CRAWL_HTTP_URL}/tasks/crawl",
        crawl_browser_target_url=f"{CRAWL_BROWSER_URL}/tasks/crawl",
        notification_target_url=f"{NOTIFY_URL}/tasks/notification",
        crawl_oidc_service_account=CRAWL_SA,
        crawl_oidc_audience=CRAWL_HTTP_URL,
        crawl_browser_oidc_service_account=BROWSER_SA,
        crawl_browser_oidc_audience=CRAWL_BROWSER_URL,
        notification_oidc_service_account=NOTIFY_SA,
        notification_oidc_audience=NOTIFY_URL,
        auth_mode="oidc",
        auth_token="legacy-retired-token",
    )


def _seed_active_job(config: DatabaseConfig, company_id: str, url: str, title: str, posted_at: int) -> None:
    with db_connection(config) as conn:
        conn.execute(
            """INSERT INTO jobs (
                company_id, company_name, target_job, unique_key, source_job_id,
                canonical_url, title, location, locations, employment_type,
                details_json, content_hash, extraction_method,
                is_active, posted_at, first_seen_at, last_seen_at, content_updated_at
            ) VALUES (%s,%s,'[]',%s,%s,%s,%s,'Toronto',ARRAY['Toronto'],'Full-time',
                      '{}',repeat('a',64),'blueprint:html_list',TRUE,%s,%s,%s,%s)""",
            (
                company_id,
                json.dumps([company_id.title()]),
                f"url:{url}",
                url.rsplit("/", 1)[-1],
                url,
                title,
                posted_at,
                posted_at,
                posted_at,
                posted_at,
            ),
        )


# ---------------------------------------------------------------------------
# 1. Cloud Scheduler even-hour crawls, odd-hour digests, DST, duplicate slots,
#    persist-before-dispatch resumption, and pending-work recovery sweep
# ---------------------------------------------------------------------------


def test_cloud_scheduler_dst_duplicate_dispatches_and_resumable_slots(pg_env):
    cfg = pg_env["config"]
    subs = pg_env["subs"]
    users = pg_env["users"]
    queues = pg_env["queues"]
    wf = pg_env["wf"]

    for cid in ("co_a", "co_b", "co_c", "co_d", "co_e"):
        subs.upsert_company(company_id=cid, name=f"Company {cid}", career_url=f"https://example.org/{cid}")
    users.upsert_user(user_id="u_on", email="on@example.test")
    users.upsert_user(user_id="u_off", email="off@example.test")
    users.update_user("u_off", notification_turned_on=False)
    subs.subscribe(user_id="u_on", company_id="co_a")
    subs.subscribe(user_id="u_off", company_id="co_a")

    base_dispatcher = InMemoryCloudTasksDispatcher(max_attempts=4)
    fail_on_third = {"count": 0, "armed": False}

    class FlakyOnceDispatcher:
        backend_name = base_dispatcher.backend_name

        def enqueue(self, queue, *, task_key, payload):
            if fail_on_third["armed"]:
                fail_on_third["count"] += 1
                if fail_on_third["count"] == 3:
                    fail_on_third["armed"] = False
                    raise RuntimeError("Transient Cloud Tasks 503 during paged dispatch")
            return base_dispatcher.enqueue(queue, task_key=task_key, payload=payload)

        def list_pending_tasks(self, queue, *, limit=50):
            return base_dispatcher.list_pending_tasks(queue, limit=limit)

        def describe_queue(self, queue):
            return base_dispatcher.describe_queue(queue)

    app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        scheduler_config=SchedulerConfig(mode="even_odd", timezone_name="America/New_York", dispatch_page_size=2),
        cloud_tasks_config=_ct_config(),
        dispatcher=FlakyOnceDispatcher(),
        service_role="dispatcher",
        scheduler_oidc_verifier=StubOIDCVerifier(DISPATCHER_URL, SCHED_SA),
    )
    client = TestClient(app)

    # Dispatcher role disables VM polling loop and does not expose worker endpoints
    health = client.get("/health").json()
    assert health["service_role"] == "dispatcher"
    assert health["background_scheduler_enabled"] is False
    assert client.post("/tasks/crawl", json={}).status_code == 404
    assert client.post("/tasks/notification", json={}).status_code == 404

    # Unauthenticated and wrong-identity scheduler calls are rejected
    assert client.post("/scheduler/dispatch/crawl").status_code == 401
    wrong_headers = StubOIDCVerifier.make_header(CRAWL_SA, DISPATCHER_URL)
    assert client.post("/scheduler/dispatch/crawl", headers=wrong_headers).status_code == 401
    sched_headers = StubOIDCVerifier.make_header(SCHED_SA, DISPATCHER_URL)

    # DST Spring-Forward in America/New_York (2026-03-08: 01:59 EST -> 03:00 EDT; 02:00 does not exist)
    r_s0 = client.post(
        "/scheduler/dispatch/crawl",
        headers={**sched_headers, "X-CloudScheduler-ScheduleTime": "2026-03-08T05:00:00Z"},
    )
    assert r_s0.status_code == 200
    assert r_s0.json()["slot_key"] == "2026-03-08-00"
    assert r_s0.json()["enqueued_new"] == 5
    assert r_s0.json()["cold_start"] is True

    r_s1 = client.post(
        "/scheduler/dispatch/digest",
        headers={**sched_headers, "X-CloudScheduler-ScheduleTime": "2026-03-08T06:00:00Z"},
    )
    assert r_s1.status_code == 200
    assert r_s1.json()["slot_key"] == "2026-03-08-01"
    assert r_s1.json()["enqueued_new"] == 1
    assert r_s1.json()["cold_start"] is False

    r_s3 = client.post(
        "/scheduler/dispatch/digest",
        headers={**sched_headers, "X-CloudScheduler-ScheduleTime": "2026-03-08T07:00:00Z"},
    )
    assert r_s3.status_code == 200
    assert r_s3.json()["slot_key"] == "2026-03-08-03"
    assert r_s3.json()["enqueued_new"] == 1

    # DST Fall-Back in America/New_York (2026-11-01: 01:00 occurs twice: 05:00Z EDT and 06:00Z EST)
    r_fb1 = client.post(
        "/scheduler/dispatch/digest",
        headers={**sched_headers, "X-CloudScheduler-ScheduleTime": "2026-11-01T05:00:00Z"},
    )
    assert r_fb1.status_code == 200
    assert r_fb1.json()["slot_key"] == "2026-11-01-01"
    assert r_fb1.json()["enqueued_new"] == 1
    assert r_fb1.json()["deduplicated"] is False

    # Second local 01:00 (EST, 06:00Z) maps to the SAME slot -> zero duplicate dispatches!
    r_fb2 = client.post(
        "/scheduler/dispatch/digest",
        headers={**sched_headers, "X-CloudScheduler-ScheduleTime": "2026-11-01T06:00:00Z"},
    )
    assert r_fb2.status_code == 200
    assert r_fb2.json()["slot_key"] == "2026-11-01-01"
    assert r_fb2.json()["deduplicated"] is True
    assert r_fb2.json()["enqueued_new"] == 0

    # Persist-slot-before-dispatch & mid-dispatch failure resumption:
    # Arm transient failure on the 3rd company of slot 2026-11-01-00
    fail_on_third["armed"] = True
    r_fail = client.post(
        "/scheduler/dispatch/crawl",
        headers={**sched_headers, "X-CloudScheduler-ScheduleTime": "2026-11-01T04:00:00Z"},
    )
    assert r_fail.status_code == 503
    slot_row = queues.get_trigger("crawl:2026-11-01-00")
    assert slot_row is not None
    assert slot_row["status"] == "in_progress"
    assert slot_row["last_cursor"] == "co_b"

    # Delayed Cloud Scheduler retry carrying the original X-CloudScheduler-ScheduleTime resumes co_c..co_e only
    r_resume = client.post(
        "/scheduler/dispatch/crawl",
        headers={**sched_headers, "X-CloudScheduler-ScheduleTime": "2026-11-01T04:00:00Z"},
    )
    assert r_resume.status_code == 200
    assert r_resume.json()["slot_key"] == "2026-11-01-00"
    assert r_resume.json()["enqueued_new"] == 3
    assert r_resume.json()["deduplicated"] is False
    assert queues.get_trigger("crawl:2026-11-01-00")["status"] == "completed"

    # Third duplicate dispatch of the completed slot is a clean no-op
    r_dup = client.post(
        "/scheduler/dispatch/crawl",
        headers={**sched_headers, "X-CloudScheduler-ScheduleTime": "2026-11-01T04:00:00Z"},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["deduplicated"] is True
    assert r_dup.json()["enqueued_new"] == 0

    # Pending-work recovery sweep submits unsent continuation + browser handoff + pending site metadata
    wf.save_blueprint("co_a", 1, HTML_STATIC_RULE, active=True)
    tok_cont = wf.claim("co_a", "run-unsent-cont", 1, ttl=300, company_name="Company co_a", career_url="https://example.org/co_a")
    assert tok_cont is not None
    assert wf.advance(
        tok_cont,
        0,
        None,
        [],
        next_request={
            "method": "GET",
            "url": "https://example.org/co_a?page=2",
            "execution": {"company_name": ["Company co_a"], "reconcile": True, "discover_blueprint": True},
        },
    )

    wf.save_blueprint("co_b", 1, {**HTML_JS_RULE, "allowed_hosts": ["example.org"]}, active=True)
    tok_br = wf.claim("co_b", "run-unsent-browser", 1, ttl=300, company_name="Company co_b", career_url="https://example.org/co_b")
    assert tok_br is not None
    assert wf.handoff_to_browser(
        tok_br,
        0,
        None,
        {
            "target_queue": "crawl_browser",
            "execution": {"company_name": ["Company co_b"], "reconcile": True, "discover_blueprint": True},
        },
    )

    # Seed an unsent pending_site_metadata row
    with db_connection(cfg) as conn:
        conn.execute(
            """INSERT INTO crawl_runs (id, company_id, company_name, career_url, status,
                   verification_status, discovered_count, started_at, finished_at, reconciled_at)
               VALUES ('run-meta-pending', 'co_c', '["Company co_c"]', 'https://example.org/co_c',
                       'completed', 'COMPLETE', 7, 1700000000, 1700000010, 1700000010)"""
        )
        conn.execute("INSERT INTO pending_site_metadata (run_id) VALUES ('run-meta-pending')")

    r_rec = client.post(
        "/scheduler/dispatch/recovery",
        headers={**sched_headers, "X-CloudScheduler-ScheduleTime": "2026-11-01T04:15:00Z"},
    )
    assert r_rec.status_code == 200
    body = r_rec.json()
    assert body["continuations_recovered"] == 2
    assert body["site_metadata_drained"] >= 1
    assert any(t["task_key"] == "crawl:co_a:run-unsent-cont:b1" for t in base_dispatcher.list_pending_tasks("crawl"))
    assert any(
        t["task_key"] == "crawl-browser:co_b:run-unsent-browser:b0"
        for t in base_dispatcher.list_pending_tasks("crawl_browser")
    )
    assert subs.get_company("co_c")["last_successful_job_count"] == 7


# ---------------------------------------------------------------------------
# 2. Cloud Tasks OIDC token construction, deterministic task names, bounded
#    retries, role/identity isolation, and parity with legacy VM scheduler
# ---------------------------------------------------------------------------


def test_cloud_tasks_oidc_deterministic_names_retries_and_scheduler_parity(pg_env, monkeypatch):
    from google.api_core.exceptions import AlreadyExists

    cfg = pg_env["config"]
    subs = pg_env["subs"]
    users = pg_env["users"]
    queues = pg_env["queues"]
    wf = pg_env["wf"]

    # 2a. Verify real CloudTasksDispatcher attaches OIDC tokens per queue, enforces HTTPS,
    #     omits retired X-CloudTasks-Token in oidc mode, and deduplicates via deterministic task names.
    fake_client = Mock()
    created_response = Mock(name="projects/test-proj/locations/us-central1/queues/v6-staging-crawl/tasks/x")
    created_response.name = "projects/test-proj/locations/us-central1/queues/v6-staging-crawl/tasks/crawl-co-1-2026-12-28-00"
    fake_client.queue_path.side_effect = lambda p, l, q: f"projects/{p}/locations/{l}/queues/{q}"
    fake_client.task_path.side_effect = lambda p, l, q, t: f"projects/{p}/locations/{l}/queues/{q}/tasks/{t}"
    fake_client.create_task.return_value = created_response

    ct_cfg = _ct_config()
    ct_dispatcher = CloudTasksDispatcher(config=ct_cfg, client=fake_client)

    created, info = ct_dispatcher.enqueue(
        "crawl", task_key="crawl:co_1:2026-12-28-00", payload={"company_id": "co_1"}
    )
    assert created is True
    assert info["deduplicated"] is False
    task_arg = fake_client.create_task.call_args.kwargs["task"]
    assert task_arg.name.endswith("/queues/v6-staging-crawl/tasks/crawl-co_1-2026-12-28-00")
    assert task_arg.http_request.url == f"{CRAWL_HTTP_URL}/tasks/crawl"
    assert task_arg.http_request.oidc_token.service_account_email == CRAWL_SA
    assert task_arg.http_request.oidc_token.audience == CRAWL_HTTP_URL
    assert "X-CloudTasks-Token" not in dict(task_arg.http_request.headers)

    # Browser queue uses its own OIDC service account & audience
    ct_dispatcher.enqueue(
        "crawl_browser", task_key="crawl-browser:co_js:run1:b0", payload={"company_id": "co_js"}
    )
    browser_task = fake_client.create_task.call_args.kwargs["task"]
    assert browser_task.http_request.url == f"{CRAWL_BROWSER_URL}/tasks/crawl"
    assert browser_task.http_request.oidc_token.service_account_email == BROWSER_SA
    assert browser_task.http_request.oidc_token.audience == CRAWL_BROWSER_URL

    # Duplicate deterministic task name -> AlreadyExists -> deduplicated=True
    fake_client.create_task.side_effect = AlreadyExists("already exists")
    created_dup, info_dup = ct_dispatcher.enqueue(
        "crawl", task_key="crawl:co_1:2026-12-28-00", payload={"company_id": "co_1"}
    )
    assert created_dup is False and info_dup["deduplicated"] is True

    # Non-HTTPS URL rejected when OIDC is enabled
    bad_cfg = CloudTasksConfig(
        project_id="test-proj",
        crawl_target_url="http://insecure.example/tasks/crawl",
        crawl_oidc_service_account=CRAWL_SA,
        auth_mode="oidc",
    )
    with pytest.raises(ValueError, match="HTTPS"):
        CloudTasksDispatcher(config=bad_cfg, client=fake_client).enqueue(
            "crawl", task_key="crawl:co:1", payload={}
        )

    # 2b. Role isolation, OIDC enforcement, retired shared token rejection, and bounded retries
    subs.upsert_company(company_id="flaky", name="FlakyCo", career_url=SITE_STATIC)
    wf.save_blueprint("flaky", 1, HTML_STATIC_RULE, active=True)
    users.upsert_user(user_id="usr_mail", email="mail@example.test")
    subs.subscribe(user_id="usr_mail", company_id="flaky")
    _seed_active_job(cfg, "flaky", "https://example.org/jobs/901", "Staff Engineer", int(time.time()) - 60)

    mem_disp = InMemoryCloudTasksDispatcher(max_attempts=4)
    email_provider = StubEmailProvider(fail_times=4)

    crawl_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        scheduler_config=SchedulerConfig(max_attempts=4),
        cloud_tasks_config=ct_cfg,
        dispatcher=mem_disp,
        service_role="crawl_http",
        crawl_oidc_verifier=StubOIDCVerifier(CRAWL_HTTP_URL, CRAWL_SA),
    )
    notify_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        scheduler_config=SchedulerConfig(max_attempts=4),
        cloud_tasks_config=ct_cfg,
        dispatcher=mem_disp,
        email_provider=email_provider,
        service_role="notification",
        notification_oidc_verifier=StubOIDCVerifier(NOTIFY_URL, NOTIFY_SA),
    )
    crawl_client = TestClient(crawl_app)
    notify_client = TestClient(notify_app)

    crawl_payload = {
        "task_key": "crawl:flaky:2026-12-28-00",
        "company_id": "flaky",
        "company_name": ["FlakyCo"],
        "website": SITE_STATIC,
        "run_id": "run-flaky-1",
        "reconcile": True,
    }
    notify_payload = {
        "task_key": "notify:usr_mail:2026-12-28-01",
        "user_id": "usr_mail",
        "digest_key": "2026-12-28-01",
    }

    # Anonymous, retired shared token, and wrong queue SA are all rejected (401)
    assert crawl_client.post("/tasks/crawl", json=crawl_payload).status_code == 401
    assert crawl_client.post(
        "/tasks/crawl", json=crawl_payload, headers={"X-CloudTasks-Token": "legacy-retired-token"}
    ).status_code == 401
    assert crawl_client.post(
        "/tasks/crawl", json=crawl_payload, headers=StubOIDCVerifier.make_header(NOTIFY_SA, CRAWL_HTTP_URL)
    ).status_code == 401
    assert crawl_client.post("/tasks/notification", json=notify_payload).status_code == 404
    assert notify_client.post("/tasks/crawl", json=crawl_payload).status_code == 404
    assert notify_client.post(
        "/tasks/notification",
        json=notify_payload,
        headers=StubOIDCVerifier.make_header(CRAWL_SA, NOTIFY_URL),
    ).status_code == 401

    # Bounded retries on notification worker: acknowledge the fourth failure and any later replay
    queues.enqueue_notification_task(
        user_id="usr_mail",
        digest_key="2026-12-28-01",
        digest_id="digest:usr_mail:2026-12-28-01",
        payload=notify_payload,
        max_attempts=4,
        task_key=notify_payload["task_key"],
    )
    notify_headers = StubOIDCVerifier.make_header(NOTIFY_SA, NOTIFY_URL)
    for attempt in range(5):
        res = notify_client.post(
            "/tasks/notification",
            json=notify_payload,
            headers={**notify_headers, "X-CloudTasks-TaskRetryCount": str(attempt)},
        )
        assert res.status_code == (503 if attempt < 3 else 200)
        if attempt >= 3:
            assert res.json()["retry_exhausted"] is True
    audit = queues.get_task_by_key("notification", notify_payload["task_key"])
    assert audit["status"] == "failed" and audit["attempts"] == 4

    # 2c. Parity comparison: new Cloud Scheduler dispatcher vs existing VM SchedulerService
    subs.reset_tables()
    users.reset_tables()
    queues.reset_tables()
    subs.upsert_company(company_id="active_sub", name="ActiveSub", career_url="https://example.org/a")
    subs.upsert_company(company_id="active_unsub", name="ActiveUnsub", career_url="https://example.org/b")
    subs.upsert_company(company_id="archived_co", name="ArchivedCo", career_url="https://example.org/c")
    subs.update_company("archived_co", is_active=False)

    users.upsert_user(user_id="u_eligible_1", email="e1@example.test")
    users.upsert_user(user_id="u_eligible_2", email="e2@example.test")
    users.upsert_user(user_id="u_opted_out", email="out@example.test")
    users.update_user("u_opted_out", notification_turned_on=False)
    users.upsert_user(user_id="u_inactive", email="inact@example.test")
    users.update_user("u_inactive", is_active=False)
    users.upsert_user(user_id="u_no_subs", email="nosubs@example.test")
    users.upsert_user(user_id="u_archived_only", email="arch@example.test")

    subs.subscribe(user_id="u_eligible_1", company_id="active_sub")
    subs.subscribe(user_id="u_eligible_2", company_id="active_sub")
    subs.subscribe(user_id="u_opted_out", company_id="active_sub")
    subs.subscribe(user_id="u_inactive", company_id="active_sub")
    subs.subscribe(user_id="u_archived_only", company_id="archived_co")

    legacy_disp = InMemoryCloudTasksDispatcher()
    v6_disp = InMemoryCloudTasksDispatcher()
    legacy_sched = SchedulerService(
        queue_repo=queues, sub_repo=subs, user_repo=users, dispatcher=legacy_disp, config=SchedulerConfig()
    )
    v6_sched = SchedulerService(
        queue_repo=queues,
        sub_repo=subs,
        user_repo=users,
        dispatcher=v6_disp,
        config=SchedulerConfig(dispatch_page_size=1),
        crawler_service=CrawlerService(repository=pg_env["jobs"], sub_repo=subs, dispatcher=v6_disp),
    )

    parity = compare_dispatch_targets(v6_sched, legacy_sched, slot_key="2026-12-28-00")
    assert parity["crawl_match"] is True
    assert parity["digest_match"] is True
    assert parity["v6_company_ids"] == ["active_sub", "active_unsub"]
    assert parity["v6_user_ids"] == ["u_eligible_1", "u_eligible_2"]


# ---------------------------------------------------------------------------
# 3. Crawler Worker: company lock, active jobs & metadata, site validation
#    before blueprint check, lock release (success/failure/continuation),
#    HTTP vs Chromium workers from zero, concurrency=1, and telemetry
# ---------------------------------------------------------------------------


def test_crawler_lock_validation_order_and_release_across_outcomes(pg_env, monkeypatch):
    cfg = pg_env["config"]
    jobs = pg_env["jobs"]
    subs = pg_env["subs"]
    wf = pg_env["wf"]
    wire = pg_env["wire"]
    checkpoints = pg_env["checkpoints"]
    disp = InMemoryCloudTasksDispatcher()

    subs.upsert_company(company_id="co_lock", name="LockCo", career_url=SITE_STATIC)
    wf.save_blueprint("co_lock", 1, HTML_STATIC_RULE, active=True)
    _seed_active_job(cfg, "co_lock", "https://example.org/jobs/old", "Existing Role", 1700000000)
    subs.record_crawl_metadata("co_lock", outcome="COMPLETE", observed_job_count=1, crawled_at=1700000000)

    crawler = CrawlerService(
        repository=jobs,
        sub_repo=subs,
        checkpoint_store=checkpoints,
        dispatcher=disp,
        batch_page_limit=1,
        auto_discover_blueprints=False,
        auto_reconcile=True,
    )

    # 3a. Site validation happens BEFORE checking for an active blueprint:
    #     an unsafe URL rejects immediately without calling workflow.current_rule(), preserves active jobs,
    #     flags human_review_needed, leaves blueprint fail_count=0, and releases the lock!
    current_rule_calls = 0
    orig_current_rule = CrawlWorkflow.current_rule

    def spy_current_rule(self, company_id):
        nonlocal current_rule_calls
        current_rule_calls += 1
        return orig_current_rule(self, company_id)

    monkeypatch.setattr(CrawlWorkflow, "current_rule", spy_current_rule)
    unsafe_res = crawler.crawl_company(
        CrawlRequest(company_id="co_lock", company_name=["LockCo"], website="http://127.0.0.1/secret"),
        scheduled=True,
    )
    assert unsafe_res.status == "failed" and unsafe_res.needs_human_review is True
    assert current_rule_calls == 0
    assert wf.get_active_lease("co_lock") is None
    assert wf.get_blueprint("co_lock", 1)["fail_count"] == 0
    assert len(jobs.list_jobs(company_id="co_lock", active_only=True)) == 1
    assert subs.get_company("co_lock")["human_review_needed"] is True
    monkeypatch.setattr(CrawlWorkflow, "current_rule", orig_current_rule)

    # 3b. Active company lock blocks a competing worker until released
    holder_tok = wf.claim("co_lock", "run-holder", 1, ttl=300, company_name="LockCo", career_url=SITE_STATIC)
    assert holder_tok is not None
    assert wf.get_active_lease("co_lock")["run_id"] == "run-holder"
    contended = crawler.crawl_company(
        CrawlRequest(company_id="co_lock", company_name=["LockCo"], website=SITE_STATIC, run_id="run-competitor"),
        scheduled=True,
    )
    assert contended.status == "failed" and "lease unavailable" in (contended.error_message or "").lower()
    # Release holder
    with db_connection(cfg) as conn:
        conn.execute("DELETE FROM company_leases WHERE owner=%s", (holder_tok,))
        conn.execute("UPDATE crawl_runs SET status='failed' WHERE id='run-holder'")
    assert wf.get_active_lease("co_lock") is None

    # 3c. Lock release after FAILURE (HTTP 503 site access failure)
    wire.side_effect = [httpx.Response(503)] * 3
    fail_res = crawler.crawl_company(
        CrawlRequest(company_id="co_lock", company_name=["LockCo"], website=SITE_STATIC, run_id="run-fail-503"),
        scheduled=True,
    )
    assert fail_res.status == "failed" and fail_res.needs_human_review is True
    assert wf.get_active_lease("co_lock") is None

    # 3d. Lock release after SUCCESS (COMPLETE crawl)
    wire.side_effect = [httpx.Response(200, text=HTML_STATIC_CARD)]
    ok_res = crawler.crawl_company(
        CrawlRequest(company_id="co_lock", company_name=["LockCo"], website=SITE_STATIC, run_id="run-ok-1"),
        scheduled=True,
    )
    assert ok_res.status == "completed" and ok_res.reconciled is True
    assert wf.get_active_lease("co_lock") is None
    assert subs.get_company("co_lock")["last_successful_job_count"] == 1

    # 3e. Lock release after CONTINUATION (batch_limit_reached), followed by clean batch 1 claim & release
    subs.upsert_company(company_id="co_paged", name="PagedCo", career_url="https://example.org/api/jobs")
    wf.save_blueprint("co_paged", 1, API_PAGINATED_RULE, active=True)
    p1 = {"total": 2, "jobs": [{"id": "1", "title": "Role 1", "url": "https://example.org/jobs/1", "location": "NYC"}]}
    p2 = {"total": 2, "jobs": [{"id": "2", "title": "Role 2", "url": "https://example.org/jobs/2", "location": "NYC"}]}
    wire.side_effect = [httpx.Response(200, json=p1), httpx.Response(200, json=p2)]

    b0 = crawler.crawl_company(
        CrawlRequest(
            company_id="co_paged",
            company_name=["PagedCo"],
            website="https://example.org/api/jobs",
            run_id="run-paged-1",
            batch_page_limit=1,
        ),
        scheduled=True,
    )
    assert b0.status == "running" and b0.continuation_queued is True
    assert wf.get_active_lease("co_paged") is None

    cont_task = disp.pop_next("crawl")
    assert cont_task is not None and cont_task["payload"]["batch_number"] == 1
    b1 = crawler.crawl_company(
        CrawlRequest(**{k: v for k, v in cont_task["payload"].items() if k in CrawlRequest.model_fields}),
        scheduled=True,
    )
    assert b1.status == "completed" and b1.reconciled is True and b1.discovered_count == 2
    assert wf.get_active_lease("co_paged") is None


def test_http_and_chromium_workers_from_zero_handoff_concurrency_and_telemetry(pg_env, monkeypatch, caplog):
    from services.crawler import rendering

    cfg = pg_env["config"]
    subs = pg_env["subs"]
    wf = pg_env["wf"]
    wire = pg_env["wire"]
    disp = InMemoryCloudTasksDispatcher(max_attempts=4)
    ct_cfg = _ct_config()

    monkeypatch.setenv("DB_POOL_SIZE", "4")
    monkeypatch.setenv("BROWSER_MAX_CONCURRENCY", "1")
    rendering.reset_browser_metrics(max_concurrency=1)

    subs.upsert_company(company_id="co_http", name="HttpCo", career_url=SITE_STATIC)
    wf.save_blueprint("co_http", 1, HTML_STATIC_RULE, active=True)
    subs.upsert_company(company_id="co_spa", name="SpaCo", career_url=SITE_JS)
    wf.save_blueprint("co_spa", 1, HTML_JS_RULE, active=True)

    # 1. Dispatcher routes render=True blueprints directly to crawl_browser queue, static to crawl queue
    disp_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        cloud_tasks_config=ct_cfg,
        dispatcher=disp,
        service_role="dispatcher",
        scheduler_oidc_verifier=StubOIDCVerifier(DISPATCHER_URL, SCHED_SA),
    )
    disp_client = TestClient(disp_app)
    r_disp = disp_client.post(
        "/scheduler/dispatch/crawl",
        headers={
            **StubOIDCVerifier.make_header(SCHED_SA, DISPATCHER_URL),
            "X-CloudScheduler-ScheduleTime": "2026-12-28T05:00:00Z",
        },
    )
    assert r_disp.status_code == 200
    assert [t["payload"]["company_id"] for t in disp.list_pending_tasks("crawl")] == ["co_http"]
    assert [t["payload"]["company_id"] for t in disp.list_pending_tasks("crawl_browser")] == ["co_spa"]

    # 2. HTTP worker from zero instances: runs co_http cleanly and reports cold_start + telemetry
    http_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        cloud_tasks_config=ct_cfg,
        dispatcher=disp,
        service_role="crawl_http",
        crawl_oidc_verifier=StubOIDCVerifier(CRAWL_HTTP_URL, CRAWL_SA),
    )
    http_client = TestClient(http_app)
    http_task = disp.pop_next("crawl")
    wire.side_effect = [httpx.Response(200, text=HTML_STATIC_CARD)]
    eta = str(int(time.time()) - 5)
    caplog.clear()
    r_http = http_client.post(
        "/tasks/crawl",
        json=http_task["payload"],
        headers={
            **StubOIDCVerifier.make_header(CRAWL_SA, CRAWL_HTTP_URL),
            "X-CloudTasks-TaskName": http_task["cloud_task_name"],
            "X-CloudTasks-TaskETA": eta,
        },
    )
    assert r_http.status_code == 200
    body = r_http.json()
    assert body["status"] == "completed"
    assert body["cold_start"] is True
    assert body["worker_role"] == "crawl_http"
    assert body["queue_delay_seconds"] >= 4
    assert body["telemetry"]["memory_rss_mb"] > 0
    assert body["telemetry"]["db_connections"]["pool_limit"] == 4
    assert body["telemetry"]["db_connections"]["active"] >= 0
    assert wf.get_active_lease("co_http") is None

    # 3. If a browser-requiring company arrives on crawl_http, it hands off cleanly to crawl_browser
    #    and releases the company lock without launching Chromium!
    handoff_payload = {
        "task_key": "crawl:co_spa:manual-http-route",
        "company_id": "co_spa",
        "company_name": ["SpaCo"],
        "website": SITE_JS,
        "run_id": "run-spa-handoff",
        "reconcile": True,
    }
    r_handoff = http_client.post(
        "/tasks/crawl",
        json=handoff_payload,
        headers=StubOIDCVerifier.make_header(CRAWL_SA, CRAWL_HTTP_URL),
    )
    assert r_handoff.status_code == 200
    hbody = r_handoff.json()
    assert hbody["status"] == "continued"
    assert hbody["cold_start"] is False
    assert hbody["stop_reason"] == "browser_handoff"
    assert hbody["continuation_queued"] is True
    assert wf.get_active_lease("co_spa") is None

    # Pop the handed-off task from crawl_browser queue (drain the earlier scheduled spa task first)
    queued_browser_tasks = disp.list_pending_tasks("crawl_browser", limit=10)
    handoff_task = next(t for t in queued_browser_tasks if t["payload"]["run_id"] == "run-spa-handoff")

    # 4. Chromium browser worker from zero instances: real Playwright Chromium renders JS page,
    #    reconciles job, releases lock, enforces max_concurrency=1, and reports browser memory & telemetry!
    browser_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        cloud_tasks_config=ct_cfg,
        dispatcher=disp,
        service_role="crawl_browser",
        browser_oidc_verifier=StubOIDCVerifier(CRAWL_BROWSER_URL, BROWSER_SA),
    )
    browser_client = TestClient(browser_app)
    spa_html = (
        "<div id='app'></div><script>"
        "document.getElementById('app').innerHTML = "
        "'<article class=\"job\" data-id=\"701\"><b>Frontend Engineer</b><a href=\"/jobs/701\">Apply</a></article>';"
        "</script>"
    )
    wire.side_effect = [httpx.Response(200, text=spa_html)]
    r_br = browser_client.post(
        "/tasks/crawl",
        json=handoff_task["payload"],
        headers={
            **StubOIDCVerifier.make_header(BROWSER_SA, CRAWL_BROWSER_URL),
            "X-CloudTasks-TaskName": handoff_task["cloud_task_name"],
            "X-CloudTasks-TaskETA": str(int(time.time()) - 3),
        },
    )
    assert r_br.status_code == 200
    bbody = r_br.json()
    assert bbody["status"] == "completed"
    assert bbody["cold_start"] is True
    assert bbody["worker_role"] == "crawl_browser"
    assert bbody["discovered_count"] == 1
    assert bbody["queue_delay_seconds"] >= 2
    assert bbody["telemetry"]["memory_rss_mb"] > 0
    assert bbody["telemetry"]["browser_concurrency"]["max_concurrency"] == 1
    assert bbody["telemetry"]["browser_concurrency"]["max_observed_concurrency"] == 1
    assert bbody["telemetry"]["browser_peak_rss_mb"] >= 0
    assert wf.get_active_lease("co_spa") is None
    assert len(pg_env["jobs"].list_jobs(company_id="co_spa", active_only=True)) == 1

    # Structured logs never leak OIDC bearer tokens
    assert "Bearer" not in caplog.text

    # 5. Verify per-instance browser concurrency guard serializes 2 overlapping render slots to <= 1
    rendering.reset_browser_metrics(max_concurrency=1)
    entered = threading.Event()
    release = threading.Event()

    def _slot(hold: bool) -> None:
        with rendering.browser_render_slot():
            if hold:
                entered.set()
                release.wait(timeout=2)
            else:
                time.sleep(0.02)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_slot, True)
        assert entered.wait(timeout=2)
        f2 = pool.submit(_slot, False)
        time.sleep(0.05)
        assert rendering.get_browser_metrics()["active_renders"] == 1
        release.set()
        f1.result()
        f2.result()

    metrics = rendering.get_browser_metrics()
    assert metrics["max_concurrency"] == 1
    assert metrics["max_observed_concurrency"] == 1
    assert metrics["active_renders"] == 0
    assert metrics["total_renders"] == 2


# ---------------------------------------------------------------------------
# 4. Cutover safety (disable old triggers before enabling replacements),
#    packaging validation, and full slot replay safety (no duplicate jobs/emails)
# ---------------------------------------------------------------------------


def test_cutover_guard_packaging_and_slot_replay_idempotency(pg_env):
    cfg = pg_env["config"]
    jobs = pg_env["jobs"]
    users = pg_env["users"]
    subs = pg_env["subs"]
    wf = pg_env["wf"]
    wire = pg_env["wire"]

    # 4a. Cloud Run packaging and scripts exist, pass bash syntax checks, and enforce V6 constraints
    for script in ("provision.sh", "build.sh", "deploy.sh", "cutover.sh"):
        path = CLOUDRUN_DIR / script
        assert path.is_file(), f"Missing {path}"
        check = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
        assert check.returncode == 0, check.stderr

    dockerfile_http = (CLOUDRUN_DIR / "Dockerfile").read_text(encoding="utf-8")
    dockerfile_browser = (CLOUDRUN_DIR / "Dockerfile.browser").read_text(encoding="utf-8")
    deploy_sh = (CLOUDRUN_DIR / "deploy.sh").read_text(encoding="utf-8")
    assert "playwright" not in dockerfile_http.lower()
    assert "playwright" in dockerfile_browser.lower()
    assert "--limit-concurrency 1" not in dockerfile_browser
    assert "--min=0" in deploy_sh
    assert "--concurrency=1" in deploy_sh
    assert "America/New_York" in deploy_sh
    assert "0 0-22/2 * * *" in deploy_sh
    assert "0 1-23/2 * * *" in deploy_sh

    # cutover.sh MUST refuse enabling replacements if the old VM trigger is still active
    refused = subprocess.run(
        ["bash", str(CLOUDRUN_DIR / "cutover.sh"), "enable-new"],
        env={
            **os.environ,
            "PROJECT": "test-proj",
            "REGION": "us-central1",
            "OLD_TRIGGER_CHECK_CMD": "true",  # exit 0 -> old trigger still active!
        },
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0
    assert "old" in (refused.stderr + refused.stdout).lower()

    # 4b. Full end-to-end slot replay produces ZERO duplicate jobs and ZERO duplicate emails
    subs.upsert_company(company_id="replayco", name="ReplayCo", career_url=SITE_STATIC)
    wf.save_blueprint("replayco", 1, HTML_STATIC_RULE, active=True)
    users.upsert_user(user_id="usr_replay", email="replay@example.test")
    users.upsert_user(user_id="usr_muted", email="muted@example.test")
    users.update_user("usr_muted", notification_turned_on=False)
    subs.subscribe(user_id="usr_replay", company_id="replayco")
    subs.subscribe(user_id="usr_muted", company_id="replayco")

    disp = InMemoryCloudTasksDispatcher(max_attempts=4)
    ct_cfg = _ct_config()
    provider = StubEmailProvider()

    disp_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        cloud_tasks_config=ct_cfg,
        dispatcher=disp,
        service_role="dispatcher",
        scheduler_oidc_verifier=StubOIDCVerifier(DISPATCHER_URL, SCHED_SA),
    )
    crawl_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        cloud_tasks_config=ct_cfg,
        dispatcher=disp,
        service_role="crawl_http",
        crawl_oidc_verifier=StubOIDCVerifier(CRAWL_HTTP_URL, CRAWL_SA),
    )
    notify_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        cloud_tasks_config=ct_cfg,
        dispatcher=disp,
        email_provider=provider,
        service_role="notification",
        notification_oidc_verifier=StubOIDCVerifier(NOTIFY_URL, NOTIFY_SA),
    )
    disp_client = TestClient(disp_app)
    crawl_client = TestClient(crawl_app)
    notify_client = TestClient(notify_app)

    sched_h = StubOIDCVerifier.make_header(SCHED_SA, DISPATCHER_URL)
    crawl_h = StubOIDCVerifier.make_header(CRAWL_SA, CRAWL_HTTP_URL)
    notify_h = StubOIDCVerifier.make_header(NOTIFY_SA, NOTIFY_URL)

    # Even-hour crawl slot: 2026-12-28 00:00 America/New_York (05:00Z)
    assert disp_client.post(
        "/scheduler/dispatch/crawl",
        headers={**sched_h, "X-CloudScheduler-ScheduleTime": "2026-12-28T05:00:00Z"},
    ).json()["enqueued_new"] == 1
    crawl_task = disp.pop_next("crawl")
    assert crawl_task is not None

    wire.side_effect = [httpx.Response(200, text=HTML_STATIC_CARD)]
    c1 = crawl_client.post("/tasks/crawl", json=crawl_task["payload"], headers=crawl_h)
    assert c1.status_code == 200 and c1.json()["created_count"] == 1

    # Give the crawled job a recent posted_at so the V6 digest matches it
    recent_ts = int(time.time()) - 120
    with db_connection(cfg) as conn:
        conn.execute("UPDATE jobs SET posted_at=%s WHERE company_id='replayco'", (recent_ts,))

    # Replay the crawl slot at the scheduler AND directly replay the crawl task delivery
    assert disp_client.post(
        "/scheduler/dispatch/crawl",
        headers={**sched_h, "X-CloudScheduler-ScheduleTime": "2026-12-28T05:00:00Z"},
    ).json()["deduplicated"] is True
    c_replay = crawl_client.post("/tasks/crawl", json=crawl_task["payload"], headers=crawl_h)
    assert c_replay.status_code == 200 and c_replay.json()["deduplicated"] is True
    assert len(jobs.list_jobs(company_id="replayco", active_only=False)) == 1

    # Odd-hour digest slot: 2026-12-28 01:00 America/New_York (06:00Z)
    d_disp = disp_client.post(
        "/scheduler/dispatch/digest",
        headers={**sched_h, "X-CloudScheduler-ScheduleTime": "2026-12-28T06:00:00Z"},
    ).json()
    assert d_disp["enqueued_new"] == 1
    notify_task = disp.pop_next("notification")
    assert notify_task is not None and notify_task["payload"]["user_id"] == "usr_replay"

    n1 = notify_client.post("/tasks/notification", json=notify_task["payload"], headers=notify_h)
    assert n1.status_code == 200 and n1.json()["delivery_status"] == "sent"
    assert len(provider.sent) == 1
    cutoff_after_first = users.get_user("usr_replay")["last_notified_at"]
    assert isinstance(cutoff_after_first, int)

    # Replay the digest slot at the scheduler AND replay the notification task delivery twice
    assert disp_client.post(
        "/scheduler/dispatch/digest",
        headers={**sched_h, "X-CloudScheduler-ScheduleTime": "2026-12-28T06:00:00Z"},
    ).json()["deduplicated"] is True
    for retry in (1, 2):
        n_replay = notify_client.post(
            "/tasks/notification",
            json=notify_task["payload"],
            headers={**notify_h, "X-CloudTasks-TaskRetryCount": str(retry)},
        )
        assert n_replay.status_code == 200
        assert n_replay.json()["delivery_status"] == "skipped_already_sent"

    assert len(provider.sent) == 1
    assert users.get_user("usr_replay")["last_notified_at"] == cutoff_after_first


def test_google_oidc_verifier_and_hybrid_cutover_auth(pg_env, monkeypatch):
    from google.oauth2 import id_token
    from services.scheduler.oidc_auth import GoogleOIDCVerifier

    verifier = GoogleOIDCVerifier(
        expected_audiences=[CRAWL_HTTP_URL],
        expected_service_account=CRAWL_SA,
    )

    with pytest.raises(OIDCAuthError, match="Missing Authorization"):
        verifier.verify_bearer_token(None)
    with pytest.raises(OIDCAuthError, match="Bearer"):
        verifier.verify_bearer_token("Basic abc")

    # Wrong issuer rejected
    monkeypatch.setattr(
        id_token,
        "verify_oauth2_token",
        lambda token, req, audience=None: {
            "iss": "https://evil.example",
            "email": CRAWL_SA,
            "email_verified": True,
            "aud": audience,
        },
    )
    with pytest.raises(OIDCAuthError, match="issuer"):
        verifier.verify_bearer_token("Bearer tok")

    # Unverified email rejected
    monkeypatch.setattr(
        id_token,
        "verify_oauth2_token",
        lambda token, req, audience=None: {
            "iss": "https://accounts.google.com",
            "email": CRAWL_SA,
            "email_verified": False,
            "aud": audience,
        },
    )
    with pytest.raises(OIDCAuthError, match="not verified"):
        verifier.verify_bearer_token("Bearer tok")

    # Wrong service account rejected
    monkeypatch.setattr(
        id_token,
        "verify_oauth2_token",
        lambda token, req, audience=None: {
            "iss": "https://accounts.google.com",
            "email": NOTIFY_SA,
            "email_verified": True,
            "aud": audience,
        },
    )
    with pytest.raises(OIDCAuthError, match="Unauthorized service account"):
        verifier.verify_bearer_token("Bearer tok")

    # Valid Google OIDC token succeeds
    monkeypatch.setattr(
        id_token,
        "verify_oauth2_token",
        lambda token, req, audience=None: {
            "iss": "https://accounts.google.com",
            "email": CRAWL_SA,
            "email_verified": True,
            "aud": audience,
        },
    )
    claims = verifier.verify_bearer_token("Bearer good-google-jwt")
    assert claims["email"] == CRAWL_SA

    # Hybrid cutover mode accepts BOTH OIDC Bearer and legacy X-CloudTasks-Token during drain
    cfg = pg_env["config"]
    pg_env["subs"].upsert_company(company_id="hyb", name="HybridCo", career_url=SITE_STATIC)
    pg_env["wf"].save_blueprint("hyb", 1, HTML_STATIC_RULE, active=True)
    hybrid_cfg = CloudTasksConfig(
        project_id="test-proj",
        crawl_target_url=f"{CRAWL_HTTP_URL}/tasks/crawl",
        crawl_oidc_service_account=CRAWL_SA,
        crawl_oidc_audience=CRAWL_HTTP_URL,
        auth_token="drain-shared-token",
        auth_mode="hybrid",
    )
    app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        cloud_tasks_config=hybrid_cfg,
        dispatcher=InMemoryCloudTasksDispatcher(),
        service_role="crawl_http",
        crawl_oidc_verifier=verifier,
    )
    client = TestClient(app)
    pg_env["wire"].side_effect = [
        httpx.Response(200, text=HTML_STATIC_CARD),
        httpx.Response(200, text=HTML_STATIC_CARD),
    ]
    p1 = {
        "task_key": "crawl:hyb:1",
        "company_id": "hyb",
        "company_name": ["HybridCo"],
        "website": SITE_STATIC,
        "run_id": "run-hyb-1",
        "reconcile": True,
    }
    p2 = {**p1, "task_key": "crawl:hyb:2", "run_id": "run-hyb-2"}
    assert client.post("/tasks/crawl", json=p1, headers={"X-CloudTasks-Token": "drain-shared-token"}).status_code == 200
    assert client.post("/tasks/crawl", json=p2, headers={"Authorization": "Bearer good-google-jwt"}).status_code == 200
    assert client.post("/tasks/crawl", json=p2, headers={"X-CloudTasks-Token": "wrong"}).status_code == 401


def test_discovery_browser_handoff_stale_slot_recovery_and_exception_lock_release(pg_env, monkeypatch):
    cfg = pg_env["config"]
    subs = pg_env["subs"]
    queues = pg_env["queues"]
    wf = pg_env["wf"]
    wire = pg_env["wire"]
    disp = InMemoryCloudTasksDispatcher(max_attempts=4)
    ct_cfg = _ct_config()

    # 1. Discovery-time JS-render detection on crawl_http hands off cleanly to crawl_browser & releases lock
    subs.upsert_company(company_id="co_new_spa", name="NewSpa", career_url=SITE_JS)
    spa_shell = '<html><body><div id="root"></div><script src="/bundle.js"></script></body></html>'
    spa_bundle = (
        "fetch('/api/jobs').then(r=>r.json()).then(d=>{"
        "document.getElementById('root').textContent = d.jobs[0].title;"
        "});"
    )
    spa_api_payload = {
        "total": 1,
        "jobs": [
            {
                "id": "55",
                "title": "Cloud Engineer",
                "url": "https://spa.example.org/jobs/55",
                "location": "Remote",
            }
        ],
    }
    http_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        cloud_tasks_config=ct_cfg,
        dispatcher=disp,
        service_role="crawl_http",
        crawl_oidc_verifier=StubOIDCVerifier(CRAWL_HTTP_URL, CRAWL_SA),
    )
    browser_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        cloud_tasks_config=ct_cfg,
        dispatcher=disp,
        service_role="crawl_browser",
        browser_oidc_verifier=StubOIDCVerifier(CRAWL_BROWSER_URL, BROWSER_SA),
    )
    http_client = TestClient(http_app)
    browser_client = TestClient(browser_app)

    wire.side_effect = [httpx.Response(200, text=spa_shell)]
    r_http = http_client.post(
        "/tasks/crawl",
        json={
            "task_key": "crawl:co_new_spa:2026-12-28-02",
            "company_id": "co_new_spa",
            "company_name": ["NewSpa"],
            "website": SITE_JS,
            "run_id": "run-disc-spa-1",
            "discover_blueprint": True,
            "reconcile": True,
        },
        headers=StubOIDCVerifier.make_header(CRAWL_SA, CRAWL_HTTP_URL),
    )
    assert r_http.status_code == 200
    assert r_http.json()["stop_reason"] == "browser_handoff"
    assert r_http.json()["continuation_queued"] is True
    assert wf.get_active_lease("co_new_spa") is None

    br_task = disp.pop_next("crawl_browser")
    assert br_task is not None and br_task["payload"]["run_id"] == "run-disc-spa-1"

    # Chromium worker completes discovery and reconciles the job from the same run_id
    def _spa_handler(request):
        if request.url.path == "/jobs":
            return httpx.Response(200, text=spa_shell)
        if request.url.path == "/bundle.js":
            return httpx.Response(200, text=spa_bundle, headers={"content-type": "application/javascript"})
        if request.url.path == "/api/jobs":
            return httpx.Response(200, json=spa_api_payload)
        return httpx.Response(404)

    wire.side_effect = _spa_handler
    r_br = browser_client.post(
        "/tasks/crawl",
        json=br_task["payload"],
        headers=StubOIDCVerifier.make_header(BROWSER_SA, CRAWL_BROWSER_URL),
    )
    assert r_br.status_code == 200
    assert r_br.json()["status"] == "completed", r_br.json()
    assert r_br.json()["discovered_count"] == 1
    assert wf.get_active_lease("co_new_spa") is None
    assert len(pg_env["jobs"].list_jobs(company_id="co_new_spa", active_only=True)) == 1

    # 2. Stale in_progress schedule_triggers slot is resumed automatically by /scheduler/dispatch/recovery
    stale_ts = int(datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc).timestamp())
    queues.begin_trigger_slot(
        trigger_key="crawl:2026-12-27-22",
        trigger_type="crawl",
        schedule_date="2026-12-27-22",
        timezone_name="America/New_York",
        scheduled_for_unix=stale_ts,
        now=stale_ts,
    )
    disp_app = create_app(
        job_config=cfg,
        user_config=cfg,
        sub_config=cfg,
        queue_config=cfg,
        scheduler_config=SchedulerConfig(stale_slot_seconds=60),
        cloud_tasks_config=ct_cfg,
        dispatcher=disp,
        service_role="dispatcher",
        scheduler_oidc_verifier=StubOIDCVerifier(DISPATCHER_URL, SCHED_SA),
    )
    r_rec = TestClient(disp_app).post(
        "/scheduler/dispatch/recovery",
        headers={
            **StubOIDCVerifier.make_header(SCHED_SA, DISPATCHER_URL),
            "X-CloudScheduler-ScheduleTime": "2026-12-28T04:15:00Z",
        },
    )
    assert r_rec.status_code == 200
    assert r_rec.json()["slots_resumed"] == 1
    assert queues.get_trigger("crawl:2026-12-27-22")["status"] == "completed"

    # 3. Unexpected exception inside crawler still releases the company lease immediately via __exit__
    subs.upsert_company(company_id="co_boom", name="BoomCo", career_url=SITE_STATIC)
    wf.save_blueprint("co_boom", 1, HTML_STATIC_RULE, active=True)
    crawler = CrawlerService(repository=pg_env["jobs"], sub_repo=subs, auto_reconcile=True)
    monkeypatch.setattr(crawler, "_execute_saved", Mock(side_effect=RuntimeError("unexpected crash")))
    with pytest.raises(RuntimeError, match="unexpected crash"):
        crawler.crawl_company(
            CrawlRequest(company_id="co_boom", company_name=["BoomCo"], website=SITE_STATIC, run_id="run-boom"),
            scheduled=True,
        )
    assert wf.get_active_lease("co_boom") is None



def test_staging_outbox_deployment(tmp_path):
    """Outbox mode must remove external delivery settings even on redeploy."""
    fake = tmp_path / "gcloud"
    fake.write_text(
        '#!/bin/sh\necho "$@" >> "$CALLS"\necho https://staging.example.invalid\n'
    )
    fake.chmod(0o700)
    base = "us-central1-docker.pkg.dev/test-proj/v6-staging/"
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CALLS": str(tmp_path / "calls"),
        "PROJECT": "test-proj", "REGION": "us-central1", "VERSION": "test",
        "NETWORK": "test", "SUBNET": "test", "SQL_INSTANCE": "test",
        "HTTP_IMAGE": base + "scheduler-workers@sha256:" + "a" * 64,
        "BROWSER_IMAGE": base + "crawl-browser@sha256:" + "b" * 64,
    }
    command = ["bash", str(CLOUDRUN_DIR / "deploy.sh")]
    assert subprocess.run(command, env=env, capture_output=True).returncode != 0
    subprocess.run(command, env={**env, "SKIP_EMAIL": "1"}, check=True)
    calls = Path(env["CALLS"]).read_text()
    assert "run deploy v6-stg-notification" in calls
    assert "RESEND_API_KEY" not in calls and "EMAIL_FROM" not in calls
    assert "EMAIL_UNSUBSCRIBE" not in calls
    assert calls.count("scheduler jobs pause") == 3

    Path(env["CALLS"]).write_text("")
    stg_smtp = {**env, "STAGING_EMAIL_PROVIDER": "smtp", "UNSUBSCRIBE_URL": "https://stg.example/api/v1/unsubscribe"}
    subprocess.run(command, env=stg_smtp, check=True)
    calls = Path(env["CALLS"]).read_text()
    assert "SMTP_PASSWORD=v6-staging-smtp-password:latest" in calls
    assert "EMAIL_UNSUBSCRIBE_SECRET=v6-staging-unsubscribe:latest" in calls
    assert "EMAIL_UNSUBSCRIBE_URL=https://stg.example/api/v1/unsubscribe" in calls
    assert "RESEND_API_KEY" not in calls

    Path(env["CALLS"]).write_text("")
    prod = {
        **env, "DEPLOY_TARGET": "production", "PROJECT": "jobalerts-vm-7429",
        "SQL_INSTANCE": "jobalerts-vm-7429:us-central1:jobalerts-pg",
        "SMTP_IMAGE": "us-central1-docker.pkg.dev/jobalerts-vm-7429/v6-prod/notification@sha256:" + "c" * 64,
    }
    for key in ("HTTP_IMAGE", "BROWSER_IMAGE"):
        prod[key] = env[key].replace("test-proj", prod["PROJECT"])
    subprocess.run(command, env=prod, check=True)
    calls = Path(env["CALLS"]).read_text()
    assert "run jobs deploy" not in calls
    assert "v6_staging_" not in calls and "v6-stg-" not in calls
    assert "SMTP_PASSWORD=v6-prod-smtp-password:1" in calls
    assert "RESEND_API_KEY" not in calls and "jobalerts_jobs" in calls
    assert calls.count("scheduler jobs pause v6-prod-") == 3
    assert "CLOUD_TASKS_CRAWL_QUEUE=v6-prod-crawl" in calls
    assert subprocess.run(command, env={**prod, "SQL_INSTANCE": "staging"}).returncode != 0



def test_cutover_partial_resume_and_queue_drain(tmp_path):
    fake = tmp_path / "gcloud"
    fake.write_text("""#!/bin/bash
echo "$*" >> "$CALLS"
case "$*" in
  *"resume v6-stg-digest-odd"*) exit 1 ;;
  *"pause v6-stg-crawl-even"*) exit "${PAUSE_ERROR:-0}" ;;
  *"jobs describe"*) echo ENABLED ;;
  *"tasks list"*)
    if [[ "$MODE" == busy ]]; then echo outstanding; fi
    if [[ "$MODE" == unavailable ]]; then exit 1; fi ;;
esac
""")
    fake.chmod(0o700)
    calls = tmp_path / "calls"
    env = {
        "PROJECT": "test", "REGION": "us-central1",
        "PATH": f"{tmp_path}:{os.environ['PATH']}", "CALLS": str(calls),
        "OLD_TRIGGER_CHECK_CMD": "false", "DRAIN_TIMEOUT_SECONDS": "0",
    }

    def run_action(action, **overrides):
        calls.write_text("")
        return subprocess.run(
            ["bash", str(CLOUDRUN_DIR / "cutover.sh"), action],
            env={**env, **overrides}, capture_output=True, text=True,
        ).returncode

    assert run_action("enable-new") != 0
    assert calls.read_text().count("jobs pause") == 3
    assert run_action("rollback", PAUSE_ERROR="1") != 0
    assert "tasks list" not in calls.read_text()
    assert run_action("rollback", MODE="busy") != 0
    assert run_action("rollback", MODE="unavailable") != 0
    assert run_action("rollback") == 0
    assert calls.read_text().count("tasks list") == 3
    assert calls.read_text().rindex("jobs pause") < calls.read_text().index("tasks list")
