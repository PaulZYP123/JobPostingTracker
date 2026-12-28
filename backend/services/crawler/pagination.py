"""Resumable pagination, loop detection, missing-rule discovery, and Redis checkpoints (V6 Task 4)."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import threading
from typing import Any, Optional, Protocol
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from services.site_access import SiteAccessError, UnsafeDestination
from .utils import normalize_url_key
from .blueprints import Blueprint, PaginationConfig, execute, fetch_page_request

DEFAULT_CHECKPOINT_PREFIX = "jobalerts:crawl:checkpoint:"
DEFAULT_CHECKPOINT_TTL_SECONDS = 3600
DISCOVERY_MAX_RETRIES = 3


class PaginationCheckpointStore(Protocol):
    def key(self, run_id: str) -> str: ...
    def save(self, run_id: str, state: dict[str, Any]) -> None: ...
    def load(self, run_id: str) -> Optional[dict[str, Any]]: ...
    def delete(self, run_id: str) -> None: ...


class RedisPaginationCheckpointStore:
    """Stores temporary per-run pagination checkpoints (next request & seen IDs) in Redis with TTL."""

    def __init__(
        self,
        redis_client: Any,
        *,
        key_prefix: str = DEFAULT_CHECKPOINT_PREFIX,
        ttl_seconds: int = DEFAULT_CHECKPOINT_TTL_SECONDS,
    ) -> None:
        self._redis = redis_client
        self._prefix = key_prefix
        self._ttl = max(1, int(ttl_seconds))

    @classmethod
    def from_url(
        cls,
        redis_url: str,
        *,
        key_prefix: str = DEFAULT_CHECKPOINT_PREFIX,
        ttl_seconds: int = DEFAULT_CHECKPOINT_TTL_SECONDS,
    ) -> "RedisPaginationCheckpointStore":
        import redis

        client = redis.Redis.from_url(redis_url, decode_responses=True)
        return cls(client, key_prefix=key_prefix, ttl_seconds=ttl_seconds)

    def key(self, run_id: str) -> str:
        return f"{self._prefix}{run_id}"

    def save(self, run_id: str, state: dict[str, Any]) -> None:
        self._redis.set(self.key(run_id), json.dumps(state, sort_keys=True, ensure_ascii=False), ex=self._ttl)

    def load(self, run_id: str) -> Optional[dict[str, Any]]:
        raw = self._redis.get(self.key(run_id))
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def delete(self, run_id: str) -> None:
        self._redis.delete(self.key(run_id))


class InMemoryPaginationCheckpointStore:
    """In-memory checkpoint fallback when Redis is not configured."""

    def __init__(self, *, key_prefix: str = DEFAULT_CHECKPOINT_PREFIX) -> None:
        self._prefix = key_prefix
        self._lock = threading.Lock()
        self._store: dict[str, str] = {}

    def key(self, run_id: str) -> str:
        return f"{self._prefix}{run_id}"

    def save(self, run_id: str, state: dict[str, Any]) -> None:
        with self._lock:
            self._store[self.key(run_id)] = json.dumps(state, sort_keys=True, ensure_ascii=False)

    def load(self, run_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            raw = self._store.get(self.key(run_id))
        return json.loads(raw) if raw is not None else None

    def delete(self, run_id: str) -> None:
        with self._lock:
            self._store.pop(self.key(run_id), None)


def build_default_checkpoint_store() -> PaginationCheckpointStore:
    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url:
        try:
            store = RedisPaginationCheckpointStore.from_url(redis_url)
            store._redis.ping()
            return store
        except Exception:
            pass
    return InMemoryPaginationCheckpointStore()


@dataclass
class PaginationBatchResult:
    batch_jobs: list[dict[str, Any]] = field(default_factory=list)
    source_evidence: dict[str, Any] = field(default_factory=dict)
    reported_total: Optional[int] = None
    paging_controls: dict[str, Any] = field(default_factory=dict)
    pages_fetched: int = 0
    total_pages_fetched: int = 0
    stop_reason: str = "exhausted"
    next_request: Optional[dict[str, Any]] = None
    checkpoint_payload: Optional[dict[str, Any]] = None
    needs_human_review: bool = False
    error_message: Optional[str] = None

    def apply_cap(self, maximum: Optional[int], prior_count: int = 0, already_capped: bool = False) -> bool:
        """Apply a run-wide budget, retaining truncation across Redis and SQL handoffs."""
        capped = already_capped
        if maximum is not None:
            remaining = max(0, maximum - prior_count)
            capped |= len(self.batch_jobs) > remaining
            del self.batch_jobs[remaining:]
        if capped and self.next_request is not None:
            self.next_request["capped"] = True
        return capped


def _set_query_param(url: str, param: str, value: Any) -> str:
    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != param]
    pairs.append((param, str(value)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), ""))


def _request_fingerprint(req: dict[str, Any]) -> str:
    method = req.get("method", "GET").upper()
    url = req["url"]
    body = req.get("body")
    body_key = json.dumps(body, sort_keys=True, ensure_ascii=False) if body is not None else ""
    return f"{method} {url} {body_key}".strip()


def _is_url_like(value: Any) -> bool:
    return isinstance(value, str) and value.strip().startswith(("http://", "https://", "/", "?"))


def _merge_new_jobs(
    page_jobs: list[dict[str, Any]],
    seen_ids: set[str],
    seen_urls: set[str],
) -> list[dict[str, Any]]:
    new_jobs: list[dict[str, Any]] = []
    for job in page_jobs:
        url = job["canonical_url"]
        jid = job.get("source_job_id")
        if url in seen_urls or (jid is not None and str(jid) in seen_ids):
            continue
        seen_urls.add(url)
        if jid is not None:
            seen_ids.add(str(jid))
        new_jobs.append(job)
    return new_jobs


def _initial_pagination(rule: Blueprint, page1: dict[str, Any]) -> Optional[dict[str, Any]]:
    if rule.pagination is not None:
        if rule.pagination.mode == "discover":
            return None
        return rule.pagination.model_dump(mode="json")
    ev = page1["source_evidence"]
    if rule.type == "ats_api":
        provider = ev.get("provider")
        if provider == "workday":
            return {"mode": "offset", "param": "offset", "start": 0, "step": 20, "location": "body", "cursor_path": None}
        if provider == "smartrecruiters":
            return {"mode": "offset", "param": "offset", "start": 0, "step": 100, "location": "query", "cursor_path": None}
        return None
    nxt = page1["paging_controls"].get("next")
    if _is_url_like(nxt):
        return {"mode": "next_link", "param": None, "start": 1, "step": 1, "location": "query", "cursor_path": None}
    return None


def _compute_next_request(
    *,
    rule: Blueprint,
    paging: dict[str, Any],
    base_url: str,
    last_url: str,
    last_req: dict[str, Any],
    last_page_count: int,
    paging_controls: dict[str, Any],
    reported_total: Optional[int],
    total_seen: int,
    board_info: Optional[dict[str, Any]],
) -> tuple[Optional[dict[str, Any]], Optional[str], Optional[str]]:
    """Return (next_request, stop_reason_override, error_message)."""
    mode = paging["mode"]
    param = paging.get("param")
    step = int(paging.get("step") or 1)
    location = paging.get("location") or "query"

    if mode == "next_link":
        raw_next = paging_controls.get("next")
        if not raw_next or not isinstance(raw_next, str) or not raw_next.strip():
            return None, "exhausted", None
        try:
            resolved = rule.scoped(urljoin(last_url, raw_next.strip()))
        except (ValueError, SiteAccessError) as exc:
            return None, "failed_fetch", str(exc)
        return {"method": "GET", "url": resolved, "mode": "next_link"}, None, None

    if mode == "cursor":
        cursor = paging_controls.get("next")
        if cursor in (None, ""):
            return None, "exhausted", None
        cursor_str = str(cursor)
        if location == "body":
            body = dict(last_req.get("body") or {})
            body[param] = cursor_str
            return {"method": "POST", "url": base_url, "body": body, "mode": "cursor", "cursor": cursor_str}, None, None
        next_url = _set_query_param(base_url, param, cursor_str)
        return {"method": "GET", "url": next_url, "mode": "cursor", "cursor": cursor_str}, None, None

    if mode == "offset":
        if reported_total is not None and total_seen >= reported_total:
            return None, "exhausted", None
        current_offset = int(last_req.get("offset", paging.get("start", 0)))
        increment = last_page_count if last_page_count > 0 else step
        next_offset = current_offset + increment
        if reported_total is not None and next_offset >= reported_total:
            return None, "exhausted", None
        if board_info and board_info.get("provider") == "workday":
            return {
                "method": "POST",
                "url": base_url,
                "body": {"offset": next_offset},
                "offset": next_offset,
                "mode": "offset",
                **board_info,
            }, None, None
        if location == "body":
            body = dict(last_req.get("body") or {})
            body[param] = next_offset
            return {"method": "POST", "url": base_url, "body": body, "offset": next_offset, "mode": "offset"}, None, None
        next_url = _set_query_param(base_url, param, next_offset)
        req: dict[str, Any] = {"method": "GET", "url": next_url, "offset": next_offset, "mode": "offset"}
        if board_info:
            req.update(board_info)
        return req, None, None

    # mode == "page"
    if reported_total is not None and total_seen >= reported_total:
        return None, "exhausted", None
    current_page = int(last_req.get("page", paging.get("start", 1)))
    next_page = current_page + step
    if location == "body":
        body = dict(last_req.get("body") or {})
        body[param] = next_page
        return {"method": "POST", "url": base_url, "body": body, "page": next_page, "mode": "page"}, None, None
    next_url = _set_query_param(base_url, param, next_page)
    return {"method": "GET", "url": next_url, "page": next_page, "mode": "page"}, None, None


def _discover_pagination(
    *,
    rule: Blueprint,
    base_url: str,
    site_url: str,
    page1_count: int,
    paging_controls: dict[str, Any],
    seen_ids: set[str],
    seen_urls: set[str],
    client: httpx.Client,
    prefetched_responses: Optional[dict[str, httpx.Response]] = None,
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], Optional[dict[str, Any]], list[dict[str, Any]]]:
    """Probe up to 3 candidate paging parameters and verify page 2 yields new job IDs."""
    opaque_cursor = paging_controls.get("next")
    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    if opaque_cursor not in (None, "") and not _is_url_like(opaque_cursor):
        tok = str(opaque_cursor)
        for param in ("cursor", "after", "page_token"):
            cfg = PaginationConfig(mode="cursor", param=param).model_dump(mode="json")
            req = {"method": "GET", "url": _set_query_param(base_url, param, tok), "mode": "cursor", "cursor": tok}
            candidates.append((cfg, req))
    else:
        step = max(1, page1_count)
        existing_qs = dict(parse_qsl(urlsplit(base_url).query, keep_blank_values=True))
        candidates = []
        if "start" in existing_qs and existing_qs["start"].isdecimal():
            start_val = int(existing_qs["start"])
            candidates.append(
                (
                    PaginationConfig(mode="offset", param="start", start=start_val, step=step).model_dump(mode="json"),
                    {
                        "method": "GET",
                        "url": _set_query_param(base_url, "start", start_val + step),
                        "mode": "offset",
                        "offset": start_val + step,
                    },
                )
            )
        candidates.extend([
            (
                PaginationConfig(mode="page", param="page", start=1, step=1).model_dump(mode="json"),
                {"method": "GET", "url": _set_query_param(base_url, "page", 2), "mode": "page", "page": 2},
            ),
            (
                PaginationConfig(mode="offset", param="offset", start=0, step=step).model_dump(mode="json"),
                {"method": "GET", "url": _set_query_param(base_url, "offset", step), "mode": "offset", "offset": step},
            ),
            (
                PaginationConfig(mode="page", param="p", start=1, step=1).model_dump(mode="json"),
                {"method": "GET", "url": _set_query_param(base_url, "p", 2), "mode": "page", "page": 2},
            ),
        ])

    for cfg, req in candidates[:DISCOVERY_MAX_RETRIES]:
        try:
            page_out = fetch_page_request(
                rule, req, client, site_url=site_url, prefetched_responses=prefetched_responses
            )
        except (SiteAccessError, httpx.HTTPError, ValueError, KeyError, TypeError):
            continue
        probe_ids = set(seen_ids)
        probe_urls = set(seen_urls)
        new_jobs = _merge_new_jobs(page_out["staged_jobs"], probe_ids, probe_urls)
        if new_jobs:
            seen_ids.update(probe_ids)
            seen_urls.update(probe_urls)
            return cfg, req, page_out, new_jobs
    return None, None, None, []


def run_paginated_batch(
    *,
    rule: Blueprint,
    website: str,
    client: httpx.Client,
    run_id: str,
    company_id: str,
    blueprint_version: int,
    batch_number: int = 0,
    expected_checkpoint: Optional[dict[str, Any]] = None,
    redis_checkpoint: Optional[dict[str, Any]] = None,
    prior_staged_jobs: Optional[list[dict[str, Any]]] = None,
    batch_page_limit: int = 10,
    discover_pagination: bool = False,
    initial_response: Optional[httpx.Response] = None,
    prefetched_responses: Optional[dict[str, httpx.Response]] = None,
) -> PaginationBatchResult:
    """Execute one bounded pagination batch, producing either a checkpoint or terminal stop reason."""
    limit = max(1, int(batch_page_limit))
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    visited_requests: list[str] = []
    visited_cursors: list[str] = []
    batch_jobs: list[dict[str, Any]] = []
    discovered_rule: Optional[dict[str, Any]] = None

    # Compare raw rows before pagination removes duplicate IDs or URLs.
    by_url = {}
    by_id = {}

    def inspect_rows(rows):
        for row in rows:
            url = normalize_url_key(row["canonical_url"]) or row["canonical_url"]
            jid = row.get("source_job_id")
            previous = by_url.setdefault(url, row)
            if jid is not None and by_id.setdefault(str(jid), url) != url:
                return f"conflicting_duplicate_data: ID {jid} has multiple URLs"
            for key in ("title", "source_job_id", "location", "employment_type", "department", "posted_at", "description_snippet"):
                old, new = previous.get(key), row.get(key)
                if old and new and " ".join(str(old).split()) != " ".join(str(new).split()):
                    return f"conflicting_duplicate_data: {url} differs in {key}"
        return None

    def inspect_page(page):
        nonlocal reported_total
        total = page["reported_total"]
        if reported_total is None:
            reported_total = total
        elif total is not None and reported_total != total:
            evidence["conflict"] = f"conflicting_total: {reported_total} vs {total}"
        conflict = inspect_rows(page["staged_jobs"])
        if conflict:
            evidence["conflict"] = conflict

    inspect_rows(prior_staged_jobs or [])
    for job in prior_staged_jobs or []:
        if job.get("canonical_url"):
            seen_urls.add(job["canonical_url"])
        if job.get("source_job_id") is not None:
            seen_ids.add(str(job["source_job_id"]))

    if batch_number == 0:
        first = execute(
            rule, website, client,
            initial_response=initial_response,
            prefetched_responses=prefetched_responses,
        )
        evidence = dict(first["source_evidence"])
        base_url = evidence["url"]
        last_url = base_url
        site_url = evidence.get("site_url", website)
        reported_total = first["reported_total"]
        inspect_page(first)
        controls = dict(first["paging_controls"])
        board_info = (
            {"provider": evidence["provider"], "board": evidence["board"], "board_extra": evidence.get("board_extra") or {}}
            if evidence.get("provider")
            else None
        )
        first_req: dict[str, Any] = {"method": "POST" if (board_info and board_info["provider"] == "workday") else "GET", "url": base_url}
        if board_info and board_info["provider"] == "workday":
            first_req["body"] = {"offset": 0}
            first_req["offset"] = 0
        visited_requests.append(_request_fingerprint(first_req))
        new_jobs = _merge_new_jobs(first["staged_jobs"], seen_ids, seen_urls)
        batch_jobs.extend(new_jobs)
        batch_pages = 1
        total_pages = 1
        last_req = first_req
        last_page_count = len(first["staged_jobs"])
        active_paging = _initial_pagination(rule, first)

        # Single-page source types or explicit empty boards never paginate
        if rule.type in ("empty_only", "feed") or (rule.max_pages == 1 and not active_paging):
            evidence["pagination"] = {
                "stop_reason": "exhausted", "pages_fetched": total_pages,
                "batch_number": batch_number, "discovered_rule": None,
            }
            return PaginationBatchResult(
                batch_jobs=batch_jobs, source_evidence=evidence, reported_total=reported_total,
                paging_controls=controls, pages_fetched=batch_pages, total_pages_fetched=total_pages,
                stop_reason="exhausted",
            )
    else:
        # Rebuild visited requests from page one if Redis lost this batch.
        state = redis_checkpoint or {}
        expected = expected_checkpoint or {}
        if (state.get("run_id") != run_id or state.get("company_id") != company_id
                or state.get("blueprint_version") != blueprint_version
                or state.get("batch_number") != batch_number
                or state.get("pages_fetched") != expected.get("pages_fetched")
                or state.get("next_request") != expected
                or (not expected.get("capped") and (
                    set(state.get("seen_urls", [])) != seen_urls
                    or set(state.get("seen_ids", [])) != seen_ids))):
            pages = expected.get("pages_fetched")
            if not isinstance(pages, int) or not 0 < pages < rule.max_pages:
                raise ValueError("Missing or invalid durable pagination boundary")
            replay = run_paginated_batch(
                rule=rule, website=website, client=client, run_id=run_id,
                company_id=company_id, blueprint_version=blueprint_version,
                batch_page_limit=pages, discover_pagination=discover_pagination,
                prefetched_responses=prefetched_responses,
            )
            state = replay.checkpoint_payload or {}
            replay_rows = replay.batch_jobs
            if expected.get("capped"):
                replay_rows = replay_rows[:len(prior_staged_jobs or [])]

            def identities(rows):
                return {(row["canonical_url"], row.get("source_job_id")) for row in rows}

            if (not state or state["pages_fetched"] != pages
                    or any(expected.get(k) != v for k, v in state["next_request"].items())
                    or state.get("reported_total") != expected.get("reported_total")
                    or identities(replay_rows) != identities(prior_staged_jobs or [])
                    or inspect_rows(replay_rows)):
                return PaginationBatchResult(
                    source_evidence={"conflict": "Checkpoint replay could not verify prior pages"},
                    stop_reason="conflicting_data", pages_fetched=replay.pages_fetched,
                    total_pages_fetched=replay.total_pages_fetched,
                    needs_human_review=replay.needs_human_review,
                )
        seen_ids.update(str(i) for i in state.get("seen_ids") or [])
        seen_urls.update(state.get("seen_urls") or [])
        visited_requests = list(state.get("visited_requests") or [])
        visited_cursors = list(state.get("visited_cursors") or [])
        total_pages = int(state.get("pages_fetched") or 0)
        reported_total = state.get("reported_total")
        discovered_rule = state.get("discovered_rule")
        active_paging = state.get("active_paging")
        base_url = state.get("base_url") or website
        site_url = state.get("site_url") or website
        board_info = state.get("board_info")
        resume_req = expected_checkpoint or state.get("next_request")
        if not resume_req or not resume_req.get("url"):
            raise ValueError("Missing continuation request checkpoint")
        if active_paging is None and resume_req.get("mode"):
            active_paging = {
                "mode": resume_req["mode"],
                "param": resume_req.get("param"),
                "start": resume_req.get("start", 1),
                "step": resume_req.get("step", 1),
                "location": "body" if resume_req.get("method") == "POST" else "query",
                "cursor_path": resume_req.get("cursor_path"),
            }
        last_url = resume_req["url"]

        evidence = {"url": base_url, "site_url": site_url, "type": rule.type,
                    "rendered": rule.render, "max_pages": rule.max_pages}
        if board_info:
            evidence.update(board=board_info["board"], provider=board_info["provider"],
                            board_extra=board_info.get("board_extra") or {})

        # Guard against replaying an already-visited cursor or request
        if resume_req.get("cursor") and str(resume_req["cursor"]) in visited_cursors:
            evidence["pagination"] = {
                "stop_reason": "repeated_cursor", "pages_fetched": total_pages,
                "batch_number": batch_number, "discovered_rule": discovered_rule,
            }
            return PaginationBatchResult(
                batch_jobs=[], source_evidence=evidence, reported_total=reported_total,
                paging_controls={}, pages_fetched=0, total_pages_fetched=total_pages,
                stop_reason="repeated_cursor",
            )
        fp = _request_fingerprint(resume_req)
        if fp in visited_requests:
            evidence["pagination"] = {
                "stop_reason": "repeated_request", "pages_fetched": total_pages,
                "batch_number": batch_number, "discovered_rule": discovered_rule,
            }
            return PaginationBatchResult(
                batch_jobs=[], source_evidence=evidence, reported_total=reported_total,
                paging_controls={}, pages_fetched=0, total_pages_fetched=total_pages,
                stop_reason="repeated_request",
            )

        if resume_req.get("cursor"):
            visited_cursors.append(str(resume_req["cursor"]))
        visited_requests.append(fp)

        try:
            page_out = fetch_page_request(
                rule, resume_req, client, site_url=site_url, prefetched_responses=prefetched_responses
            )
        except (SiteAccessError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            evidence["pagination"] = {
                "stop_reason": "failed_fetch", "pages_fetched": total_pages,
                "batch_number": batch_number, "discovered_rule": discovered_rule,
            }
            return PaginationBatchResult(
                batch_jobs=[], source_evidence=evidence, reported_total=reported_total,
                paging_controls={}, pages_fetched=0, total_pages_fetched=total_pages,
                stop_reason="failed_fetch", error_message=str(exc),
                needs_human_review=isinstance(exc, UnsafeDestination),
            )

        batch_pages = 1
        total_pages += 1
        last_url = page_out["source_evidence"].get("url") or resume_req["url"]
        controls = dict(page_out["paging_controls"])
        inspect_page(page_out)
        last_req = resume_req
        last_page_count = len(page_out["staged_jobs"])
        if last_page_count == 0:
            stop = "duplicate_page" if (reported_total is not None and len(seen_urls) < reported_total) else "exhausted"
            evidence["pagination"] = {
                "stop_reason": stop, "pages_fetched": total_pages,
                "batch_number": batch_number, "discovered_rule": discovered_rule,
            }
            return PaginationBatchResult(
                batch_jobs=[], source_evidence=evidence, reported_total=reported_total,
                paging_controls=controls, pages_fetched=batch_pages, total_pages_fetched=total_pages,
                stop_reason=stop,
            )
        new_jobs = _merge_new_jobs(page_out["staged_jobs"], seen_ids, seen_urls)
        if not new_jobs:
            evidence["pagination"] = {
                "stop_reason": "duplicate_page", "pages_fetched": total_pages,
                "batch_number": batch_number, "discovered_rule": discovered_rule,
            }
            return PaginationBatchResult(
                batch_jobs=[], source_evidence=evidence, reported_total=reported_total,
                paging_controls=controls, pages_fetched=batch_pages, total_pages_fetched=total_pages,
                stop_reason="duplicate_page",
            )
        batch_jobs.extend(new_jobs)

    # Main pagination loop
    stop_reason = "exhausted"
    error_message: Optional[str] = None
    needs_human_review = False
    next_request: Optional[dict[str, Any]] = None
    checkpoint_payload: Optional[dict[str, Any]] = None

    while True:
        if evidence.get("conflict"):
            stop_reason = "conflicting_data"
            break
        # Missing paging rule discovery when more pages are indicated
        if active_paging is None:
            opaque_cursor = controls.get("next")
            more_indicated = (
                (opaque_cursor not in (None, "") and not _is_url_like(opaque_cursor))
                or (reported_total is not None and len(seen_urls) < reported_total)
            )
            should_discover = (
                more_indicated
                and rule.max_pages > total_pages
                and rule.type in ("json_api", "html_list", "json_ld")
                and (discover_pagination or (rule.pagination is not None and rule.pagination.mode == "discover"))
            )
            if not should_discover:
                stop_reason = "exhausted"
                break
            cfg, disc_req, disc_out, disc_jobs = _discover_pagination(
                rule=rule, base_url=base_url, site_url=site_url,
                page1_count=last_page_count, paging_controls=controls,
                seen_ids=seen_ids, seen_urls=seen_urls, client=client,
                prefetched_responses=prefetched_responses,
            )
            if cfg is None or disc_req is None or disc_out is None:
                stop_reason = "pagination_discovery_failed"
                needs_human_review = True
                error_message = "Pagination parameter discovery failed after three retries"
                break
            active_paging = cfg
            discovered_rule = cfg
            if disc_req.get("cursor"):
                visited_cursors.append(str(disc_req["cursor"]))
            visited_requests.append(_request_fingerprint(disc_req))
            batch_jobs.extend(disc_jobs)
            batch_pages += 1
            total_pages += 1
            last_req = disc_req
            last_url = disc_out["source_evidence"].get("url") or disc_req["url"]
            last_page_count = len(disc_out["staged_jobs"])
            controls = dict(disc_out["paging_controls"])
            inspect_page(disc_out)
            continue

        # Compute next request using the active paging rule
        candidate_req, stop_override, err = _compute_next_request(
            rule=rule,
            paging=active_paging,
            base_url=base_url,
            last_url=last_url,
            last_req=last_req,
            last_page_count=last_page_count,
            paging_controls=controls,
            reported_total=reported_total,
            total_seen=len(seen_urls),
            board_info=board_info,
        )
        if stop_override is not None or candidate_req is None:
            stop_reason = stop_override or "exhausted"
            error_message = err
            if (
                stop_reason == "exhausted"
                and active_paging.get("mode") in ("offset", "page")
                and reported_total is not None
                and len(seen_urls) >= reported_total
            ):
                controls.pop("next", None)
            break

        # Detect repeated cursor or repeated request BEFORE fetching
        cursor_val = candidate_req.get("cursor")
        if cursor_val is not None and str(cursor_val) in visited_cursors:
            stop_reason = "repeated_cursor"
            break
        fp = _request_fingerprint(candidate_req)
        if fp in visited_requests:
            stop_reason = "repeated_request"
            break

        # Enforce max_pages cap
        if total_pages >= rule.max_pages:
            stop_reason = "max_pages_reached"
            break

        # Enforce batch limit -> checkpoint to Redis + PostgreSQL and queue continuation
        if batch_pages >= limit:
            next_request = {
                **candidate_req,
                "base_url": base_url,
                "pages_fetched": total_pages,
            }
            if reported_total is not None:
                next_request["reported_total"] = reported_total
            if active_paging.get("param"):
                next_request["param"] = active_paging["param"]
            if active_paging.get("step"):
                next_request["step"] = active_paging["step"]
            if active_paging.get("cursor_path"):
                next_request["cursor_path"] = active_paging["cursor_path"]
            checkpoint_payload = {
                "run_id": run_id,
                "company_id": company_id,
                "blueprint_version": blueprint_version,
                "batch_number": batch_number + 1,
                "pages_fetched": total_pages,
                "next_request": next_request,
                "seen_ids": sorted(seen_ids),
                "seen_urls": sorted(seen_urls),
                "visited_requests": visited_requests,
                "visited_cursors": visited_cursors,
                "reported_total": reported_total,
                "discovered_rule": discovered_rule,
                "active_paging": active_paging,
                "base_url": base_url,
                "site_url": site_url,
                "board_info": board_info,
            }
            stop_reason = "batch_limit_reached"
            break

        # Fetch and parse the next page
        if cursor_val is not None:
            visited_cursors.append(str(cursor_val))
        visited_requests.append(fp)
        try:
            page_out = fetch_page_request(
                rule, candidate_req, client, site_url=site_url, prefetched_responses=prefetched_responses
            )
        except (SiteAccessError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            stop_reason = "failed_fetch"
            needs_human_review = isinstance(exc, UnsafeDestination)
            error_message = str(exc)
            break

        batch_pages += 1
        total_pages += 1
        last_req = candidate_req
        last_url = page_out["source_evidence"].get("url") or candidate_req["url"]
        last_page_count = len(page_out["staged_jobs"])
        controls = dict(page_out["paging_controls"])
        inspect_page(page_out)

        if last_page_count == 0:
            stop_reason = (
                "duplicate_page"
                if (reported_total is not None and len(seen_urls) < reported_total)
                else "exhausted"
            )
            break

        new_jobs = _merge_new_jobs(page_out["staged_jobs"], seen_ids, seen_urls)
        if not new_jobs:
            stop_reason = "duplicate_page"
            break
        batch_jobs.extend(new_jobs)

    evidence["pagination"] = {
        "stop_reason": stop_reason,
        "pages_fetched": total_pages,
        "batch_number": batch_number,
        "discovered_rule": discovered_rule,
    }
    return PaginationBatchResult(
        batch_jobs=batch_jobs,
        source_evidence=evidence,
        reported_total=reported_total,
        paging_controls=controls,
        pages_fetched=batch_pages,
        total_pages_fetched=total_pages,
        stop_reason=stop_reason,
        next_request=next_request,
        checkpoint_payload=checkpoint_payload,
        needs_human_review=needs_human_review,
        error_message=error_message,
    )
