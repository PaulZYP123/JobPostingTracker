"""Timezone-aware Scheduler enqueueing tasks into GCP Cloud Tasks (V2 Step 5)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Optional
from zoneinfo import ZoneInfo

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.notification.service import make_digest_id

from .cloud_tasks_client import CloudTasksDispatcher, TaskDispatcher
from .queue_repository import QueueRepository


ScheduleMode = Literal["daily", "hourly"]


@dataclass(frozen=True)
class SchedulerConfig:
    mode: ScheduleMode = "daily"
    timezone_name: str = "America/New_York"
    crawl_hour: int = 9
    crawl_minute: int = 0
    digest_hour: int = 10
    digest_minute: int = 0
    max_attempts: int = 3
    poll_seconds: int = 15

    @classmethod
    def from_env(cls) -> "SchedulerConfig":
        raw_mode = os.getenv("SCHEDULER_MODE", "daily").strip().lower()
        mode: ScheduleMode = "hourly" if raw_mode == "hourly" else "daily"
        default_crawl_min = "55" if mode == "hourly" else "0"
        default_digest_min = "59" if mode == "hourly" else "0"
        return cls(
            mode=mode,
            timezone_name=os.getenv("SCHEDULER_TIMEZONE", "America/New_York"),
            crawl_hour=int(os.getenv("SCHEDULER_CRAWL_HOUR", "9")),
            crawl_minute=int(os.getenv("SCHEDULER_CRAWL_MINUTE", default_crawl_min)),
            digest_hour=int(os.getenv("SCHEDULER_DIGEST_HOUR", "10")),
            digest_minute=int(os.getenv("SCHEDULER_DIGEST_MINUTE", default_digest_min)),
            max_attempts=int(os.getenv("QUEUE_MAX_ATTEMPTS", "3")),
            poll_seconds=int(os.getenv("SCHEDULER_POLL_SECONDS", "15")),
        )

    def describe_schedule(self) -> dict[str, str]:
        if self.mode == "hourly":
            return {
                "mode": "hourly",
                "crawl": f"{self.crawl_minute} * * * * ({self.timezone_name}, every hour at :{self.crawl_minute:02d})",
                "digest": f"{self.digest_minute} * * * * ({self.timezone_name}, every hour at :{self.digest_minute:02d})",
            }
        return {
            "mode": "daily",
            "crawl": f"{self.crawl_minute} {self.crawl_hour} * * * ({self.timezone_name}, daily at {self.crawl_hour:02d}:{self.crawl_minute:02d})",
            "digest": f"{self.digest_minute} {self.digest_hour} * * * ({self.timezone_name}, daily at {self.digest_hour:02d}:{self.digest_minute:02d})",
        }


class SchedulerService:
    """Enqueues 1 Cloud Task per company crawl and 1 Cloud Task per active user digest."""

    def __init__(
        self,
        *,
        queue_repo: QueueRepository,
        sub_repo: SubscriptionRepository,
        user_repo: UserRepository,
        dispatcher: Optional[TaskDispatcher] = None,
        config: Optional[SchedulerConfig] = None,
    ) -> None:
        self.queue_repo = queue_repo
        self.sub_repo = sub_repo
        self.user_repo = user_repo
        self.dispatcher: TaskDispatcher = dispatcher or CloudTasksDispatcher()
        self.config = config or SchedulerConfig.from_env()
        self.tz = ZoneInfo(self.config.timezone_name)

    def local_window_key(self, now: Optional[datetime] = None) -> str:
        dt = now or datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone(self.tz)
        if self.config.mode == "hourly":
            return local_dt.strftime("%Y-%m-%d-%H")
        return local_dt.strftime("%Y-%m-%d")

    def enqueue_scheduled_crawls(
        self,
        *,
        schedule_date: Optional[str] = None,
        max_jobs_per_company: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Enqueue one Cloud Task per subscribed active company."""
        window_key = schedule_date or self.local_window_key(now)
        companies = self.sub_repo.list_companies_to_crawl()
        tasks: list[dict[str, Any]] = []
        created_count = 0

        for comp in companies:
            task_key = f"crawl:{comp['company_id']}:{window_key}"
            payload: dict[str, Any] = {
                "company_id": comp["company_id"],
                "company_name": comp["company_name"],
                "website": comp["career_url"],
                "target_job": comp["target_job"],
                "subscriber_count": comp["subscriber_count"],
                "schedule_date": window_key,
            }
            if max_jobs_per_company is not None:
                payload["max_jobs"] = max_jobs_per_company

            created, task_info = self.dispatcher.enqueue(
                "crawl", task_key=task_key, payload=payload
            )
            # Track enqueued task in lightweight audit table for history & dead-letter visibility
            self.queue_repo.enqueue_crawl_task(
                company_id=comp["company_id"],
                schedule_date=window_key,
                payload=payload,
                max_attempts=self.config.max_attempts,
                task_key=task_key,
                now=now,
            )
            if created:
                created_count += 1
            tasks.append(task_info)

        return {
            "backend": self.dispatcher.backend_name,
            "schedule_date": window_key,
            "companies_considered": len(companies),
            "enqueued_new": created_count,
            "tasks": tasks,
        }

    def enqueue_scheduled_digests(
        self,
        *,
        digest_key: Optional[str] = None,
        user_id: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Enqueue one Cloud Task per active user (paginated via iter_active_users)."""
        resolved_key = digest_key or self.local_window_key(now)
        if user_id:
            u = self.user_repo.get_user(user_id)
            users = [u] if (u and u["is_active"]) else []
        else:
            users = self.user_repo.iter_active_users()

        tasks: list[dict[str, Any]] = []
        created_count = 0

        for user in users:
            digest_id = make_digest_id(user["id"], resolved_key)
            task_key = f"notify:{user['id']}:{resolved_key}"
            payload = {
                "user_id": user["id"],
                "email": user["email"],
                "digest_key": resolved_key,
                "digest_id": digest_id,
            }
            created, task_info = self.dispatcher.enqueue(
                "notification", task_key=task_key, payload=payload
            )
            self.queue_repo.enqueue_notification_task(
                user_id=user["id"],
                digest_key=resolved_key,
                digest_id=digest_id,
                payload=payload,
                max_attempts=self.config.max_attempts,
                task_key=task_key,
                now=now,
            )
            if created:
                created_count += 1
            tasks.append(task_info)

        return {
            "backend": self.dispatcher.backend_name,
            "digest_key": resolved_key,
            "users_considered": len(tasks),
            "enqueued_new": created_count,
            "tasks": tasks,
        }

    def tick(self, now: Optional[datetime] = None) -> dict[str, Any]:
        """Evaluate current time in configured timezone and enqueue Cloud Tasks once per window."""
        utc_now = now or datetime.now(timezone.utc)
        if utc_now.tzinfo is None:
            utc_now = utc_now.replace(tzinfo=timezone.utc)
        local_now = utc_now.astimezone(self.tz)

        if self.config.mode == "hourly":
            window_key = local_now.strftime("%Y-%m-%d-%H")
            crawl_due = local_now.minute >= self.config.crawl_minute
            digest_due = local_now.minute >= self.config.digest_minute
        else:
            window_key = local_now.strftime("%Y-%m-%d")
            crawl_due = (local_now.hour, local_now.minute) >= (
                self.config.crawl_hour,
                self.config.crawl_minute,
            )
            digest_due = (local_now.hour, local_now.minute) >= (
                self.config.digest_hour,
                self.config.digest_minute,
            )

        triggered: dict[str, Any] = {
            "backend": self.dispatcher.backend_name,
            "mode": self.config.mode,
            "window_key": window_key,
            "unix_time": int(utc_now.timestamp()),
            "timezone": self.config.timezone_name,
            "crawl_triggered": False,
            "digest_triggered": False,
            "crawl_enqueued": 0,
            "digest_enqueued": 0,
        }

        crawl_trigger_key = f"crawl:{window_key}"
        if crawl_due and not self.queue_repo.has_trigger(crawl_trigger_key):
            res = self.enqueue_scheduled_crawls(schedule_date=window_key, now=utc_now)
            self.queue_repo.record_trigger(
                trigger_key=crawl_trigger_key,
                trigger_type="crawl",
                schedule_date=window_key,
                timezone_name=self.config.timezone_name,
                enqueued_count=res["enqueued_new"],
                now=utc_now,
            )
            triggered["crawl_triggered"] = True
            triggered["crawl_enqueued"] = res["enqueued_new"]
            print(
                f"=== CLOUD TASKS SCHEDULER [{self.config.mode.upper()} CRAWL] {window_key} "
                f"({self.config.timezone_name}) | enqueued={res['enqueued_new']} ===",
                flush=True,
            )

        digest_trigger_key = f"digest:{window_key}"
        if digest_due and not self.queue_repo.has_trigger(digest_trigger_key):
            res = self.enqueue_scheduled_digests(digest_key=window_key, now=utc_now)
            self.queue_repo.record_trigger(
                trigger_key=digest_trigger_key,
                trigger_type="digest",
                schedule_date=window_key,
                timezone_name=self.config.timezone_name,
                enqueued_count=res["enqueued_new"],
                now=utc_now,
            )
            triggered["digest_triggered"] = True
            triggered["digest_enqueued"] = res["enqueued_new"]
            print(
                f"=== CLOUD TASKS SCHEDULER [{self.config.mode.upper()} DIGEST] {window_key} "
                f"({self.config.timezone_name}) | enqueued={res['enqueued_new']} ===",
                flush=True,
            )

        return triggered
