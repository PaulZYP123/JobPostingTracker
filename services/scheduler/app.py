"""FastAPI control plane + background Scheduler, CrawlWorker, and NotificationWorker (V2 Step 5)."""

from __future__ import annotations

import json
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from databases.jobs.repository import JobRepository, MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.service import CrawlerService
from services.notification.providers import EmailProvider, build_default_provider
from services.notification.service import NotificationService

from .queue_repository import QueueName, QueueRepository
from .scheduler import SchedulerConfig, SchedulerService
from .workers import CrawlWorker, NotificationWorker


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTBOX_DIR = REPO_ROOT / "services" / "notification" / "outbox"
load_dotenv(REPO_ROOT / ".env")


class PrettyJSONResponse(Response):
    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return (json.dumps(content, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


class TriggerCrawlRequest(BaseModel):
    schedule_date: Optional[str] = None
    max_jobs_per_company: Optional[int] = Field(default=None, ge=1, le=500)
    process_now: bool = Field(
        default=False,
        description="If true, synchronously drain the crawl queue before returning.",
    )


class TriggerDigestRequest(BaseModel):
    digest_key: Optional[str] = None
    user_id: Optional[str] = None
    process_now: bool = Field(
        default=False,
        description="If true, synchronously drain the notification queue before returning.",
    )


class DrainRequest(BaseModel):
    queue: Literal["crawl", "notification", "both"] = "both"
    max_tasks: int = Field(default=50, ge=1, le=500)


def create_app(
    *,
    job_config: Optional[MySQLConfig] = None,
    user_config: Optional[MySQLConfig] = None,
    sub_config: Optional[MySQLConfig] = None,
    queue_config: Optional[MySQLConfig] = None,
    scheduler_config: Optional[SchedulerConfig] = None,
    email_provider: Optional[EmailProvider] = None,
    start_background_loops: bool = True,
) -> FastAPI:
    cfg = scheduler_config or SchedulerConfig.from_env()
    job_repo = JobRepository(config=job_config)
    user_repo = UserRepository(config=user_config)
    sub_repo = SubscriptionRepository(config=sub_config)
    queue_repo = QueueRepository(config=queue_config)
    provider = email_provider or build_default_provider(DEFAULT_OUTBOX_DIR)

    crawler_service = CrawlerService(repository=job_repo)
    notification_service = NotificationService(
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
        crawler_service=crawler_service,
    )
    scheduler = SchedulerService(
        queue_repo=queue_repo,
        sub_repo=sub_repo,
        user_repo=user_repo,
        config=cfg,
    )
    crawl_worker = CrawlWorker(
        queue_repo=queue_repo,
        crawler_service=crawler_service,
        lease_seconds=cfg.lease_seconds,
        base_backoff_seconds=cfg.base_backoff_seconds,
    )
    notification_worker = NotificationWorker(
        queue_repo=queue_repo,
        notification_service=notification_service,
        lease_seconds=cfg.lease_seconds,
        base_backoff_seconds=cfg.base_backoff_seconds,
    )

    stop_event = threading.Event()
    threads: list[threading.Thread] = []

    def _scheduler_loop() -> None:
        while not stop_event.is_set():
            try:
                scheduler.tick()
            except Exception as exc:
                print(f"[scheduler-loop] error: {exc}", flush=True)
            stop_event.wait(cfg.poll_seconds)

    def _crawl_worker_loop() -> None:
        while not stop_event.is_set():
            try:
                handled = crawl_worker.process_one()
                if handled is not None:
                    continue
            except Exception as exc:
                print(f"[crawl-worker-loop] error: {exc}", flush=True)
            stop_event.wait(3)

    def _notification_worker_loop() -> None:
        while not stop_event.is_set():
            try:
                handled = notification_worker.process_one()
                if handled is not None:
                    continue
            except Exception as exc:
                print(f"[notification-worker-loop] error: {exc}", flush=True)
            stop_event.wait(3)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_background_loops:
            for name, target in [
                ("scheduler-loop", _scheduler_loop),
                ("crawl-worker-loop", _crawl_worker_loop),
                ("notification-worker-loop", _notification_worker_loop),
            ]:
                t = threading.Thread(target=target, name=name, daemon=True)
                t.start()
                threads.append(t)
        try:
            yield
        finally:
            stop_event.set()
            for t in threads:
                t.join(timeout=2)

    app = FastAPI(
        title="JobPostingTracker Scheduler & Queue Workers (V2 Step 5)",
        version="2.0.0-step5",
        description="Timezone-aware 9 a.m. crawl / 10 a.m. digest scheduler and independent MySQL queues.",
        default_response_class=PrettyJSONResponse,
        lifespan=lifespan,
    )
    app.state.scheduler = scheduler
    app.state.queue_repo = queue_repo
    app.state.crawl_worker = crawl_worker
    app.state.notification_worker = notification_worker

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "scheduler",
            "timezone": cfg.timezone_name,
            "schedule": cfg.describe_schedule(),
            "background_workers_enabled": start_background_loops,
            "email_provider": getattr(provider, "name", "custom"),
            "queues": {
                "crawl": queue_repo.queue_stats("crawl"),
                "notification": queue_repo.queue_stats("notification"),
            },
        }

    @app.post("/schedule/trigger-crawl")
    @app.post("/api/v1/schedule/trigger-crawl")
    def trigger_crawl(request: TriggerCrawlRequest) -> dict[str, Any]:
        enqueued = scheduler.enqueue_scheduled_crawls(
            schedule_date=request.schedule_date,
            max_jobs_per_company=request.max_jobs_per_company,
        )
        processed = crawl_worker.drain() if request.process_now else []
        return {**enqueued, "processed_now": processed}

    @app.post("/schedule/trigger-digest")
    @app.post("/api/v1/schedule/trigger-digest")
    def trigger_digest(request: TriggerDigestRequest) -> dict[str, Any]:
        enqueued = scheduler.enqueue_scheduled_digests(
            digest_key=request.digest_key,
            user_id=request.user_id,
        )
        processed = notification_worker.drain() if request.process_now else []
        return {**enqueued, "processed_now": processed}

    @app.post("/workers/drain")
    @app.post("/api/v1/workers/drain")
    def drain_workers(request: DrainRequest) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if request.queue in ("crawl", "both"):
            result["crawl_processed"] = crawl_worker.drain(max_tasks=request.max_tasks)
        if request.queue in ("notification", "both"):
            result["notification_processed"] = notification_worker.drain(
                max_tasks=request.max_tasks
            )
        return result

    @app.get("/queues/crawl")
    @app.get("/api/v1/queues/crawl")
    def list_crawl_tasks(
        status: Optional[str] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        return queue_repo.list_tasks("crawl", status=status, limit=limit)

    @app.get("/queues/notification")
    @app.get("/api/v1/queues/notification")
    def list_notification_tasks(
        status: Optional[str] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        return queue_repo.list_tasks("notification", status=status, limit=limit)

    @app.get("/queues/dead-letter")
    @app.get("/api/v1/queues/dead-letter")
    def list_dead_letter(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
        return {
            "crawl_failed": queue_repo.list_tasks("crawl", status="failed", limit=limit),
            "notification_failed": queue_repo.list_tasks(
                "notification", status="failed", limit=limit
            ),
        }

    @app.post("/queues/requeue/{queue_name}/{task_id}")
    @app.post("/api/v1/queues/requeue/{queue_name}/{task_id}")
    def requeue_task(queue_name: QueueName, task_id: int) -> dict[str, Any]:
        updated = queue_repo.requeue_failed_task(queue_name, task_id)
        if updated is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found in {queue_name}")
        return updated

    @app.get("/schedule/triggers")
    @app.get("/api/v1/schedule/triggers")
    def list_triggers(limit: int = Query(default=30, ge=1, le=200)) -> list[dict[str, Any]]:
        return queue_repo.list_triggers(limit=limit)

    return app


app = create_app()
