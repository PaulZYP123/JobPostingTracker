"""Workday's public career site and CXS listing API."""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from databases.normalization import normalize_url_key
from .utils import normalize_url


HOST = re.compile(r"([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com")
RECRUITING_HOST = re.compile(r"wd\d+\.myworkdaysite\.com")
LOCALE = re.compile(r"[a-z]{2,3}-[a-z]{2}", re.I)
PAGE_SIZE = 20


def resolve_board(host: str, segments: list[str]) -> tuple[str, str, dict[str, str]] | None:
    match = HOST.fullmatch(host)
    recruiting = RECRUITING_HOST.fullmatch(host)
    if not (match or recruiting) or not segments:
        return None
    if LOCALE.fullmatch(segments[0]):
        segments = segments[1:]
    if segments[:2] == ["wday", "cxs"]:
        if len(segments) < 4 or (match and segments[2].lower() != match[1]):
            return None
        tenant, site = segments[2:4]
    elif recruiting:
        if len(segments) < 3 or segments[0] != "recruiting":
            return None
        tenant, site = segments[1:3]
    elif match and segments and segments[0] not in {"job", "wday"}:
        tenant, site = match[1], segments[0]
    else:
        return None
    if not re.fullmatch(r"[\w-]+", tenant) or not re.fullmatch(r"[\w-][\w.-]*", site):
        return None
    return "workday", site, {"host": host, "tenant": tenant}


def board_url(host: str, tenant: str, site: str) -> str:
    if RECRUITING_HOST.fullmatch(host):
        return f"https://{host}/recruiting/{tenant}/{site}"
    return f"https://{host}/{site}"


def normalize_posting_url(url: str) -> str:
    """Match equivalent and localized posting URLs via shared normalization rules."""
    return normalize_url_key(url)

def _retry_delay(header: str | None, attempt: int) -> float:
    if header:
        if header.isdigit():
            return float(header)
        try:
            when = parsedate_to_datetime(header)
            return max(0, (when - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    return 2**attempt


def fetch_page(client: httpx.Client, endpoint: str, offset: int) -> tuple[int, list]:
    body = {"appliedFacets": {}, "limit": PAGE_SIZE, "offset": offset, "searchText": ""}
    for attempt in range(3):
        response = client.post(endpoint, json=body, headers={"Accept": "application/json"})
        if response.status_code != 429 or attempt == 2:
            break
        delay = _retry_delay(response.headers.get("Retry-After"), attempt)
        if delay > 30:  # Leave long waits to the next scheduled attempt.
            break
        time.sleep(delay)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("jobPostings"), list):
        raise ValueError("Invalid Workday jobPostings")
    # Only the first page reliably reports the total. Later pages often return zero.
    total = data.get("total", 0 if offset else None)
    if type(total) is not int or total < 0:
        raise ValueError("Invalid Workday total")
    return total, data["jobPostings"]


def posting_url(board_url: str, item: dict[str, Any]) -> str:
    path = item.get("externalPath")
    if not isinstance(path, str) or not path.startswith("/job/"):
        raise ValueError("Missing or invalid Workday externalPath")
    parts = urlparse(path).path.split("/")
    if not parts[-1] or ".." in parts or len(board_url + path) > 2048:
        raise ValueError("Invalid Workday posting path")
    return normalize_url(board_url + path)


def requisition_id(item: dict[str, Any]) -> str | None:
    explicit = item.get("jobReqId") or item.get("id")
    if isinstance(explicit, (str, int)) and explicit:
        return str(explicit)
    # bulletFields can also contain labels such as "Spotlight Job".
    slug = urlparse(item.get("externalPath", "")).path.rsplit("/", 1)[-1]
    if "_" in slug:
        return slug.rsplit("_", 1)[-1] or None
    fields = item.get("bulletFields")
    if isinstance(fields, list):
        for field in fields:
            if isinstance(field, str) and re.fullmatch(r"[\w-]*\d[\w-]*", field):
                return field
    return None
