"""FastAPI Cloud Scheduler Dispatcher & GCP Cloud Tasks HTTP Push Workers (V6 Task 11)."""

from __future__ import annotations

import hmac
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, Optional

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
from .oidc_auth import BearerTokenVerifier, GoogleOIDCVerifier, OIDCAuthError
from .queue_repository import QueueRepository
from .scheduler import SchedulerConfig, SchedulerService
from .telemetry import (
    ColdStartTracker,
    collect_worker_telemetry,
    compute_queue_age_seconds,
    emit_structured_log,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTBOX_DIR = Path("/tmp/outbox") if os.getenv("K_SERVICE") else REPO_ROOT / "services" / "notification" / "outbox"
if os.getenv("PYTHON_DOTENV_DISABLED", "").strip().lower() not in ("1", "true", "yes"):
    load_dotenv(REPO_ROOT / ".env")

ServiceRole = Literal["all", "dispatcher", "crawl_http", "crawl_browser", "notification"]


class PrettyJSONResponse(Response):
    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return (json.dumps(content, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


class TriggerCrawlRequest(BaseModel):
    schedule_date: Optional[str] = None
    scheduled_time: Optional[str] = None
    max_jobs_per_company: Optional[int] = Field(default=None, ge=1, le=500)


class TriggerDigestRequest(BaseModel):
    digest_key: Optional[str] = None
    scheduled_time: Optional[str] = None
    user_id: Optional[str] = None


class TriggerRecoveryRequest(BaseModel):
    scheduled_time: Optional[str] = None
    limit: int = Field(default=50, ge=1, le=500)


class CrawlTaskPayload(BaseModel):
    task_key: str
    company_id: str
    company_name: list[str]
    website: str
    target_job: list[str] = Field(default_factory=list)
    schedule_date: Optional[str] = None
    max_jobs: Optional[int] = None
    simulate_transient_failures: int = Field(default=0, ge=0, le=5)
    task_type: str = "crawl"
    discover_blueprint: bool = False
    reconcile: bool = False
    run_id: Optional[str] = None
    blueprint_version: Optional[int] = None
    batch_number: int = Field(default=0, ge=0)
    expected_checkpoint: Optional[dict[str, Any]] = None
    partial_retry: int = Field(default=0, ge=0, le=2)
    batch_page_limit: Optional[int] = Field(default=None, ge=1, le=100)


class NotificationTaskPayload(BaseModel):
    task_key: str
    user_id: str
    digest_key: str
    digest_id: Optional[str] = None
    email: Optional[str] = None


def _resolve_service_role(explicit: Optional[ServiceRole]) -> ServiceRole:
    raw = (explicit or os.getenv("SERVICE_ROLE", "all")).strip().lower()
    if raw in ("all", "dispatcher", "crawl_http", "crawl_browser", "notification"):
        return raw  # type: ignore[return-value]
    raise ValueError(f"Unsupported SERVICE_ROLE: {raw!r}")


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
    start_background_loops: Optional[bool] = None,
    service_role: Optional[ServiceRole] = None,
    scheduler_oidc_verifier: Optional[BearerTokenVerifier] = None,
    crawl_oidc_verifier: Optional[BearerTokenVerifier] = None,
    browser_oidc_verifier: Optional[BearerTokenVerifier] = None,
    notification_oidc_verifier: Optional[BearerTokenVerifier] = None,
) -> FastAPI:
    role = _resolve_service_role(service_role)
    cfg = scheduler_config or SchedulerConfig.from_env()
    ct_cfg = cloud_tasks_config or CloudTasksConfig.from_env()
    job_repo = JobRepository(config=job_config)
    user_repo = UserRepository(config=user_config)
    sub_repo = SubscriptionRepository(config=sub_config)
    queue_repo = QueueRepository(config=queue_config)
    provider = email_provider or build_default_provider(DEFAULT_OUTBOX_DIR)
    resolved_dispatcher: TaskDispatcher = dispatcher or CloudTasksDispatcher(config=ct_cfg)

    allow_browser_override: Optional[bool] = None
    if role == "crawl_http":
        allow_browser_override = False
    elif role == "crawl_browser":
        allow_browser_override = True

    browser_queue_flag: Optional[bool] = None
    if ct_cfg.browser_crawl_queue:
        browser_queue_flag = True

    resolved_crawler = crawler_service or CrawlerService(
        repository=job_repo,
        sub_repo=sub_repo,
        dispatcher=resolved_dispatcher,
        auto_discover_blueprints=(
            True if job_repo.config.is_postgres and "CRAWLER_AUTO_DISCOVER_BLUEPRINTS" not in os.environ else None
        ),
        auto_reconcile=(
            True if job_repo.config.is_postgres and "CRAWLER_AUTO_RECONCILE" not in os.environ else None
        ),
        allow_browser=allow_browser_override,
        browser_queue_enabled=browser_queue_flag,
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
        crawler_service=resolved_crawler,
        config=cfg,
    )

    if start_background_loops is None:
        disable_loop = (
            role != "all"
            or os.getenv("SCHEDULER_DISABLE_BACKGROUND_LOOP", "false").strip().lower() in ("1", "true", "yes")
            or os.getenv("SCHEDULER_TRIGGER_MODE", "").strip().lower() == "cloud_scheduler"
        )
        effective_bg_loops = not disable_loop
    else:
        effective_bg_loops = bool(start_background_loops) and role == "all"

    sched_verifier: Optional[BearerTokenVerifier] = (
        scheduler_oidc_verifier
        or GoogleOIDCVerifier.from_env(
            audience_env="SCHEDULER_OIDC_AUDIENCE",
            service_account_env="SCHEDULER_OIDC_SERVICE_ACCOUNT",
            fallback_audience_env="DISPATCHER_URL",
        )
    )
    crawl_verifier: Optional[BearerTokenVerifier] = (
        crawl_oidc_verifier
        or GoogleOIDCVerifier.from_env(
            audience_env="CRAWL_OIDC_AUDIENCE",
            service_account_env="CRAWL_OIDC_SERVICE_ACCOUNT",
            fallback_audience_env="CLOUD_TASKS_CRAWL_OIDC_AUDIENCE",
            fallback_service_account_env="CLOUD_TASKS_CRAWL_OIDC_SERVICE_ACCOUNT",
        )
    )
    browser_verifier: Optional[BearerTokenVerifier] = (
        browser_oidc_verifier
        or GoogleOIDCVerifier.from_env(
            audience_env="CRAWL_BROWSER_OIDC_AUDIENCE",
            service_account_env="CRAWL_BROWSER_OIDC_SERVICE_ACCOUNT",
            fallback_audience_env="CLOUD_TASKS_CRAWL_BROWSER_OIDC_AUDIENCE",
            fallback_service_account_env="CLOUD_TASKS_CRAWL_BROWSER_OIDC_SERVICE_ACCOUNT",
        )
    )
    notify_verifier: Optional[BearerTokenVerifier] = (
        notification_oidc_verifier
        or GoogleOIDCVerifier.from_env(
            audience_env="NOTIFICATION_OIDC_AUDIENCE",
            service_account_env="NOTIFICATION_OIDC_SERVICE_ACCOUNT",
            fallback_audience_env="CLOUD_TASKS_NOTIFICATION_OIDC_AUDIENCE",
            fallback_service_account_env="CLOUD_TASKS_NOTIFICATION_OIDC_SERVICE_ACCOUNT",
        )
    )

    cold_tracker = ColdStartTracker()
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
        if effective_bg_loops:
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
        title=f"JobPostingTracker Cloud Scheduler & Workers ({role})",
        version="6.11.0-cloudrun",
        description="Cloud Scheduler dispatcher and Cloud Tasks OIDC HTTP/Chromium/Notification workers.",
        default_response_class=PrettyJSONResponse,
        lifespan=lifespan,
    )
    app.state.scheduler = scheduler
    app.state.queue_repo = queue_repo
    app.state.dispatcher = resolved_dispatcher
    app.state.notification_service = notification_service
    app.state.service_role = role

    def _verify_shared_token(token: Optional[str]) -> None:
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

    def _verify_scheduler_oidc(authorization: Optional[str]) -> dict[str, Any]:
        if sched_verifier is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Cloud Scheduler OIDC verifier is not configured; unauthorized dispatch rejected",
            )
        try:
            return sched_verifier.verify_bearer_token(authorization)
        except OIDCAuthError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(exc),
            ) from exc

    def _verify_task_auth(
        target: Literal["crawl", "notification"],
        *,
        authorization: Optional[str],
        legacy_token: Optional[str],
    ) -> None:
        if target == "crawl":
            verifier = browser_verifier if role == "crawl_browser" else crawl_verifier
        else:
            verifier = notify_verifier

        if ct_cfg.auth_mode == "oidc":
            if verifier is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="OIDC auth required but verifier is not configured",
                )
            try:
                verifier.verify_bearer_token(authorization)
                return
            except OIDCAuthError as exc:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail=str(exc),
                ) from exc

        if ct_cfg.auth_mode == "hybrid":
            if authorization and authorization.strip().lower().startswith("bearer "):
                if verifier is None:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="OIDC verifier is not configured",
                    )
                try:
                    verifier.verify_bearer_token(authorization)
                    return
                except OIDCAuthError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail=str(exc),
                    ) from exc
            _verify_shared_token(legacy_token)
            return

        _verify_shared_token(legacy_token)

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
        """Keep queue audit table synced with Cloud Tasks push dispatch outcomes (Unix timestamps)."""
        table = "crawl_tasks" if queue in ("crawl", "crawl_browser") else "notification_tasks"
        from databases.jobs.repository import utc_now_unix

        ts = utc_now_unix()
        completed_ts = ts if status_value == "completed" else None
        with queue_repo._connect() as conn:
            with conn.cursor() as cur:
                if queue in ("crawl", "crawl_browser"):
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
        queue_list: list[QueueName] = ["crawl", "notification"]
        if ct_cfg.browser_crawl_queue:
            queue_list.append("crawl_browser")
        for q in queue_list:
            try:
                cloud_queues[q] = resolved_dispatcher.describe_queue(q)
            except Exception as exc:
                cloud_queues[q] = {"error": str(exc)}

        return {
            "status": "ok",
            "service": "scheduler",
            "service_role": role,
            "auth_mode": ct_cfg.auth_mode,
            "queue_backend": resolved_dispatcher.backend_name,
            "timezone": cfg.timezone_name,
            "schedule": cfg.describe_schedule(),
            "background_scheduler_enabled": effective_bg_loops,
            "allow_browser": resolved_crawler.allow_browser,
            "email_provider": getattr(provider, "name", "custom"),
            "cloud_tasks_queues": cloud_queues,
            "instance_stats": cold_tracker.snapshot(),
            "telemetry": collect_worker_telemetry(
                db_config=job_repo.config,
                worker_role=role,
                include_browser=(role == "crawl_browser"),
            ),
            "audit_stats": {
                "crawl": queue_repo.queue_stats("crawl"),
                "notification": queue_repo.queue_stats("notification"),
            },
        }

    # --- Cloud Scheduler Authenticated HTTP Dispatch Endpoints ---

    if role in ("dispatcher", "all"):

        @app.post("/scheduler/dispatch/crawl")
        def dispatch_scheduled_crawl(
            request: Optional[TriggerCrawlRequest] = None,
            authorization: Optional[str] = Header(default=None, alias="Authorization"),
            x_cloudscheduler_scheduletime: Optional[str] = Header(
                default=None, alias="X-CloudScheduler-ScheduleTime"
            ),
            x_cloudscheduler_jobname: Optional[str] = Header(
                default=None, alias="X-CloudScheduler-JobName"
            ),
        ) -> dict[str, Any]:
            """Authenticated Cloud Scheduler target for even-hour crawls (America/New_York)."""
            _verify_scheduler_oidc(authorization)
            is_cold = cold_tracker.claim_request()
            started_mono = time.monotonic()
            req = request or TriggerCrawlRequest()
            sched_ts = req.scheduled_time or x_cloudscheduler_scheduletime
            try:
                res = scheduler.dispatch_crawl_slot(
                    scheduled_time=sched_ts,
                    schedule_date=req.schedule_date,
                    max_jobs_per_company=req.max_jobs_per_company,
                )
            except Exception as exc:
                emit_structured_log(
                    "scheduler_crawl_dispatch_failed",
                    worker_role=role,
                    job_name=x_cloudscheduler_jobname,
                    scheduled_time=sched_ts,
                    cold_start=is_cold,
                    error=str(exc),
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"Crawl slot dispatch interrupted; Cloud Scheduler will retry: {exc}",
                ) from exc

            elapsed_ms = int((time.monotonic() - started_mono) * 1000)
            telemetry = collect_worker_telemetry(db_config=queue_repo.config, worker_role=role)
            emit_structured_log(
                "scheduler_crawl_dispatched",
                worker_role=role,
                job_name=x_cloudscheduler_jobname,
                slot_key=res["slot_key"],
                trigger_key=res["trigger_key"],
                deduplicated=res["deduplicated"],
                enqueued_new=res["enqueued_new"],
                companies_considered=res["companies_considered"],
                cold_start=is_cold,
                execution_duration_ms=elapsed_ms,
                telemetry=telemetry,
            )
            return {
                **res,
                "worker_role": role,
                "cold_start": is_cold,
                "execution_duration_ms": elapsed_ms,
                "telemetry": telemetry,
            }

        @app.post("/scheduler/dispatch/digest")
        def dispatch_scheduled_digest(
            request: Optional[TriggerDigestRequest] = None,
            authorization: Optional[str] = Header(default=None, alias="Authorization"),
            x_cloudscheduler_scheduletime: Optional[str] = Header(
                default=None, alias="X-CloudScheduler-ScheduleTime"
            ),
            x_cloudscheduler_jobname: Optional[str] = Header(
                default=None, alias="X-CloudScheduler-JobName"
            ),
        ) -> dict[str, Any]:
            """Authenticated Cloud Scheduler target for odd-hour digests (America/New_York)."""
            _verify_scheduler_oidc(authorization)
            is_cold = cold_tracker.claim_request()
            started_mono = time.monotonic()
            req = request or TriggerDigestRequest()
            sched_ts = req.scheduled_time or x_cloudscheduler_scheduletime
            try:
                res = scheduler.dispatch_digest_slot(
                    scheduled_time=sched_ts,
                    digest_key=req.digest_key,
                    user_id=req.user_id,
                )
            except Exception as exc:
                emit_structured_log(
                    "scheduler_digest_dispatch_failed",
                    worker_role=role,
                    job_name=x_cloudscheduler_jobname,
                    scheduled_time=sched_ts,
                    cold_start=is_cold,
                    error=str(exc),
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"Digest slot dispatch interrupted; Cloud Scheduler will retry: {exc}",
                ) from exc

            elapsed_ms = int((time.monotonic() - started_mono) * 1000)
            telemetry = collect_worker_telemetry(db_config=queue_repo.config, worker_role=role)
            emit_structured_log(
                "scheduler_digest_dispatched",
                worker_role=role,
                job_name=x_cloudscheduler_jobname,
                slot_key=res["slot_key"],
                trigger_key=res["trigger_key"],
                deduplicated=res["deduplicated"],
                enqueued_new=res["enqueued_new"],
                users_considered=res["users_considered"],
                cold_start=is_cold,
                execution_duration_ms=elapsed_ms,
                telemetry=telemetry,
            )
            return {
                **res,
                "worker_role": role,
                "cold_start": is_cold,
                "execution_duration_ms": elapsed_ms,
                "telemetry": telemetry,
            }

        @app.post("/scheduler/dispatch/recovery")
        def dispatch_pending_recovery(
            request: Optional[TriggerRecoveryRequest] = None,
            authorization: Optional[str] = Header(default=None, alias="Authorization"),
            x_cloudscheduler_scheduletime: Optional[str] = Header(
                default=None, alias="X-CloudScheduler-ScheduleTime"
            ),
            x_cloudscheduler_jobname: Optional[str] = Header(
                default=None, alias="X-CloudScheduler-JobName"
            ),
        ) -> dict[str, Any]:
            """Authenticated Cloud Scheduler target for pending-work recovery sweep."""
            _verify_scheduler_oidc(authorization)
            is_cold = cold_tracker.claim_request()
            started_mono = time.monotonic()
            req = request or TriggerRecoveryRequest()
            sched_ts = req.scheduled_time or x_cloudscheduler_scheduletime
            res = scheduler.dispatch_pending_recovery(
                scheduled_time=sched_ts,
                limit=req.limit,
            )
            elapsed_ms = int((time.monotonic() - started_mono) * 1000)
            telemetry = collect_worker_telemetry(db_config=job_repo.config, worker_role=role)
            emit_structured_log(
                "scheduler_recovery_completed",
                worker_role=role,
                job_name=x_cloudscheduler_jobname,
                slot_key=res["slot_key"],
                continuations_recovered=res["continuations_recovered"],
                site_metadata_drained=res["site_metadata_drained"],
                slots_resumed=res["slots_resumed"],
                cold_start=is_cold,
                execution_duration_ms=elapsed_ms,
                telemetry=telemetry,
            )
            return {
                **res,
                "worker_role": role,
                "cold_start": is_cold,
                "execution_duration_ms": elapsed_ms,
                "telemetry": telemetry,
            }

    # --- GCP Cloud Tasks HTTP Push Endpoints ---

    if role in ("crawl_http", "crawl_browser", "all"):

        def _handle_crawl_impl(
            payload: CrawlTaskPayload,
            authorization: Optional[str],
            x_cloudtasks_token: Optional[str],
            x_cloudtasks_taskretrycount: int,
            x_cloudtasks_taskexecutioncount: Optional[int],
            x_cloudtasks_taskname: Optional[str],
            x_cloudtasks_queuename: Optional[str],
            x_cloudtasks_tasketa: Optional[str],
        ) -> dict[str, Any]:
            _verify_task_auth(
                "crawl", authorization=authorization, legacy_token=x_cloudtasks_token
            )
            is_cold = cold_tracker.claim_request()
            started_mono = time.monotonic()
            existing_audit = queue_repo.get_task_by_key("crawl", payload.task_key)
            # A positive Cloud Tasks retry duration can outlast the attempt limit.
            if role != "all" and existing_audit and (
                existing_audit["status"] == "failed" and existing_audit["attempts"] >= cfg.max_attempts
            ):
                return {"status": "failed", "task_key": payload.task_key, "retry_exhausted": True}
            queue_delay_seconds = compute_queue_age_seconds(
                task_eta_header=x_cloudtasks_tasketa,
                audit_created_at=existing_audit.get("created_at") if existing_audit else None,
            )

            emit_structured_log(
                "cloud_task_crawl_received",
                worker_role=role,
                queue=x_cloudtasks_queuename or ct_cfg.crawl_queue,
                task_key=payload.task_key,
                run_id=payload.run_id,
                company_id=payload.company_id,
                cloud_task=x_cloudtasks_taskname,
                retry_count=x_cloudtasks_taskretrycount,
                exec_count=x_cloudtasks_taskexecutioncount,
                queue_delay_seconds=queue_delay_seconds,
                cold_start=is_cold,
            )

            if (
                existing_audit
                and existing_audit["status"] == "failed"
                and existing_audit["crawl_status"] == "needs_human_review"
            ):
                telemetry = collect_worker_telemetry(
                    db_config=job_repo.config,
                    worker_role=role,
                    include_browser=(role == "crawl_browser"),
                )
                return {
                    "status": "failed",
                    "needs_human_review": True,
                    "deduplicated": True,
                    "task_key": payload.task_key,
                    "crawl_run_id": existing_audit["crawl_run_id"],
                    "worker_role": role,
                    "cold_start": is_cold,
                    "queue_delay_seconds": queue_delay_seconds,
                    "telemetry": telemetry,
                }

            # Idempotent short-circuit if a prior delivery of this exact task_key already completed
            if existing_audit and existing_audit.get("status") == "completed":
                elapsed_ms = int((time.monotonic() - started_mono) * 1000)
                telemetry = collect_worker_telemetry(
                    db_config=job_repo.config,
                    worker_role=role,
                    include_browser=(role == "crawl_browser"),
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
                    "worker_role": role,
                    "cold_start": is_cold,
                    "telemetry": telemetry,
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
                final_attempt = (x_cloudtasks_taskretrycount + 1) >= cfg.max_attempts
                _audit_update(
                    "crawl",
                    payload.task_key,
                    status_value="failed" if final_attempt else "pending",
                    retry_count=x_cloudtasks_taskretrycount,
                    error_message=msg,
                    crawl_status="failed",
                )
                if final_attempt and role != "all":
                    return {"status": "failed", "task_key": payload.task_key, "retry_exhausted": True}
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
                    **payload.model_dump(include={"discover_blueprint", "reconcile"}, exclude_unset=True),
                    blueprint_version=payload.blueprint_version,
                    batch_number=payload.batch_number,
                    expected_checkpoint=payload.expected_checkpoint,
                    partial_retry=payload.partial_retry,
                    batch_page_limit=payload.batch_page_limit,
                ),
                scheduled=True,
            )
            elapsed_ms = int((time.monotonic() - started_mono) * 1000)
            telemetry = collect_worker_telemetry(
                db_config=job_repo.config,
                worker_role=role,
                include_browser=(role == "crawl_browser"),
            )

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
                    "worker_role": role,
                    "cold_start": is_cold,
                    "telemetry": telemetry,
                }

            if result.continuation_queued:
                audit_crawl_status = (
                    "handed_off_browser" if result.stop_reason == "browser_handoff" else "running"
                )
                _audit_update(
                    "crawl",
                    payload.task_key,
                    status_value="completed",
                    retry_count=x_cloudtasks_taskretrycount,
                    crawl_run_id=result.crawl_run_id,
                    crawl_status=audit_crawl_status,
                )
                emit_structured_log(
                    "cloud_task_crawl_continued",
                    worker_role=role,
                    task_key=payload.task_key,
                    run_id=result.crawl_run_id,
                    company_id=payload.company_id,
                    stop_reason=result.stop_reason,
                    batch_number=result.batch_number,
                    cold_start=is_cold,
                    queue_delay_seconds=queue_delay_seconds,
                    execution_duration_ms=elapsed_ms,
                    telemetry=telemetry,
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
                    "worker_role": role,
                    "cold_start": is_cold,
                    "telemetry": telemetry,
                }

            if result.status == "failed" and result.needs_human_review:
                _audit_update(
                    "crawl",
                    payload.task_key,
                    status_value="failed",
                    retry_count=x_cloudtasks_taskretrycount,
                    error_message=result.error_message,
                    crawl_run_id=result.crawl_run_id,
                    crawl_status="needs_human_review",
                )
                emit_structured_log(
                    "cloud_task_crawl_human_review",
                    worker_role=role,
                    task_key=payload.task_key,
                    run_id=result.crawl_run_id,
                    company_id=payload.company_id,
                    error=result.error_message,
                    cold_start=is_cold,
                    telemetry=telemetry,
                )
                return {
                    "status": "failed",
                    "needs_human_review": True,
                    "deduplicated": False,
                    "task_key": payload.task_key,
                    "crawl_run_id": result.crawl_run_id,
                    "worker_role": role,
                    "cold_start": is_cold,
                    "queue_delay_seconds": queue_delay_seconds,
                    "execution_duration_ms": elapsed_ms,
                    "telemetry": telemetry,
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
                emit_structured_log(
                    "cloud_task_crawl_failed",
                    worker_role=role,
                    task_key=payload.task_key,
                    run_id=result.crawl_run_id,
                    company_id=payload.company_id,
                    retry_count=x_cloudtasks_taskretrycount,
                    final_attempt=final_attempt,
                    error=result.error_message,
                    cold_start=is_cold,
                    telemetry=telemetry,
                )
                if final_attempt and role != "all":
                    return {"status": "failed", "task_key": payload.task_key, "retry_exhausted": True}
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
            emit_structured_log(
                "cloud_task_crawl_completed",
                worker_role=role,
                task_key=payload.task_key,
                run_id=result.crawl_run_id,
                company_id=payload.company_id,
                crawl_status=result.status,
                discovered_count=result.discovered_count,
                created_count=result.created_count,
                retry_count=x_cloudtasks_taskretrycount,
                queue_delay_seconds=queue_delay_seconds,
                execution_duration_ms=elapsed_ms,
                cold_start=is_cold,
                telemetry=telemetry,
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
                "worker_role": role,
                "cold_start": is_cold,
                "telemetry": telemetry,
            }

        @app.post("/tasks/crawl")
        def handle_crawl_task(
            payload: CrawlTaskPayload,
            authorization: Optional[str] = Header(default=None, alias="Authorization"),
            x_cloudtasks_token: Optional[str] = Header(default=None, alias="X-CloudTasks-Token"),
            x_cloudtasks_taskretrycount: int = Header(default=0, alias="X-CloudTasks-TaskRetryCount"),
            x_cloudtasks_taskexecutioncount: Optional[int] = Header(
                default=None, alias="X-CloudTasks-TaskExecutionCount"
            ),
            x_cloudtasks_taskname: Optional[str] = Header(default=None, alias="X-CloudTasks-TaskName"),
            x_cloudtasks_queuename: Optional[str] = Header(default=None, alias="X-CloudTasks-QueueName"),
            x_cloudtasks_tasketa: Optional[str] = Header(default=None, alias="X-CloudTasks-TaskETA"),
        ) -> dict[str, Any]:
            """HTTP target invoked by GCP Cloud Tasks crawl queues."""
            return _handle_crawl_impl(
                payload,
                authorization,
                x_cloudtasks_token,
                x_cloudtasks_taskretrycount,
                x_cloudtasks_taskexecutioncount,
                x_cloudtasks_taskname,
                x_cloudtasks_queuename,
                x_cloudtasks_tasketa,
            )

        if role in ("crawl_browser", "all"):

            @app.post("/tasks/crawl-browser")
            def handle_crawl_browser_task(
                payload: CrawlTaskPayload,
                authorization: Optional[str] = Header(default=None, alias="Authorization"),
                x_cloudtasks_token: Optional[str] = Header(default=None, alias="X-CloudTasks-Token"),
                x_cloudtasks_taskretrycount: int = Header(default=0, alias="X-CloudTasks-TaskRetryCount"),
                x_cloudtasks_taskexecutioncount: Optional[int] = Header(
                    default=None, alias="X-CloudTasks-TaskExecutionCount"
                ),
                x_cloudtasks_taskname: Optional[str] = Header(default=None, alias="X-CloudTasks-TaskName"),
                x_cloudtasks_queuename: Optional[str] = Header(default=None, alias="X-CloudTasks-QueueName"),
                x_cloudtasks_tasketa: Optional[str] = Header(default=None, alias="X-CloudTasks-TaskETA"),
            ) -> dict[str, Any]:
                """Alias endpoint for browser-crawl queue push deliveries."""
                return _handle_crawl_impl(
                    payload,
                    authorization,
                    x_cloudtasks_token,
                    x_cloudtasks_taskretrycount,
                    x_cloudtasks_taskexecutioncount,
                    x_cloudtasks_taskname,
                    x_cloudtasks_queuename,
                    x_cloudtasks_tasketa,
                )

    if role in ("notification", "all"):

        @app.post("/tasks/notification")
        def handle_notification_task(
            payload: NotificationTaskPayload,
            authorization: Optional[str] = Header(default=None, alias="Authorization"),
            x_cloudtasks_token: Optional[str] = Header(default=None, alias="X-CloudTasks-Token"),
            x_cloudtasks_taskretrycount: int = Header(default=0, alias="X-CloudTasks-TaskRetryCount"),
            x_cloudtasks_taskexecutioncount: Optional[int] = Header(
                default=None, alias="X-CloudTasks-TaskExecutionCount"
            ),
            x_cloudtasks_taskname: Optional[str] = Header(default=None, alias="X-CloudTasks-TaskName"),
            x_cloudtasks_queuename: Optional[str] = Header(default=None, alias="X-CloudTasks-QueueName"),
            x_cloudtasks_tasketa: Optional[str] = Header(default=None, alias="X-CloudTasks-TaskETA"),
        ) -> Any:
            """HTTP target invoked by GCP Cloud Tasks jobalerts-notification-queue."""
            _verify_task_auth(
                "notification", authorization=authorization, legacy_token=x_cloudtasks_token
            )
            is_cold = cold_tracker.claim_request()
            started_mono = time.monotonic()
            existing_audit = queue_repo.get_task_by_key("notification", payload.task_key)
            # A positive Cloud Tasks retry duration can outlast the attempt limit.
            if role != "all" and existing_audit and (
                existing_audit["status"] == "failed" and existing_audit["attempts"] >= cfg.max_attempts
            ):
                return {"status": "failed", "task_key": payload.task_key, "retry_exhausted": True}
            queue_delay_seconds = compute_queue_age_seconds(
                task_eta_header=x_cloudtasks_tasketa,
                audit_created_at=existing_audit.get("created_at") if existing_audit else None,
            )
            emit_structured_log(
                "cloud_task_notification_received",
                worker_role=role,
                queue=x_cloudtasks_queuename or ct_cfg.notification_queue,
                task_key=payload.task_key,
                user_id=payload.user_id,
                digest_key=payload.digest_key,
                cloud_task=x_cloudtasks_taskname,
                retry_count=x_cloudtasks_taskretrycount,
                exec_count=x_cloudtasks_taskexecutioncount,
                queue_delay_seconds=queue_delay_seconds,
                cold_start=is_cold,
            )

            try:
                result = notification_service.send_digest_for_user(
                    user_id=payload.user_id,
                    digest_key=payload.digest_key,
                )
            except ValueError as exc:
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
            telemetry = collect_worker_telemetry(db_config=user_repo.config, worker_role=role)

            if result.status in ("sent", "skipped_already_sent", "no_new_jobs"):
                _audit_update(
                    "notification",
                    payload.task_key,
                    status_value="completed",
                    retry_count=x_cloudtasks_taskretrycount,
                    delivery_status=result.status,
                )
                emit_structured_log(
                    "cloud_task_notification_completed",
                    worker_role=role,
                    task_key=payload.task_key,
                    digest_id=result.digest_id,
                    delivery_status=result.status,
                    job_count=result.job_count,
                    retry_count=x_cloudtasks_taskretrycount,
                    queue_delay_seconds=queue_delay_seconds,
                    execution_duration_ms=elapsed_ms,
                    cold_start=is_cold,
                    telemetry=telemetry,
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
                    "worker_role": role,
                    "cold_start": is_cold,
                    "telemetry": telemetry,
                }

            if result.status in ("ambiguous", "skipped_ambiguous"):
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
                        "worker_role": role,
                        "cold_start": is_cold,
                        "telemetry": telemetry,
                    },
                    status_code=status.HTTP_202_ACCEPTED,
                )

            final_attempt = (x_cloudtasks_taskretrycount + 1) >= cfg.max_attempts
            _audit_update(
                "notification",
                payload.task_key,
                status_value="failed" if final_attempt else "pending",
                retry_count=x_cloudtasks_taskretrycount,
                error_message=result.error_message or "Email delivery failed",
                delivery_status=result.status,
            )
            if final_attempt and role != "all":
                return {"status": "failed", "task_key": payload.task_key, "retry_exhausted": True}
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=result.error_message or "Email delivery failed; Cloud Tasks will retry",
            )

    # --- Legacy V2-V5 Manual Trigger & Queue Inspection Endpoints (role == "all") ---

    if role == "all":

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
                raise HTTPException(
                    status_code=404, detail=f"Task {task_id} not found in {queue_name}"
                )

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
