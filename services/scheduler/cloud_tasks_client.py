"""GCP Cloud Tasks client wrapper for independent Crawl and Notification queues (V2 Step 5)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Literal, Optional, Protocol

QueueName = Literal["crawl", "notification"]


def sanitize_cloud_task_id(task_key: str) -> str:
    """Convert an arbitrary task_key into a valid Cloud Tasks task ID ([A-Za-z0-9_-], <= 500 chars)."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", task_key.strip()).strip("-")
    if not cleaned:
        cleaned = "task"
    return cleaned[:450]


DEFAULT_CRAWL_DISPATCH_DEADLINE_SECONDS = 300
DEFAULT_NOTIFICATION_DISPATCH_DEADLINE_SECONDS = 120


def _clamp_dispatch_deadline(seconds: int) -> int:
    """Clamp HTTP task dispatch deadline to Cloud Tasks' supported 15s..1800s window."""
    return max(15, min(1800, int(seconds)))


@dataclass(frozen=True)
class CloudTasksConfig:
    project_id: str
    location: str = "us-central1"
    crawl_queue: str = "jobalerts-crawl-queue"
    notification_queue: str = "jobalerts-notification-queue"
    target_base_url: str = "http://34.42.168.179:8003"
    auth_token: str = ""
    crawl_dispatch_deadline_seconds: int = DEFAULT_CRAWL_DISPATCH_DEADLINE_SECONDS
    notification_dispatch_deadline_seconds: int = DEFAULT_NOTIFICATION_DISPATCH_DEADLINE_SECONDS

    @classmethod
    def from_env(cls) -> "CloudTasksConfig":
        return cls(
            project_id=os.getenv("GCP_PROJECT_ID", "jobalerts-vm-7429"),
            location=os.getenv("CLOUD_TASKS_LOCATION", "us-central1"),
            crawl_queue=os.getenv("CLOUD_TASKS_CRAWL_QUEUE", "jobalerts-crawl-queue"),
            notification_queue=os.getenv(
                "CLOUD_TASKS_NOTIFICATION_QUEUE", "jobalerts-notification-queue"
            ),
            target_base_url=os.getenv(
                "CLOUD_TASKS_TARGET_BASE_URL", "http://34.42.168.179:8003"
            ).rstrip("/"),
            auth_token=os.getenv("CLOUD_TASKS_AUTH_TOKEN", ""),
            crawl_dispatch_deadline_seconds=_clamp_dispatch_deadline(
                int(
                    os.getenv(
                        "CLOUD_TASKS_CRAWL_DISPATCH_DEADLINE_SECONDS",
                        str(DEFAULT_CRAWL_DISPATCH_DEADLINE_SECONDS),
                    )
                )
            ),
            notification_dispatch_deadline_seconds=_clamp_dispatch_deadline(
                int(
                    os.getenv(
                        "CLOUD_TASKS_NOTIFICATION_DISPATCH_DEADLINE_SECONDS",
                        str(DEFAULT_NOTIFICATION_DISPATCH_DEADLINE_SECONDS),
                    )
                )
            ),
        )

    def queue_id(self, queue: QueueName) -> str:
        return self.crawl_queue if queue == "crawl" else self.notification_queue

    def target_url(self, queue: QueueName) -> str:
        path = "/tasks/crawl" if queue == "crawl" else "/tasks/notification"
        return f"{self.target_base_url}{path}"

    def dispatch_deadline_seconds(self, queue: QueueName) -> int:
        return _clamp_dispatch_deadline(
            self.crawl_dispatch_deadline_seconds
            if queue == "crawl"
            else self.notification_dispatch_deadline_seconds
        )


class TaskDispatcher(Protocol):
    backend_name: str

    def enqueue(
        self,
        queue: QueueName,
        *,
        task_key: str,
        payload: dict[str, Any],
    ) -> tuple[bool, dict[str, Any]]: ...

    def list_pending_tasks(self, queue: QueueName, *, limit: int = 50) -> list[dict[str, Any]]: ...

    def describe_queue(self, queue: QueueName) -> dict[str, Any]: ...


class CloudTasksDispatcher:
    """Enqueues and inspects real HTTP tasks in Google Cloud Tasks via ADC / VM metadata."""

    backend_name = "gcp_cloud_tasks"

    def __init__(self, config: Optional[CloudTasksConfig] = None) -> None:
        from google.cloud import tasks_v2

        self.config = config or CloudTasksConfig.from_env()
        self._tasks_v2 = tasks_v2
        self._client = tasks_v2.CloudTasksClient()

    def _queue_path(self, queue: QueueName) -> str:
        return self._client.queue_path(
            self.config.project_id,
            self.config.location,
            self.config.queue_id(queue),
        )

    def _task_path(self, queue: QueueName, task_key: str) -> str:
        return self._client.task_path(
            self.config.project_id,
            self.config.location,
            self.config.queue_id(queue),
            sanitize_cloud_task_id(task_key),
        )

    def enqueue(
        self,
        queue: QueueName,
        *,
        task_key: str,
        payload: dict[str, Any],
    ) -> tuple[bool, dict[str, Any]]:
        from google.api_core.exceptions import AlreadyExists

        parent = self._queue_path(queue)
        task_name = self._task_path(queue, task_key)
        target_url = self.config.target_url(queue)

        headers = {"Content-Type": "application/json"}
        if self.config.auth_token:
            headers["X-CloudTasks-Token"] = self.config.auth_token

        body_payload = {**payload, "task_key": task_key}
        deadline_seconds = self.config.dispatch_deadline_seconds(queue)
        task = self._tasks_v2.Task(
            name=task_name,
            dispatch_deadline={"seconds": deadline_seconds},
            http_request=self._tasks_v2.HttpRequest(
                http_method=self._tasks_v2.HttpMethod.POST,
                url=target_url,
                headers=headers,
                body=json.dumps(body_payload, sort_keys=True, ensure_ascii=False).encode("utf-8"),
            ),
        )

        try:
            created_task = self._client.create_task(parent=parent, task=task)
            return True, {
                "backend": self.backend_name,
                "queue": self.config.queue_id(queue),
                "task_key": task_key,
                "cloud_task_name": created_task.name,
                "target_url": target_url,
                "dispatch_deadline_seconds": deadline_seconds,
                "deduplicated": False,
                "payload": body_payload,
            }
        except AlreadyExists:
            return False, {
                "backend": self.backend_name,
                "queue": self.config.queue_id(queue),
                "task_key": task_key,
                "cloud_task_name": task_name,
                "target_url": target_url,
                "dispatch_deadline_seconds": deadline_seconds,
                "deduplicated": True,
                "payload": body_payload,
            }

    def list_pending_tasks(self, queue: QueueName, *, limit: int = 50) -> list[dict[str, Any]]:
        parent = self._queue_path(queue)
        items: list[dict[str, Any]] = []
        for task in self._client.list_tasks(parent=parent):
            items.append(
                {
                    "name": task.name,
                    "dispatch_count": task.dispatch_count,
                    "response_count": task.response_count,
                    "schedule_time": (
                        int(task.schedule_time.timestamp()) if task.schedule_time else None
                    ),
                    "create_time": (
                        int(task.create_time.timestamp()) if task.create_time else None
                    ),
                    "url": task.http_request.url if task.http_request else None,
                }
            )
            if len(items) >= limit:
                break
        return items

    def describe_queue(self, queue: QueueName) -> dict[str, Any]:
        q = self._client.get_queue(name=self._queue_path(queue))
        return {
            "name": q.name,
            "state": self._tasks_v2.Queue.State(q.state).name,
            "max_attempts": q.retry_config.max_attempts if q.retry_config else None,
            "min_backoff": (
                f"{int(q.retry_config.min_backoff.total_seconds())}s"
                if q.retry_config and q.retry_config.min_backoff
                else None
            ),
            "max_backoff": (
                f"{int(q.retry_config.max_backoff.total_seconds())}s"
                if q.retry_config and q.retry_config.max_backoff
                else None
            ),
            "max_doublings": q.retry_config.max_doublings if q.retry_config else None,
            "max_retry_duration": (
                f"{int(q.retry_config.max_retry_duration.total_seconds())}s"
                if q.retry_config
                and q.retry_config.max_retry_duration
                and q.retry_config.max_retry_duration.total_seconds() > 0
                else None
            ),
            "max_concurrent_dispatches": (
                q.rate_limits.max_concurrent_dispatches if q.rate_limits else None
            ),
            "max_dispatches_per_second": (
                q.rate_limits.max_dispatches_per_second if q.rate_limits else None
            ),
            "max_burst_size": (
                q.rate_limits.max_burst_size if q.rate_limits else None
            ),
            "log_sampling_ratio": (
                q.stackdriver_logging_config.sampling_ratio
                if q.stackdriver_logging_config
                else 0.0
            ),
            "dispatch_deadline_seconds": self.config.dispatch_deadline_seconds(queue),
        }


class InMemoryCloudTasksDispatcher:
    """Deterministic Cloud Tasks emulator for pytest (simulates task-name dedupe & bounded retries)."""

    backend_name = "gcp_cloud_tasks_emulator"

    def __init__(self, *, max_attempts: int = 3) -> None:
        self.max_attempts = max_attempts
        self._seen_names: dict[QueueName, set[str]] = {"crawl": set(), "notification": set()}
        self._queues: dict[QueueName, list[dict[str, Any]]] = {"crawl": [], "notification": []}
        self.dead_letter: dict[QueueName, list[dict[str, Any]]] = {"crawl": [], "notification": []}

    def enqueue(
        self,
        queue: QueueName,
        *,
        task_key: str,
        payload: dict[str, Any],
    ) -> tuple[bool, dict[str, Any]]:
        task_id = sanitize_cloud_task_id(task_key)
        task_name = f"projects/test/locations/us-central1/queues/{queue}/tasks/{task_id}"
        body_payload = {**payload, "task_key": task_key}
        if task_name in self._seen_names[queue]:
            return False, {
                "backend": self.backend_name,
                "queue": queue,
                "task_key": task_key,
                "cloud_task_name": task_name,
                "deduplicated": True,
                "payload": body_payload,
            }

        self._seen_names[queue].add(task_name)
        item = {
            "backend": self.backend_name,
            "queue": queue,
            "task_key": task_key,
            "cloud_task_name": task_name,
            "retry_count": 0,
            "deduplicated": False,
            "payload": body_payload,
        }
        self._queues[queue].append(item)
        return True, item

    def pop_next(self, queue: QueueName) -> Optional[dict[str, Any]]:
        if not self._queues[queue]:
            return None
        return self._queues[queue].pop(0)

    def requeue_on_failure(self, queue: QueueName, task: dict[str, Any], error: str) -> str:
        """Simulate Cloud Tasks bounded retry policy: re-enqueue until max_attempts, then dead-letter."""
        next_retry = int(task.get("retry_count", 0)) + 1
        if next_retry < self.max_attempts:
            task["retry_count"] = next_retry
            task["last_error"] = error
            self._queues[queue].append(task)
            return "retrying"
        task["last_error"] = error
        self.dead_letter[queue].append(task)
        return "dead_letter"

    def list_pending_tasks(self, queue: QueueName, *, limit: int = 50) -> list[dict[str, Any]]:
        return list(self._queues[queue][:limit])

    def describe_queue(self, queue: QueueName) -> dict[str, Any]:
        return {
            "name": f"projects/test/locations/us-central1/queues/{queue}",
            "state": "RUNNING",
            "max_attempts": self.max_attempts,
            "pending_count": len(self._queues[queue]),
        }
