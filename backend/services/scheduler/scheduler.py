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


ScheduleMode = Literal["even_odd", "daily", "hourly"]


@dataclass(frozen=True)
class SchedulerConfig:
    mode: ScheduleMode = "even_odd"
    timezone_name: str = "America/New_York"
    crawl_hour: int = 9
    crawl_minute: int = 0
    max_attempts: int = 3
    poll_seconds: int = 15

    @classmethod
    def from_env(cls) -> "SchedulerConfig":
        raw_mode = os.getenv("SCHEDULER_MODE", "even_odd").strip().lower()
        if raw_mode == "hourly":
            mode: ScheduleMode = "hourly"
        elif raw_mode == "daily":
            mode = "daily"
        else:
            mode = "even_odd"
        default_crawl_min = "55" if mode == "hourly" else "0"
        return cls(
            mode=mode,
            timezone_name=os.getenv("SCHEDULER_TIMEZONE", "America/New_York"),
            crawl_hour=int(os.getenv("SCHEDULER_CRAWL_HOUR", "9")),
            crawl_minute=int(os.getenv("SCHEDULER_CRAWL_MINUTE", default_crawl_min)),
            max_attempts=int(os.getenv("QUEUE_MAX_ATTEMPTS", "3")),
            poll_seconds=int(os.getenv("SCHEDULER_POLL_SECONDS", "15")),
        )

    def describe_schedule(self) -> dict[str, str]:
        digest = f"0 1-23/2 * * * ({self.timezone_name}, every odd hour)"
        if self.mode == "even_odd":
            return {
                "mode": "even_odd",
                "crawl": f"0 0-22/2 * * * ({self.timezone_name}, every even hour)",
                "digest": digest,
            }
        if self.mode == "hourly":
            return {
                "mode": "hourly",
                "crawl": f"{self.crawl_minute} * * * * ({self.timezone_name}, every hour at :{self.crawl_minute:02d})",
                "digest": digest,
            }
        return {
            "mode": "daily",
            "crawl": f"{self.crawl_minute} {self.crawl_hour} * * * ({self.timezone_name}, daily at {self.crawl_hour:02d}:{self.crawl_minute:02d})",
            "digest": digest,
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

    def _local_time(self, now: Optional[datetime]) -> datetime:
        dt = now or datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(self.tz)

    def local_window_key(self, now: Optional[datetime] = None) -> str:
        local_dt = self._local_time(now)
        if self.config.mode in ("even_odd", "hourly"):
            return local_dt.strftime("%Y-%m-%d-%H")
        return local_dt.strftime("%Y-%m-%d")

    def enqueue_scheduled_crawls(
        self,
        *,
        schedule_date: Optional[str] = None,
        max_jobs_per_company: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Enqueue one Cloud Task per active Career Site record."""
        window_key = schedule_date or self.local_window_key(now)
        companies = self.sub_repo.list_companies_to_crawl(include_unsubscribed=True)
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
        """Group preferences before dispatch. Workers reload them to honor later edits."""
        resolved_key = digest_key or self._local_time(now).strftime("%Y-%m-%d-%H")
        subscribed = self.sub_repo.digest_user_ids()
        if user_id:
            u = self.user_repo.get_user(user_id)
            users = [u] if (u and u["is_active"]) else []
        else:
            users = self.user_repo.iter_active_users()

        tasks: list[dict[str, Any]] = []
        created_count = 0

        for user in users:
            if user["id"] not in subscribed or not user.get("notification_turned_on", True):
                continue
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
        local_now = self._local_time(now)
        window_key = self.local_window_key(local_now)
        digest_key = local_now.strftime("%Y-%m-%d-%H")
        digest_due = local_now.hour % 2 == 1

        if self.config.mode == "even_odd":
            crawl_due = local_now.hour % 2 == 0
        elif self.config.mode == "hourly":
            crawl_due = local_now.minute >= self.config.crawl_minute
        else:
            crawl_due = (local_now.hour, local_now.minute) >= (
                self.config.crawl_hour,
                self.config.crawl_minute,
            )

        triggered: dict[str, Any] = {
            "backend": self.dispatcher.backend_name,
            "mode": self.config.mode,
            "window_key": window_key,
            "digest_key": digest_key,
            "unix_time": int(local_now.timestamp()),
            "timezone": self.config.timezone_name,
            "crawl_triggered": False,
            "digest_triggered": False,
            "crawl_enqueued": 0,
            "digest_enqueued": 0,
        }

        crawl_trigger_key = f"crawl:{window_key}"
        if crawl_due and not self.queue_repo.has_trigger(crawl_trigger_key):
            res = self.enqueue_scheduled_crawls(schedule_date=window_key, now=local_now)
            self.queue_repo.record_trigger(
                trigger_key=crawl_trigger_key,
                trigger_type="crawl",
                schedule_date=window_key,
                timezone_name=self.config.timezone_name,
                enqueued_count=res["enqueued_new"],
                now=local_now,
            )
            triggered["crawl_triggered"] = True
            triggered["crawl_enqueued"] = res["enqueued_new"]
            print(
                f"=== CLOUD TASKS SCHEDULER [{self.config.mode.upper()} CRAWL] {window_key} "
                f"({self.config.timezone_name}) | enqueued={res['enqueued_new']} ===",
                flush=True,
            )

        digest_trigger_key = f"digest:{digest_key}"
        if digest_due and not self.queue_repo.has_trigger(digest_trigger_key):
            res = self.enqueue_scheduled_digests(digest_key=digest_key, now=local_now)
            self.queue_repo.record_trigger(
                trigger_key=digest_trigger_key,
                trigger_type="digest",
                schedule_date=digest_key,
                timezone_name=self.config.timezone_name,
                enqueued_count=res["enqueued_new"],
                now=local_now,
            )
            triggered["digest_triggered"] = True
            triggered["digest_enqueued"] = res["enqueued_new"]
            print(
                f"=== CLOUD TASKS SCHEDULER [ODD HOUR DIGEST] {digest_key} "
                f"({self.config.timezone_name}) | enqueued={res['enqueued_new']} ===",
                flush=True,
            )

        return triggered
