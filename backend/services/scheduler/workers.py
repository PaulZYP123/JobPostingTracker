"""Independent CrawlWorker and NotificationWorker consuming MySQL queues (V2 Step 5)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from services.crawler.models import CrawlRequest
from services.crawler.service import CrawlerService
from services.notification.service import NotificationService

from .queue_repository import QueueRepository


class CrawlWorker:
    """Consumes company crawl tasks independently with bounded retries and crawl-run tracking."""

    def __init__(
        self,
        *,
        queue_repo: QueueRepository,
        crawler_service: CrawlerService,
        worker_id: Optional[str] = None,
        lease_seconds: int = 300,
        base_backoff_seconds: int = 30,
    ) -> None:
        self.queue_repo = queue_repo
        self.crawler_service = crawler_service
        self.worker_id = worker_id or f"crawl-worker-{uuid.uuid4().hex[:8]}"
        self.lease_seconds = lease_seconds
        self.base_backoff_seconds = base_backoff_seconds

    def process_one(self, *, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
        task = self.queue_repo.claim_next_task(
            "crawl",
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
            now=now,
        )
        if task is None:
            return None

        payload = task["payload"]
        try:
            req = CrawlRequest(
                company_id=payload.get("company_id") or task["company_id"],
                company_name=payload.get("company_name") or [task["company_id"]],
                website=payload["website"],
                target_job=payload.get("target_job") or [],
                max_jobs=payload.get("max_jobs"),
                run_id=payload.get("run_id"),
                blueprint_version=payload.get("blueprint_version"),
                batch_number=payload.get("batch_number", 0),
                expected_checkpoint=payload.get("expected_checkpoint"),
                partial_retry=payload.get("partial_retry", 0),
                batch_page_limit=payload.get("batch_page_limit"),
                **{key: payload[key] for key in ("discover_blueprint", "reconcile") if key in payload},
            )
            result = self.crawler_service.crawl_company(req, scheduled=True)
        except Exception as exc:
            return self.queue_repo.fail_task(
                "crawl",
                task["id"],
                error_message=str(exc),
                retryable=True,
                base_backoff_seconds=self.base_backoff_seconds,
                crawl_status="failed",
                now=now,
            )

        if result.status == "failed":
            return self.queue_repo.fail_task(
                "crawl",
                task["id"],
                error_message=result.error_message or "Company crawl failed",
                retryable=True,
                base_backoff_seconds=self.base_backoff_seconds,
                crawl_run_id=result.crawl_run_id,
                crawl_status=result.status,
                now=now,
            )

        return self.queue_repo.complete_crawl_task(
            task["id"],
            crawl_run_id=result.crawl_run_id,
            crawl_status=result.status,
            now=now,
        )

    def drain(self, *, max_tasks: int = 50, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        processed: list[dict[str, Any]] = []
        for _ in range(max_tasks):
            item = self.process_one(now=now)
            if item is None:
                break
            processed.append(item)
        return processed


class NotificationWorker:
    """Consumes user digest tasks independently without blocking on slow crawls."""

    def __init__(
        self,
        *,
        queue_repo: QueueRepository,
        notification_service: NotificationService,
        worker_id: Optional[str] = None,
        lease_seconds: int = 300,
        base_backoff_seconds: int = 30,
    ) -> None:
        self.queue_repo = queue_repo
        self.notification_service = notification_service
        self.worker_id = worker_id or f"notify-worker-{uuid.uuid4().hex[:8]}"
        self.lease_seconds = lease_seconds
        self.base_backoff_seconds = base_backoff_seconds

    def process_one(self, *, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
        task = self.queue_repo.claim_next_task(
            "notification",
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
            now=now,
        )
        if task is None:
            return None

        try:
            result = self.notification_service.send_digest_for_user(
                user_id=task["user_id"],
                digest_key=task["digest_key"],
            )
        except ValueError as exc:
            # Missing user is non-retryable -> dead-letter immediately
            return self.queue_repo.fail_task(
                "notification",
                task["id"],
                error_message=str(exc),
                retryable=False,
                base_backoff_seconds=self.base_backoff_seconds,
                delivery_status="failed",
                now=now,
            )
        except Exception as exc:
            return self.queue_repo.fail_task(
                "notification",
                task["id"],
                error_message=str(exc),
                retryable=True,
                base_backoff_seconds=self.base_backoff_seconds,
                delivery_status="failed",
                now=now,
            )

        if result.status in ("sent", "skipped_already_sent", "no_new_jobs"):
            return self.queue_repo.complete_notification_task(
                task["id"],
                delivery_status=result.status,
                now=now,
            )

        if result.status in ("ambiguous", "skipped_ambiguous"):
            # Do NOT auto-retry ambiguous outcomes (prevents double email after crash-after-send).
            return self.queue_repo.fail_task(
                "notification",
                task["id"],
                error_message=result.error_message or "Ambiguous delivery outcome; requires review",
                retryable=False,
                base_backoff_seconds=self.base_backoff_seconds,
                delivery_status=result.status,
                now=now,
            )

        # Definite delivery failure -> bounded retry with backoff
        return self.queue_repo.fail_task(
            "notification",
            task["id"],
            error_message=result.error_message or "Email delivery failed",
            retryable=True,
            base_backoff_seconds=self.base_backoff_seconds,
            delivery_status=result.status,
            now=now,
        )

    def drain(self, *, max_tasks: int = 50, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        processed: list[dict[str, Any]] = []
        for _ in range(max_tasks):
            item = self.process_one(now=now)
            if item is None:
                break
            processed.append(item)
        return processed
