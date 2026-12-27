"""FastAPI Scheduler + GCP Cloud Tasks HTTP Push Workers (V2 Step 5)."""

from __future__ import annotations

import hmac
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from databases.jobs.repository import JobRepository, MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.models import CrawlRequest
from services.crawler.service import CrawlerService
from services.notification.providers import EmailProvider, build_default_provider
from services.notification.service import NotificationService

from .cloud_tasks_client import CloudTasksConfig, CloudTasksDispatcher, QueueName, TaskDispatcher
from .queue_repository import QueueRepository
from .scheduler import SchedulerConfig, SchedulerService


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


class TriggerDigestRequest(BaseModel):
    digest_key: Optional[str] = None
    user_id: Optional[str] = None


class CrawlTaskPayload(BaseModel):
    task_key: str
    company_id: str
    company_name: list[str]
    website: str
    target_job: list[str] = Field(default_factory=list)
    schedule_date: Optional[str] = None
    max_jobs: Optional[int] = None
    simulate_transient_failures: int = Field(default=0, ge=0, le=3)
    task_type: str = "crawl"
    run_id: Optional[str] = None
    blueprint_version: Optional[int] = None
    batch_number: int = Field(default=0, ge=0)
    expected_checkpoint: Optional[dict[str, Any]] = None
    batch_page_limit: Optional[int] = Field(default=None, ge=1, le=100)


class NotificationTaskPayload(BaseModel):
    task_key: str
    user_id: str
    digest_key: str
    digest_id: Optional[str] = None
    email: Optional[str] = None


def create_app(
    *,
    job_config: Optional[MySQLConfig] = None,
    user_config: Optional[MySQLConfig] = None,
    sub_config: Optional[MySQLConfig] = None,
    queue_config: Optional[MySQLConfig] = None,
    scheduler_config: Optional[SchedulerConfig] = None,
    cloud_tasks_config: Optional[CloudTasksConfig] = None,
    dispatcher: Optional[TaskDispatcher] = None,
    crawler_service: Optional[CrawlerService] = None,
    email_provider: Optional[EmailProvider] = None,
    start_background_loops: bool = True,
) -> FastAPI:
    cfg = scheduler_config or SchedulerConfig.from_env()
    ct_cfg = cloud_tasks_config or CloudTasksConfig.from_env()
    job_repo = JobRepository(config=job_config)
    user_repo = UserRepository(config=user_config)
    sub_repo = SubscriptionRepository(config=sub_config)
    queue_repo = QueueRepository(config=queue_config)
    provider = email_provider or build_default_provider(DEFAULT_OUTBOX_DIR)
    resolved_dispatcher: TaskDispatcher = dispatcher or CloudTasksDispatcher(config=ct_cfg)

    resolved_crawler = crawler_service or CrawlerService(
        repository=job_repo, sub_repo=sub_repo, dispatcher=resolved_dispatcher
    )
    notification_service = NotificationService(
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
        crawler_service=resolved_crawler,
    )
    scheduler = SchedulerService(
        queue_repo=queue_repo,
        sub_repo=sub_repo,
        user_repo=user_repo,
        dispatcher=resolved_dispatcher,
        config=cfg,
    )

    stop_event = threading.Event()
    scheduler_thread: list[threading.Thread] = []

    def _scheduler_loop() -> None:
        while not stop_event.is_set():
            try:
                scheduler.tick()
            except Exception as exc:
                print(f"[scheduler-loop] error: {exc}", flush=True)
            stop_event.wait(cfg.poll_seconds)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_background_loops:
            t = threading.Thread(target=_scheduler_loop, name="scheduler-loop", daemon=True)
            t.start()
            scheduler_thread.append(t)
        try:
            yield
        finally:
            stop_event.set()
            for t in scheduler_thread:
                t.join(timeout=2)

    app = FastAPI(
        title="JobPostingTracker Scheduler & GCP Cloud Tasks Workers (V2 Step 5)",
        version="2.1.0-cloud-tasks",
        description="Timezone-aware scheduler dispatching independent Crawl and Notification jobs via GCP Cloud Tasks.",
        default_response_class=PrettyJSONResponse,
        lifespan=lifespan,
    )
    app.state.scheduler = scheduler
    app.state.queue_repo = queue_repo
    app.state.dispatcher = resolved_dispatcher
    app.state.notification_service = notification_service

    def _verify_task_token(token: Optional[str]) -> None:
        expected = (ct_cfg.auth_token or "").strip()
        allow_insecure = (
            os.getenv("CLOUD_TASKS_ALLOW_INSECURE_LOCAL", "false").strip().lower()
            in ("1", "true", "yes")
        )
        if not expected:
            if allow_insecure:
                return
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="CLOUD_TASKS_AUTH_TOKEN is not configured; unauthorized task rejected",
            )
        if not token or not hmac.compare_digest(token, expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing X-CloudTasks-Token header",
            )

    def _compute_queue_delay(existing_audit: Optional[dict[str, Any]]) -> Optional[int]:
        if not existing_audit or not existing_audit.get("created_at"):
            return None
        return max(0, int(time.time()) - int(existing_audit["created_at"]))

    def _audit_update(
        queue: QueueName,
        task_key: str,
        *,
        status_value: str,
        retry_count: int,
        error_message: Optional[str] = None,
        crawl_run_id: Optional[str] = None,
        crawl_status: Optional[str] = None,
        delivery_status: Optional[str] = None,
    ) -> None:
        """Keep MySQL audit table synced with Cloud Tasks push dispatch outcomes (Unix timestamps)."""
        table = "crawl_tasks" if queue == "crawl" else "notification_tasks"
        from databases.jobs.repository import utc_now_unix

        ts = utc_now_unix()
        completed_ts = ts if status_value == "completed" else None
        with queue_repo._connect() as conn:
            with conn.cursor() as cur:
                if queue == "crawl":
                    cur.execute(
                        f"""
                        UPDATE {table}
                        SET status = %s,
                            attempts = %s,
                            crawl_run_id = COALESCE(%s, crawl_run_id),
                            crawl_status = COALESCE(%s, crawl_status),
                            last_error = %s,
                            updated_at = %s,
                            completed_at = COALESCE(%s, completed_at)
                        WHERE task_key = %s
                        """,
                        (
                            status_value,
                            retry_count + 1,
                            crawl_run_id,
                            crawl_status,
                            error_message[:2000] if error_message else None,
                            ts,
                            completed_ts,
                            task_key,
                        ),
                    )
                else:
                    cur.execute(
                        f"""
                        UPDATE {table}
                        SET status = %s,
                            attempts = %s,
                            delivery_status = COALESCE(%s, delivery_status),
                            last_error = %s,
                            updated_at = %s,
                            completed_at = COALESCE(%s, completed_at)
                        WHERE task_key = %s
                        """,
                        (
                            status_value,
                            retry_count + 1,
                            delivery_status,
                            error_message[:2000] if error_message else None,
                            ts,
                            completed_ts,
                            task_key,
                        ),
                    )

    @app.get("/health")
    def health() -> dict[str, Any]:
        cloud_queues: dict[str, Any] = {}
        for q in ("crawl", "notification"):
            try:
                cloud_queues[q] = resolved_dispatcher.describe_queue(q)
            except Exception as exc:
                cloud_queues[q] = {"error": str(exc)}

        return {
            "status": "ok",
            "service": "scheduler",
            "queue_backend": resolved_dispatcher.backend_name,
            "timezone": cfg.timezone_name,
            "schedule": cfg.describe_schedule(),
            "background_scheduler_enabled": start_background_loops,
            "email_provider": getattr(provider, "name", "custom"),
            "cloud_tasks_queues": cloud_queues,
            "audit_stats": {
                "crawl": queue_repo.queue_stats("crawl"),
                "notification": queue_repo.queue_stats("notification"),
            },
        }

    # --- GCP Cloud Tasks HTTP Push Endpoints ---

    @app.post("/tasks/crawl")
    def handle_crawl_task(
        payload: CrawlTaskPayload,
        x_cloudtasks_token: Optional[str] = Header(default=None, alias="X-CloudTasks-Token"),
        x_cloudtasks_taskretrycount: int = Header(default=0, alias="X-CloudTasks-TaskRetryCount"),
        x_cloudtasks_taskexecutioncount: Optional[int] = Header(
            default=None, alias="X-CloudTasks-TaskExecutionCount"
        ),
        x_cloudtasks_taskname: Optional[str] = Header(default=None, alias="X-CloudTasks-TaskName"),
        x_cloudtasks_queuename: Optional[str] = Header(default=None, alias="X-CloudTasks-QueueName"),
    ) -> dict[str, Any]:
        """HTTP target invoked by GCP Cloud Tasks jobalerts-crawl-queue."""
        _verify_task_token(x_cloudtasks_token)
        started_mono = time.monotonic()
        existing_audit = queue_repo.get_task_by_key("crawl", payload.task_key)
        queue_delay_seconds = _compute_queue_delay(existing_audit)

        print(
            f"=== CLOUD TASK RECEIVED [crawl] queue={x_cloudtasks_queuename or ct_cfg.crawl_queue} "
            f"task_key={payload.task_key} cloud_task={x_cloudtasks_taskname} "
            f"retry={x_cloudtasks_taskretrycount} exec={x_cloudtasks_taskexecutioncount} "
            f"queue_delay_s={queue_delay_seconds} ===",
            flush=True,
        )

        if (existing_audit and existing_audit["status"] == "failed"
                and existing_audit["crawl_status"] == "needs_human_review"):
            return {
                "status": "failed", "needs_human_review": True, "deduplicated": True,
                "task_key": payload.task_key, "crawl_run_id": existing_audit["crawl_run_id"],
            }

        # Idempotent short-circuit if a prior delivery of this exact task_key already completed
        if existing_audit and existing_audit.get("status") == "completed":
            elapsed_ms = int((time.monotonic() - started_mono) * 1000)
            print(
                f"=== CLOUD TASK SKIPPED [crawl] task_key={payload.task_key} "
                f"already completed (crawl_run_id={existing_audit.get('crawl_run_id')}) ===",
                flush=True,
            )
            return {
                "status": "skipped_already_completed",
                "deduplicated": True,
                "task_key": payload.task_key,
                "crawl_run_id": existing_audit.get("crawl_run_id"),
                "crawl_status": existing_audit.get("crawl_status"),
                "retry_count": x_cloudtasks_taskretrycount,
                "queue_delay_seconds": queue_delay_seconds,
                "execution_duration_ms": elapsed_ms,
            }

        # Staging-only opt-in fault injection for live Cloud Tasks retry verification
        allow_fault_injection = (
            os.getenv("CLOUD_TASKS_ALLOW_FAULT_INJECTION", "false").strip().lower()
            in ("1", "true", "yes")
        )
        if (
            allow_fault_injection
            and payload.simulate_transient_failures > 0
            and x_cloudtasks_taskretrycount < payload.simulate_transient_failures
        ):
            msg = (
                f"Simulated transient crawl failure "
                f"(retry={x_cloudtasks_taskretrycount}, "
                f"configured_failures={payload.simulate_transient_failures})"
            )
            _audit_update(
                "crawl",
                payload.task_key,
                status_value="pending",
                retry_count=x_cloudtasks_taskretrycount,
                error_message=msg,
                crawl_status="failed",
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=msg,
            )

        result = resolved_crawler.crawl_company(
            CrawlRequest(
                company_id=payload.company_id,
                company_name=payload.company_name,
                website=payload.website,
                target_job=payload.target_job,
                max_jobs=payload.max_jobs,
                run_id=payload.run_id,
                blueprint_version=payload.blueprint_version,
                batch_number=payload.batch_number,
                expected_checkpoint=payload.expected_checkpoint,
                batch_page_limit=payload.batch_page_limit,
            ),
            scheduled=True,
        )
        elapsed_ms = int((time.monotonic() - started_mono) * 1000)

        if result.deduplicated:
            return {
                "status": "skipped_already_completed",
                "deduplicated": True,
                "task_key": payload.task_key,
                "crawl_run_id": result.crawl_run_id,
                "crawl_status": result.status,
                "batch_number": result.batch_number,
                "retry_count": x_cloudtasks_taskretrycount,
                "queue_delay_seconds": queue_delay_seconds,
                "execution_duration_ms": elapsed_ms,
            }

        if result.continuation_queued:
            _audit_update(
                "crawl",
                payload.task_key,
                status_value="completed",
                retry_count=x_cloudtasks_taskretrycount,
                crawl_run_id=result.crawl_run_id,
                crawl_status="running",
            )
            return {
                "status": "continued",
                "deduplicated": False,
                "continuation_queued": True,
                "task_key": payload.task_key,
                "crawl_run_id": result.crawl_run_id,
                "crawl_status": result.status,
                "blueprint_version": result.blueprint_version,
                "batch_number": result.batch_number,
                "pages_fetched": result.pages_fetched,
                "stop_reason": result.stop_reason,
                "retry_count": x_cloudtasks_taskretrycount,
                "queue_delay_seconds": queue_delay_seconds,
                "execution_duration_ms": elapsed_ms,
            }

        if result.status == "failed" and result.needs_human_review:
            # The fetcher already exhausted its attempts or rejected an unsafe site.
            # Acknowledge this delivery while retaining a failed audit for review.
            _audit_update(
                "crawl", payload.task_key, status_value="failed",
                retry_count=x_cloudtasks_taskretrycount, error_message=result.error_message,
                crawl_run_id=result.crawl_run_id, crawl_status="needs_human_review",
            )
            return {
                "status": "failed", "needs_human_review": True, "deduplicated": False,
                "task_key": payload.task_key, "crawl_run_id": result.crawl_run_id,
            }

        if result.status == "failed":
            final_attempt = (x_cloudtasks_taskretrycount + 1) >= cfg.max_attempts
            _audit_update(
                "crawl",
                payload.task_key,
                status_value="failed" if final_attempt else "pending",
                retry_count=x_cloudtasks_taskretrycount,
                error_message=result.error_message or "Company crawl failed",
                crawl_run_id=result.crawl_run_id,
                crawl_status=result.status,
            )
            # Return 503 so GCP Cloud Tasks retries with bounded exponential backoff
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=result.error_message or "Company crawl failed; Cloud Tasks will retry",
            )

        _audit_update(
            "crawl",
            payload.task_key,
            status_value="completed",
            retry_count=x_cloudtasks_taskretrycount,
            crawl_run_id=result.crawl_run_id,
            crawl_status=result.status,
        )
        print(
            f"=== CLOUD TASK COMPLETED [crawl] task_key={payload.task_key} "
            f"retry={x_cloudtasks_taskretrycount} discovered={result.discovered_count} "
            f"created={result.created_count} duration_ms={elapsed_ms} ===",
            flush=True,
        )
        return {
            "status": "completed",
            "deduplicated": False,
            "continuation_queued": False,
            "task_key": payload.task_key,
            "crawl_run_id": result.crawl_run_id,
            "crawl_status": result.status,
            "stop_reason": result.stop_reason,
            "pages_fetched": result.pages_fetched,
            "discovered_count": result.discovered_count,
            "created_count": result.created_count,
            "retry_count": x_cloudtasks_taskretrycount,
            "queue_delay_seconds": queue_delay_seconds,
            "execution_duration_ms": elapsed_ms,
        }

    @app.post("/tasks/notification")
    def handle_notification_task(
        payload: NotificationTaskPayload,
        x_cloudtasks_token: Optional[str] = Header(default=None, alias="X-CloudTasks-Token"),
        x_cloudtasks_taskretrycount: int = Header(default=0, alias="X-CloudTasks-TaskRetryCount"),
        x_cloudtasks_taskexecutioncount: Optional[int] = Header(
            default=None, alias="X-CloudTasks-TaskExecutionCount"
        ),
        x_cloudtasks_taskname: Optional[str] = Header(default=None, alias="X-CloudTasks-TaskName"),
        x_cloudtasks_queuename: Optional[str] = Header(default=None, alias="X-CloudTasks-QueueName"),
    ) -> Any:
        """HTTP target invoked by GCP Cloud Tasks jobalerts-notification-queue."""
        _verify_task_token(x_cloudtasks_token)
        started_mono = time.monotonic()
        existing_audit = queue_repo.get_task_by_key("notification", payload.task_key)
        queue_delay_seconds = _compute_queue_delay(existing_audit)
        print(
            f"=== CLOUD TASK RECEIVED [notification] queue={x_cloudtasks_queuename or ct_cfg.notification_queue} "
            f"task_key={payload.task_key} cloud_task={x_cloudtasks_taskname} "
            f"retry={x_cloudtasks_taskretrycount} exec={x_cloudtasks_taskexecutioncount} "
            f"queue_delay_s={queue_delay_seconds} ===",
            flush=True,
        )

        try:
            result = notification_service.send_digest_for_user(
                user_id=payload.user_id,
                digest_key=payload.digest_key,
            )
        except ValueError as exc:
            # Missing user is permanent; acknowledge (202) and record failed so Cloud Tasks won't spin
            _audit_update(
                "notification",
                payload.task_key,
                status_value="failed",
                retry_count=x_cloudtasks_taskretrycount,
                error_message=str(exc),
                delivery_status="failed",
            )
            return PrettyJSONResponse(
                content={"status": "failed_permanent", "detail": str(exc)},
                status_code=status.HTTP_202_ACCEPTED,
            )

        elapsed_ms = int((time.monotonic() - started_mono) * 1000)

        if result.status in ("sent", "skipped_already_sent", "no_new_jobs"):
            _audit_update(
                "notification",
                payload.task_key,
                status_value="completed",
                retry_count=x_cloudtasks_taskretrycount,
                delivery_status=result.status,
            )
            return {
                "status": "completed",
                "task_key": payload.task_key,
                "digest_id": result.digest_id,
                "delivery_status": result.status,
                "job_count": result.job_count,
                "retry_count": x_cloudtasks_taskretrycount,
                "queue_delay_seconds": queue_delay_seconds,
                "execution_duration_ms": elapsed_ms,
            }

        if result.status in ("ambiguous", "skipped_ambiguous"):
            # Do NOT return 5xx on ambiguous send -> prevents Cloud Tasks from blindly double-sending!
            _audit_update(
                "notification",
                payload.task_key,
                status_value="failed",
                retry_count=x_cloudtasks_taskretrycount,
                error_message=result.error_message or "Ambiguous delivery outcome",
                delivery_status=result.status,
            )
            return PrettyJSONResponse(
                content={
                    "status": "ambiguous_stopped",
                    "task_key": payload.task_key,
                    "digest_id": result.digest_id,
                    "delivery_status": result.status,
                },
                status_code=status.HTTP_202_ACCEPTED,
            )

        # Definite email failure -> return 503 so Cloud Tasks retries with backoff
        final_attempt = (x_cloudtasks_taskretrycount + 1) >= cfg.max_attempts
        _audit_update(
            "notification",
            payload.task_key,
            status_value="failed" if final_attempt else "pending",
            retry_count=x_cloudtasks_taskretrycount,
            error_message=result.error_message or "Email delivery failed",
            delivery_status=result.status,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=result.error_message or "Email delivery failed; Cloud Tasks will retry",
        )

    # --- Manual Trigger & Queue Inspection Endpoints ---

    @app.post("/schedule/trigger-crawl")
    @app.post("/api/v1/schedule/trigger-crawl")
    def trigger_crawl(request: TriggerCrawlRequest) -> dict[str, Any]:
        return scheduler.enqueue_scheduled_crawls(
            schedule_date=request.schedule_date,
            max_jobs_per_company=request.max_jobs_per_company,
        )

    @app.post("/schedule/trigger-digest")
    @app.post("/api/v1/schedule/trigger-digest")
    def trigger_digest(request: TriggerDigestRequest) -> dict[str, Any]:
        return scheduler.enqueue_scheduled_digests(
            digest_key=request.digest_key,
            user_id=request.user_id,
        )

    @app.get("/queues/crawl")
    @app.get("/api/v1/queues/crawl")
    def list_crawl_queue(
        status_filter: Optional[str] = Query(default=None, alias="status"),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        return {
            "backend": resolved_dispatcher.backend_name,
            "cloud_tasks_pending": resolved_dispatcher.list_pending_tasks("crawl", limit=limit),
            "execution_history": queue_repo.list_tasks("crawl", status=status_filter, limit=limit),
        }

    @app.get("/queues/notification")
    @app.get("/api/v1/queues/notification")
    def list_notification_queue(
        status_filter: Optional[str] = Query(default=None, alias="status"),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        return {
            "backend": resolved_dispatcher.backend_name,
            "cloud_tasks_pending": resolved_dispatcher.list_pending_tasks(
                "notification", limit=limit
            ),
            "execution_history": queue_repo.list_tasks(
                "notification", status=status_filter, limit=limit
            ),
        }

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
        """Re-enqueue a failed task into GCP Cloud Tasks with a fresh unique retry suffix."""
        existing = queue_repo.get_task(queue_name, task_id)
        if existing is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found in {queue_name}")

        retry_key = f"{existing['task_key']}:requeue-{int(time.time())}"
        created, task_info = resolved_dispatcher.enqueue(
            queue_name, task_key=retry_key, payload=existing["payload"]
        )
        queue_repo.requeue_failed_task(queue_name, task_id, extra_attempts=cfg.max_attempts)
        return {"requeued": created, "cloud_task": task_info}

    @app.get("/schedule/triggers")
    @app.get("/api/v1/schedule/triggers")
    def list_triggers(limit: int = Query(default=30, ge=1, le=200)) -> list[dict[str, Any]]:
        return queue_repo.list_triggers(limit=limit)

    return app


app = create_app()
