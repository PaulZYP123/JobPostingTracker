"""Worker & dispatcher telemetry (cold starts, memory RSS, queue age, DB connections, structured logs)."""
from __future__ import annotations

import json
import logging
import os
import resource
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from databases.db import DatabaseConfig, db_connection_metrics
from services.crawler.rendering import get_browser_metrics


logger = logging.getLogger("jobalerts.cloudrun.workers")

_SENSITIVE_KEY_FRAGMENTS = (
    "token",
    "secret",
    "password",
    "authorization",
    "cookie",
    "api_key",
    "email_body",
    "html_body",
    "text_body",
)


class ColdStartTracker:
    """Tracks whether an incoming request is the first invocation served by this worker instance."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._handled = 0

    def claim_request(self) -> bool:
        with self._lock:
            is_cold = self._handled == 0
            self._handled += 1
            return is_cold

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "requests_handled": self._handled,
                "uptime_seconds": round(max(0.0, time.time() - self._started_at), 3),
            }


def current_rss_mb() -> float:
    """Read current resident memory (MiB) from Linux /proc/self/status, falling back to ru_maxrss."""
    status_file = Path("/proc/self/status")
    try:
        for line in status_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2:
                    return round(int(parts[1]) / 1024.0, 2)
    except OSError:
        pass
    return peak_rss_mb()


def peak_rss_mb(*, children: bool = False) -> float:
    """Return peak RSS in MiB for this process (or child Chromium processes when children=True)."""
    who = resource.RUSAGE_CHILDREN if children else resource.RUSAGE_SELF
    usage = resource.getrusage(who).ru_maxrss
    divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
    return round(float(usage) / divisor, 2)


def compute_queue_age_seconds(
    *,
    task_eta_header: Optional[str] = None,
    audit_created_at: Optional[int] = None,
    now_epoch: Optional[float] = None,
) -> Optional[int]:
    """Compute queue age in seconds from Cloud Tasks X-CloudTasks-TaskETA or audit created_at."""
    now_ts = now_epoch if now_epoch is not None else time.time()
    if task_eta_header:
        try:
            eta_val = float(task_eta_header.strip())
            return max(0, int(now_ts - eta_val))
        except ValueError:
            pass
    if audit_created_at:
        return max(0, int(now_ts) - int(audit_created_at))
    return None


def collect_worker_telemetry(
    *,
    db_config: DatabaseConfig,
    worker_role: str,
    include_browser: bool = False,
) -> dict[str, Any]:
    """Collect process memory, browser concurrency/memory, and DB connection counts."""
    data: dict[str, Any] = {
        "worker_role": worker_role,
        "memory_rss_mb": current_rss_mb(),
        "memory_peak_rss_mb": peak_rss_mb(children=False),
        "db_connections": db_connection_metrics(db_config),
    }
    if include_browser:
        data["browser_peak_rss_mb"] = peak_rss_mb(children=True)
        data["browser_concurrency"] = get_browser_metrics()
    return data


def _sanitize_value(key: str, value: Any) -> Any:
    low = key.lower()
    if any(frag in low for frag in _SENSITIVE_KEY_FRAGMENTS):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _sanitize_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(key, item) for item in value[:20]]
    return value


def emit_structured_log(event: str, **fields: Any) -> None:
    """Emit a single-line JSON log record for Cloud Logging without secrets or email content."""
    payload = {"event": event, "ts": int(time.time())}
    for k, v in fields.items():
        payload[k] = _sanitize_value(k, v)
    record = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    if os.getenv("K_SERVICE"):
        print(record, flush=True)
    else:
        logger.info(record)
