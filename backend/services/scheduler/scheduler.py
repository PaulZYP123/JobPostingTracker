"""Timezone-aware Cloud Scheduler & durable slot dispatcher enqueueing tasks into GCP Cloud Tasks."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Optional
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from databases.jobs.workflow import CrawlWorkflow
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.service import CrawlerService
from services.notification.service import make_digest_id

from .cloud_tasks_client import CloudTasksDispatcher, QueueName, TaskDispatcher
from .queue_repository import QueueRepository


ScheduleMode = Literal["even_odd", "daily", "hourly"]


@dataclass(frozen=True)
class ScheduleSlot:
    """Canonical local schedule slot derived from a Cloud Scheduler timestamp."""

    slot_key: str
    digest_slot_key: str
    local_dt: datetime
    scheduled_for_unix: int
    timezone_name: str


def derive_schedule_slot(
    scheduled_time: Optional[str | int | float | datetime] = None,
    *,
    timezone_name: str = "America/New_York",
    mode: ScheduleMode = "even_odd",
    now: Optional[datetime] = None,
) -> ScheduleSlot:
    """Derive a deterministic local-hour slot from a scheduled timestamp.

    DST policy (America/New_York):
    - One run per local hour (``YYYY-MM-DD-HH``).
    - Spring-forward: skipped local hours (e.g. 02:00) never produce a slot.
    - Fall-back: repeated local hours (e.g. 01:00 EDT and 01:00 EST) map to the exact same
      ``YYYY-MM-DD-01`` slot key so the second firing deduplicates against the persisted slot.
    """
    tz = ZoneInfo(timezone_name)
    dt: Optional[datetime] = None
    if isinstance(scheduled_time, datetime):
        dt = scheduled_time
    elif isinstance(scheduled_time, (int, float)):
        dt = datetime.fromtimestamp(float(scheduled_time), tz=timezone.utc)
    elif isinstance(scheduled_time, str) and scheduled_time.strip():
        raw = scheduled_time.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
    if dt is None:
        dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone(tz)
    digest_key = local_dt.strftime("%Y-%m-%d-%H")
    slot_key = digest_key if mode in ("even_odd", "hourly") else local_dt.strftime("%Y-%m-%d")
    return ScheduleSlot(
        slot_key=slot_key,
        digest_slot_key=digest_key,
        local_dt=local_dt,
        scheduled_for_unix=int(local_dt.timestamp()),
        timezone_name=timezone_name,
    )


@dataclass(frozen=True)
class SchedulerConfig:
    mode: ScheduleMode = "even_odd"
    timezone_name: str = "America/New_York"
    crawl_hour: int = 9
    crawl_minute: int = 0
    max_attempts: int = 4
    poll_seconds: int = 15
    dispatch_page_size: int = 100
    stale_slot_seconds: int = 300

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
            max_attempts=int(os.getenv("QUEUE_MAX_ATTEMPTS", "4")),
            poll_seconds=int(os.getenv("SCHEDULER_POLL_SECONDS", "15")),
            dispatch_page_size=max(1, int(os.getenv("SCHEDULER_DISPATCH_PAGE_SIZE", "100"))),
            stale_slot_seconds=max(30, int(os.getenv("SCHEDULER_STALE_SLOT_SECONDS", "300"))),
        )

    def describe_schedule(self) -> dict[str, str]:
        digest = f"0 1-23/2 * * * ({self.timezone_name}, every odd hour)"
        recovery = f"*/15 * * * * ({self.timezone_name}, pending-work sweep)"
        if self.mode == "even_odd":
            return {
                "mode": "even_odd",
                "crawl": f"0 0-22/2 * * * ({self.timezone_name}, every even hour)",
                "digest": digest,
                "recovery": recovery,
            }
        if self.mode == "hourly":
            return {
                "mode": "hourly",
                "crawl": f"{self.crawl_minute} * * * * ({self.timezone_name}, every hour at :{self.crawl_minute:02d})",
                "digest": digest,
                "recovery": recovery,
            }
        return {
            "mode": "daily",
            "crawl": f"{self.crawl_minute} {self.crawl_hour} * * * ({self.timezone_name}, daily at {self.crawl_hour:02d}:{self.crawl_minute:02d})",
            "digest": digest,
            "recovery": recovery,
        }


class SchedulerService:
    """Enqueues 1 Cloud Task per company crawl and 1 Cloud Task per opted-in user digest."""

    def __init__(
        self,
        *,
        queue_repo: QueueRepository,
        sub_repo: SubscriptionRepository,
        user_repo: UserRepository,
        dispatcher: Optional[TaskDispatcher] = None,
        config: Optional[SchedulerConfig] = None,
        crawler_service: Optional[CrawlerService] = None,
    ) -> None:
        self.crawler_service = crawler_service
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

    def _browser_queue_enabled(self) -> bool:
        if self.crawler_service is not None and self.crawler_service.browser_queue_enabled:
            return True
        disp_cfg = getattr(self.dispatcher, "config", None)
        if disp_cfg is not None and getattr(disp_cfg, "browser_crawl_queue", ""):
            return True
        return bool(os.getenv("CLOUD_TASKS_CRAWL_BROWSER_QUEUE", "").strip())

    def _browser_company_ids(self) -> set[str]:
        if not self._browser_queue_enabled():
            return set()
        if self.crawler_service is None or not self.crawler_service.repository.config.is_postgres:
            return set()
        return CrawlWorkflow(self.crawler_service.repository.config).list_browser_company_ids()

    def plan_crawl_targets(self) -> list[dict[str, Any]]:
        """Return active companies ordered deterministically by company_id."""
        companies = self.sub_repo.list_companies_to_crawl(include_unsubscribed=True)
        return sorted(companies, key=lambda c: c["company_id"])

    def plan_digest_targets(self, *, user_id: Optional[str] = None) -> list[dict[str, Any]]:
        """Return active, subscribed, opted-in users ordered deterministically by user_id."""
        subscribed = self.sub_repo.digest_user_ids()
        if user_id:
            u = self.user_repo.get_user(user_id)
            candidates = [u] if (u and u["is_active"]) else []
        else:
            candidates = list(self.user_repo.iter_active_users())
        eligible = [
            u
            for u in candidates
            if u["id"] in subscribed and u.get("notification_turned_on", True)
        ]
        return sorted(eligible, key=lambda u: u["id"])

    def _build_crawl_task(
        self,
        comp: dict[str, Any],
        *,
        window_key: str,
        max_jobs_per_company: Optional[int],
        browser_companies: set[str],
    ) -> tuple[QueueName, str, dict[str, Any]]:
        use_browser = comp["company_id"] in browser_companies
        target_queue: QueueName = "crawl_browser" if use_browser else "crawl"
        task_key = f"crawl:{comp['company_id']}:{window_key}"
        payload: dict[str, Any] = {
            "company_id": comp["company_id"],
            "run_id": str(uuid5(NAMESPACE_URL, task_key)),
            "task_type": "crawl_browser" if use_browser else "crawl",
            "discover_blueprint": bool(
                self.crawler_service and self.crawler_service.auto_discover_blueprints
            ),
            "reconcile": bool(self.crawler_service and self.crawler_service.auto_reconcile),
            "company_name": comp["company_name"],
            "website": comp["career_url"],
            "target_job": comp["target_job"],
            "subscriber_count": comp["subscriber_count"],
            "schedule_date": window_key,
        }
        if max_jobs_per_company is not None:
            payload["max_jobs"] = max_jobs_per_company
        return target_queue, task_key, payload

    def dispatch_crawl_slot(
        self,
        *,
        scheduled_time: Optional[str | int | float | datetime] = None,
        schedule_date: Optional[str] = None,
        max_jobs_per_company: Optional[int] = None,
        page_size: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Persist the scheduled crawl slot before dispatch and page deterministically to completion."""
        slot = derive_schedule_slot(
            scheduled_time,
            timezone_name=self.config.timezone_name,
            mode=self.config.mode,
            now=now,
        )
        window_key = schedule_date or slot.slot_key
        trigger_key = f"crawl:{window_key}"

        _, trigger_row = self.queue_repo.begin_trigger_slot(
            trigger_key=trigger_key,
            trigger_type="crawl",
            schedule_date=window_key,
            timezone_name=self.config.timezone_name,
            scheduled_for_unix=slot.scheduled_for_unix,
            now=slot.local_dt,
        )
        if trigger_row.get("status") == "completed":
            return {
                "backend": self.dispatcher.backend_name,
                "slot_key": window_key,
                "schedule_date": window_key,
                "trigger_key": trigger_key,
                "slot_status": "completed",
                "deduplicated": True,
                "companies_considered": int(trigger_row.get("total_considered") or 0),
                "enqueued_new": 0,
                "tasks": [],
            }

        recovering = self.crawler_service.recover_continuations() if self.crawler_service else set()
        companies = self.plan_crawl_targets()
        browser_companies = self._browser_company_ids()
        last_cursor = trigger_row.get("last_cursor")
        remaining = [
            c for c in companies if last_cursor is None or c["company_id"] > str(last_cursor)
        ]

        effective_page = max(1, int(page_size or self.config.dispatch_page_size))
        tasks: list[dict[str, Any]] = []
        created_total = 0
        final_cursor = last_cursor

        for start in range(0, len(remaining), effective_page):
            page = remaining[start : start + effective_page]
            page_created = 0
            last_ok_cursor: Optional[str] = None
            try:
                for comp in page:
                    if comp["company_id"] in recovering:
                        last_ok_cursor = comp["company_id"]
                        continue
                    target_queue, task_key, payload = self._build_crawl_task(
                        comp,
                        window_key=window_key,
                        max_jobs_per_company=max_jobs_per_company,
                        browser_companies=browser_companies,
                    )
                    created, task_info = self.dispatcher.enqueue(
                        target_queue, task_key=task_key, payload=payload
                    )
                    self.queue_repo.enqueue_crawl_task(
                        company_id=comp["company_id"],
                        schedule_date=window_key,
                        payload=payload,
                        max_attempts=self.config.max_attempts,
                        task_key=task_key,
                        now=slot.local_dt,
                    )
                    if created:
                        page_created += 1
                        created_total += 1
                    tasks.append(task_info)
                    last_ok_cursor = comp["company_id"]
            except Exception:
                if last_ok_cursor is not None:
                    self.queue_repo.update_trigger_progress(
                        trigger_key,
                        last_cursor=last_ok_cursor,
                        enqueued_delta=page_created,
                        total_considered=len(companies),
                        now=slot.local_dt,
                    )
                raise
            final_cursor = page[-1]["company_id"]
            self.queue_repo.update_trigger_progress(
                trigger_key,
                last_cursor=final_cursor,
                enqueued_delta=page_created,
                total_considered=len(companies),
                now=slot.local_dt,
            )

        self.queue_repo.complete_trigger_slot(
            trigger_key,
            total_considered=len(companies),
            last_cursor=final_cursor,
            now=slot.local_dt,
        )
        return {
            "backend": self.dispatcher.backend_name,
            "slot_key": window_key,
            "schedule_date": window_key,
            "trigger_key": trigger_key,
            "slot_status": "completed",
            "deduplicated": False,
            "companies_considered": len(companies),
            "enqueued_new": created_total,
            "tasks": tasks,
        }

    def dispatch_digest_slot(
        self,
        *,
        scheduled_time: Optional[str | int | float | datetime] = None,
        digest_key: Optional[str] = None,
        user_id: Optional[str] = None,
        page_size: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Persist the scheduled digest slot before dispatch and page deterministically to completion."""
        slot = derive_schedule_slot(
            scheduled_time,
            timezone_name=self.config.timezone_name,
            mode=self.config.mode,
            now=now,
        )
        resolved_key = digest_key or slot.digest_slot_key
        if user_id:
            res = self.enqueue_scheduled_digests(
                digest_key=resolved_key, user_id=user_id, now=slot.local_dt
            )
            return {
                **res,
                "slot_key": resolved_key,
                "trigger_key": f"digest:{resolved_key}:{user_id}",
                "slot_status": "completed",
                "deduplicated": res["enqueued_new"] == 0 and res["users_considered"] > 0,
            }

        trigger_key = f"digest:{resolved_key}"
        _, trigger_row = self.queue_repo.begin_trigger_slot(
            trigger_key=trigger_key,
            trigger_type="digest",
            schedule_date=resolved_key,
            timezone_name=self.config.timezone_name,
            scheduled_for_unix=slot.scheduled_for_unix,
            now=slot.local_dt,
        )
        if trigger_row.get("status") == "completed":
            return {
                "backend": self.dispatcher.backend_name,
                "slot_key": resolved_key,
                "digest_key": resolved_key,
                "trigger_key": trigger_key,
                "slot_status": "completed",
                "deduplicated": True,
                "users_considered": int(trigger_row.get("total_considered") or 0),
                "enqueued_new": 0,
                "tasks": [],
            }

        users = self.plan_digest_targets()
        last_cursor = trigger_row.get("last_cursor")
        remaining = [u for u in users if last_cursor is None or u["id"] > str(last_cursor)]

        effective_page = max(1, int(page_size or self.config.dispatch_page_size))
        tasks: list[dict[str, Any]] = []
        created_total = 0
        final_cursor = last_cursor

        for start in range(0, len(remaining), effective_page):
            page = remaining[start : start + effective_page]
            page_created = 0
            last_ok_cursor: Optional[str] = None
            try:
                for user in page:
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
                        now=slot.local_dt,
                    )
                    if created:
                        page_created += 1
                        created_total += 1
                    tasks.append(task_info)
                    last_ok_cursor = user["id"]
            except Exception:
                if last_ok_cursor is not None:
                    self.queue_repo.update_trigger_progress(
                        trigger_key,
                        last_cursor=last_ok_cursor,
                        enqueued_delta=page_created,
                        total_considered=len(users),
                        now=slot.local_dt,
                    )
                raise
            final_cursor = page[-1]["id"]
            self.queue_repo.update_trigger_progress(
                trigger_key,
                last_cursor=final_cursor,
                enqueued_delta=page_created,
                total_considered=len(users),
                now=slot.local_dt,
            )

        self.queue_repo.complete_trigger_slot(
            trigger_key,
            total_considered=len(users),
            last_cursor=final_cursor,
            now=slot.local_dt,
        )
        return {
            "backend": self.dispatcher.backend_name,
            "slot_key": resolved_key,
            "digest_key": resolved_key,
            "trigger_key": trigger_key,
            "slot_status": "completed",
            "deduplicated": False,
            "users_considered": len(users),
            "enqueued_new": created_total,
            "tasks": tasks,
        }

    def dispatch_pending_recovery(
        self,
        *,
        scheduled_time: Optional[str | int | float | datetime] = None,
        now: Optional[datetime] = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Sweep unsent continuations, browser handoffs, pending site metadata, and stale dispatch slots."""
        slot = derive_schedule_slot(
            scheduled_time,
            timezone_name=self.config.timezone_name,
            mode=self.config.mode,
            now=now,
        )
        pending_res = (
            self.crawler_service.recover_pending_work(limit=limit)
            if self.crawler_service is not None
            else {
                "company_ids": set(),
                "continuations_recovered": 0,
                "continuations_failed": 0,
                "site_metadata_drained": 0,
            }
        )
        stale_slots = self.queue_repo.list_incomplete_triggers(
            older_than_seconds=self.config.stale_slot_seconds,
            now=slot.local_dt,
            limit=20,
        )
        slots_resumed = 0
        for row in stale_slots:
            if row["trigger_type"] == "crawl":
                self.dispatch_crawl_slot(schedule_date=row["schedule_date"], now=slot.local_dt)
                slots_resumed += 1
            elif row["trigger_type"] == "digest":
                self.dispatch_digest_slot(digest_key=row["schedule_date"], now=slot.local_dt)
                slots_resumed += 1

        return {
            "backend": self.dispatcher.backend_name,
            "slot_key": slot.digest_slot_key,
            "continuations_recovered": int(pending_res["continuations_recovered"]),
            "continuations_failed": int(pending_res["continuations_failed"]),
            "recovered_company_ids": sorted(pending_res["company_ids"]),
            "site_metadata_drained": int(pending_res["site_metadata_drained"]),
            "slots_resumed": slots_resumed,
        }

    def enqueue_scheduled_crawls(
        self,
        *,
        schedule_date: Optional[str] = None,
        max_jobs_per_company: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Enqueue one Cloud Task per active Career Site record."""
        window_key = schedule_date or self.local_window_key(now)
        recovering = self.crawler_service.recover_continuations() if self.crawler_service else set()
        companies = self.plan_crawl_targets()
        browser_companies = self._browser_company_ids()
        tasks: list[dict[str, Any]] = []
        created_count = 0

        for comp in companies:
            if comp["company_id"] in recovering:
                continue
            target_queue, task_key, payload = self._build_crawl_task(
                comp,
                window_key=window_key,
                max_jobs_per_company=max_jobs_per_company,
                browser_companies=browser_companies,
            )
            created, task_info = self.dispatcher.enqueue(
                target_queue, task_key=task_key, payload=payload
            )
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
        users = self.plan_digest_targets(user_id=user_id)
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
        new_window = crawl_due and not self.queue_repo.has_trigger(crawl_trigger_key)
        if self.crawler_service and not new_window:
            self.crawler_service.recover_continuations()
        if new_window:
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


def compare_dispatch_targets(
    v6_scheduler: SchedulerService,
    legacy_scheduler: SchedulerService,
    *,
    slot_key: str = "2026-12-28-00",
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Compare scheduled company IDs and opted-in user IDs between Cloud Scheduler and VM scheduler."""
    v6_companies = sorted(c["company_id"] for c in v6_scheduler.plan_crawl_targets())
    legacy_companies = sorted(
        c["company_id"]
        for c in legacy_scheduler.sub_repo.list_companies_to_crawl(include_unsubscribed=True)
    )

    v6_users = sorted(u["id"] for u in v6_scheduler.plan_digest_targets())
    legacy_sub_ids = legacy_scheduler.sub_repo.digest_user_ids()
    legacy_users = sorted(
        u["id"]
        for u in legacy_scheduler.user_repo.iter_active_users()
        if u["id"] in legacy_sub_ids and u.get("notification_turned_on", True)
    )

    return {
        "slot_key": slot_key,
        "v6_company_ids": v6_companies,
        "legacy_company_ids": legacy_companies,
        "crawl_match": v6_companies == legacy_companies,
        "v6_user_ids": v6_users,
        "legacy_user_ids": legacy_users,
        "digest_match": v6_users == legacy_users,
    }
