"""Task 4 automated tests: resumable pagination, loop guards, discovery, and Redis checkpoints."""
from __future__ import annotations

import json
import socket
from urllib.parse import parse_qs
from unittest.mock import Mock

import httpx
import pytest
import redis

from databases.db import DatabaseConfig, db_connection
from databases.jobs.repository import JobRepository
from databases.jobs.workflow import CrawlWorkflow
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.models import CrawlRequest
from services.crawler.pagination import RedisPaginationCheckpointStore
from services.crawler.service import CrawlerService
from services.scheduler.cloud_tasks_client import CloudTasksConfig, InMemoryCloudTasksDispatcher
from services.site_access import PublicTransport

SITE = "https://example.org/jobs"
BASE = {"allowed_hosts": ["example.org"], "max_pages": 10}
API_BASE = {
    **BASE,
    "type": "json_api",
    "items": "rows",
    "total": "total",
    "next": "next",
    "fields": {"id": "key", "title": "role", "url": "link"},
}
HTML_BASE = {
    **BASE,
    "type": "html_list",
    "selector": ".job",
    "fields": {"id": "@data-id", "title": "b", "url": "a@href"},
}


def _json_page(ids: list[int], *, total: int | None = None, nxt: str | None = None) -> httpx.Response:
    payload: dict = {
        "rows": [{"key": i, "role": f"Role {i}", "link": f"/jobs/{i}"} for i in ids],
    }
    if total is not None:
        payload["total"] = total
    if nxt is not None:
        payload["next"] = nxt
    return httpx.Response(200, json=payload)


def _html_page(ids: list[int], *, next_href: str | None = None) -> httpx.Response:
    cards = "".join(
        f'<article class="job" data-id="{i}"><b>Role {i}</b><a href="/jobs/{i}">Apply</a></article>'
        for i in ids
    )
    nxt = f'<a rel="next" href="{next_href}">Next</a>' if next_href else ""
    return httpx.Response(200, text=f"<html><body>{cards}{nxt}</body></html>")


@pytest.fixture
def env(cluster, redis_url, monkeypatch):
    for key in ("PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(key, raising=False)
    config = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    users = UserRepository(config)
    sites = SubscriptionRepository(config)
    jobs = JobRepository(config)
    users.reset_tables()
    sites.reset_tables()
    jobs.reset_tables()
    sites.create_company(company_id="co", name="Example", career_url=SITE)
    with db_connection(config) as db:
        db.execute("""INSERT INTO jobs (company_id,company_name,target_job,unique_key,canonical_url,
                    title,details_json,content_hash,extraction_method,first_seen_at,last_seen_at,content_updated_at)
                    VALUES ('co','["Example"]','[]','seed','https://example.org/seed','Seed',
                            '{}',repeat('a',64),'feed',1,2,2)""")
    rclient = redis.Redis.from_url(redis_url, decode_responses=True)
    rclient.flushdb()
    checkpoints = RedisPaginationCheckpointStore(rclient, ttl_seconds=600)
    dispatcher = InMemoryCloudTasksDispatcher()
    monkeypatch.setattr("services.site_access.sleep", lambda _s: None)
    monkeypatch.setattr(
        "services.site_access.getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    calls: list[httpx.Request] = []
    handler_ref: list = [None]

    def fake_send(self, request):
        calls.append(request)
        return handler_ref[0](request)

    monkeypatch.setattr(PublicTransport, "handle_request", fake_send)

    def make_service(*, batch_page_limit: int = 10, disp=None):
        return CrawlerService(
            jobs,
            sub_repo=sites,
            checkpoint_store=checkpoints,
            dispatcher=dispatcher if disp is None else disp,
            batch_page_limit=batch_page_limit,
        )

    before = jobs.list_jobs(company_id="co", active_only=False)
    yield {
        "config": config,
        "users": users,
        "sites": sites,
        "jobs": jobs,
        "workflow": CrawlWorkflow(config),
        "redis": rclient,
        "checkpoints": checkpoints,
        "dispatcher": dispatcher,
        "calls": calls,
        "set_handler": lambda fn: handler_ref.__setitem__(0, fn),
        "make_service": make_service,
        "before_jobs": before,
    }
    assert jobs.list_jobs(company_id="co", active_only=False) == before
    rclient.close()


def test_page_number_pagination(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )
    pages = {1: _json_page([1, 2]), 2: _json_page([3, 4]), 3: _json_page([])}
    env["set_handler"](lambda req: pages[int(parse_qs(req.url.query.decode()).get("page", ["1"])[0])])

    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.status == "partial" and res.stop_reason == "exhausted"
    assert res.pages_fetched == 3 and not res.continuation_queued
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2", "3", "4"]
    assert env["checkpoints"].load(res.crawl_run_id) is None


def test_offset_pagination_json_and_workday(env):
    # JSON API query offset pagination
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "offset", "param": "offset", "start": 0, "step": 2}}, active=True
    )
    pages = {0: _json_page([10, 11], total=5), 2: _json_page([12, 13], total=5), 4: _json_page([14], total=5)}
    env["set_handler"](lambda req: pages[int(parse_qs(req.url.query.decode()).get("offset", ["0"])[0])])

    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.stop_reason == "exhausted" and res.pages_fetched == 3 and res.reported_total == 5
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["10", "11", "12", "13", "14"]

    # Workday ATS POST body offset pagination
    env["sites"].create_company(
        company_id="wd", name="WorkdayCo", career_url="https://acme.wd1.myworkdayjobs.com/External"
    )
    env["workflow"].save_blueprint(
        "wd", 1, {"type": "ats_api", "allowed_hosts": ["acme.wd1.myworkdayjobs.com"], "max_pages": 5}, active=True
    )
    wd_pages = {
        0: {"total": 3, "jobPostings": [
            {"title": "Eng 1", "externalPath": "/job/NY/Eng_R1", "bulletFields": ["R1"]},
            {"title": "Eng 2", "externalPath": "/job/NY/Eng_R2", "bulletFields": ["R2"]},
        ]},
        2: {"total": 0, "jobPostings": [
            {"title": "Eng 3", "externalPath": "/job/NY/Eng_R3", "bulletFields": ["R3"]},
        ]},
    }

    def wd_handler(req):
        if req.method == "GET":
            return httpx.Response(200, text="Workday")
        body = json.loads(req.content.decode())
        return httpx.Response(200, json=wd_pages[body["offset"]])

    env["set_handler"](wd_handler)
    res_wd = env["make_service"]().crawl_company(
        CrawlRequest(company_id="wd", company_name="WorkdayCo", website="https://acme.wd1.myworkdayjobs.com/External")
    )
    assert res_wd.stop_reason == "exhausted" and res_wd.reported_total == 3 and res_wd.pages_fetched == 2
    assert sorted(j["source_job_id"] for j in res_wd.staged_jobs) == ["R1", "R2", "R3"]


def test_cursor_pagination_exhaustion(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "cursor", "param": "cursor"}}, active=True
    )
    pages = {
        "": _json_page([1, 2], nxt="cur-2"),
        "cur-2": _json_page([3, 4], nxt="cur-3"),
        "cur-3": _json_page([5]),
    }
    env["set_handler"](lambda req: pages[parse_qs(req.url.query.decode()).get("cursor", [""])[0]])

    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.stop_reason == "exhausted" and res.pages_fetched == 3
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2", "3", "4", "5"]


def test_next_link_pagination_html_and_json_and_scope_guard(env):
    # HTML a[rel="next"] across 3 pages
    env["workflow"].save_blueprint("co", 1, HTML_BASE, active=True)
    html_pages = {
        "/jobs": _html_page([1, 2], next_href="/jobs?p=2"),
        "/jobs?p=2": _html_page([3], next_href="/jobs?p=3"),
        "/jobs?p=3": _html_page([4]),
    }
    env["set_handler"](lambda req: html_pages[req.url.raw_path.decode()])

    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.stop_reason == "exhausted" and res.pages_fetched == 3
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2", "3", "4"]

    # JSON next_link pointing off-host is rejected without fetching the external host
    env["sites"].create_company(company_id="co2", name="Example2", career_url=SITE)
    env["workflow"].save_blueprint("co2", 1, {**API_BASE, "pagination": {"mode": "next_link"}}, active=True)
    env["calls"].clear()
    env["set_handler"](lambda req: _json_page([1], nxt="https://evil.org/jobs?page=2"))

    res2 = env["make_service"]().crawl_company(CrawlRequest(company_id="co2", company_name="Example2", website=SITE))
    assert res2.stop_reason == "failed_fetch" and len(env["calls"]) == 1
    assert [j["source_job_id"] for j in res2.staged_jobs] == ["1"]


def test_discover_missing_paging_rule_for_page_and_opaque_cursor(env):
    # Case 1: Missing rule with total > page1 count -> discovers ?page=2
    env["workflow"].save_blueprint("co", 1, API_BASE, active=True)

    def page_handler(req):
        qs = parse_qs(req.url.query.decode())
        p = int(qs.get("page", ["1"])[0])
        if p == 1:
            return _json_page([1, 2], total=6)
        if p == 2:
            return _json_page([3, 4], total=6)
        if p == 3:
            return _json_page([5, 6], total=6)
        return _json_page([], total=6)

    env["set_handler"](page_handler)
    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.stop_reason == "exhausted" and not res.needs_human_review
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2", "3", "4", "5", "6"]
    assert res.source_evidence["pagination"]["discovered_rule"]["param"] == "page"
    assert env["sites"].get_company("co")["human_review_needed"] is False

    # Case 2: Opaque cursor token where `cursor=` returns duplicate page 1, `after=` succeeds
    env["sites"].create_company(company_id="co_cur", name="CursorCo", career_url=SITE)
    env["workflow"].save_blueprint("co_cur", 1, API_BASE, active=True)

    def cursor_discovery_handler(req):
        qs = parse_qs(req.url.query.decode())
        if "after" in qs:
            return {"tok2": _json_page([3, 4], nxt="tok3"), "tok3": _json_page([5])}[qs["after"][0]]
        return _json_page([1, 2], total=5, nxt="tok2")

    env["set_handler"](cursor_discovery_handler)
    res2 = env["make_service"]().crawl_company(CrawlRequest(company_id="co_cur", company_name="CursorCo", website=SITE))
    assert res2.stop_reason == "exhausted" and not res2.needs_human_review
    assert sorted(j["source_job_id"] for j in res2.staged_jobs) == ["1", "2", "3", "4", "5"]
    assert res2.source_evidence["pagination"]["discovered_rule"] == {
        "mode": "cursor", "param": "after", "start": 1, "step": 1, "location": "query", "cursor_path": None
    }


def test_failed_discovery_flags_site_after_three_retries(env):
    env["workflow"].save_blueprint("co", 1, API_BASE, active=True)
    # Every candidate parameter returns identical page 1 (0 new IDs)
    env["set_handler"](lambda req: _json_page([1, 2], total=6))

    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.status == "partial" and res.stop_reason == "pagination_discovery_failed"
    assert res.needs_human_review is True
    assert len(env["calls"]) == 4  # 1 initial page + 3 discovery attempts
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2"]
    site = env["sites"].get_company("co")
    assert site["human_review_needed"] is True


def test_stop_on_repeated_cursor_without_looping(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "cursor", "param": "cursor"}}, active=True
    )
    pages = {
        "": _json_page([1, 2], nxt="c2"),
        "c2": _json_page([3, 4], nxt="c2"),  # Repeats cursor c2!
    }
    env["set_handler"](lambda req: pages[parse_qs(req.url.query.decode()).get("cursor", [""])[0]])

    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.stop_reason == "repeated_cursor" and len(env["calls"]) == 2
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2", "3", "4"]


def test_stop_on_repeated_next_link_loop(env):
    env["workflow"].save_blueprint("co", 1, HTML_BASE, active=True)
    html_pages = {
        "/jobs": _html_page([1], next_href="/jobs?p=2"),
        "/jobs?p=2": _html_page([2], next_href="/jobs"),  # Loops back to page 1!
    }
    env["set_handler"](lambda req: html_pages[req.url.raw_path.decode()])

    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.stop_reason == "repeated_request" and len(env["calls"]) == 2
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2"]


def test_stop_on_duplicate_page(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )
    pages = {1: _json_page([1, 2]), 2: _json_page([1, 2]), 3: _json_page([99])}
    env["set_handler"](lambda req: pages[int(parse_qs(req.url.query.decode()).get("page", ["1"])[0])])

    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.stop_reason == "duplicate_page" and len(env["calls"]) == 2
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2"]


def test_stop_on_failed_fetch_preserves_prior_staged_rows(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )

    def flaky(req):
        p = int(parse_qs(req.url.query.decode()).get("page", ["1"])[0])
        if p == 1:
            return _json_page([1, 2])
        return httpx.Response(503)

    env["set_handler"](flaky)
    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.status == "partial" and res.stop_reason == "failed_fetch"
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2"]
    assert res.error_message and "503" in res.error_message
    assert len(env["workflow"].get_staged_jobs(res.crawl_run_id)) == 2


def test_batch_limit_checkpoints_to_redis_and_queues_continuation(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )
    pages = {i: _json_page([i * 2 - 1, i * 2], total=10) for i in range(1, 6)}
    env["set_handler"](lambda req: pages[int(parse_qs(req.url.query.decode()).get("page", ["1"])[0])])

    res = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(company_id="co", company_name="Example", website=SITE)
    )
    assert res.status == "running" and res.continuation_queued is True
    assert res.stop_reason == "batch_limit_reached" and res.pages_fetched == 2
    assert res.blueprint_version == 1 and res.batch_number == 0

    # Verify Redis checkpoint contains next_request + collected IDs + TTL
    saved = env["checkpoints"].load(res.crawl_run_id)
    assert saved is not None
    assert saved["run_id"] == res.crawl_run_id and saved["blueprint_version"] == 1 and saved["batch_number"] == 1
    assert saved["next_request"] == res.next_request and "page=3" in saved["next_request"]["url"]
    assert sorted(saved["seen_ids"]) == ["1", "2", "3", "4"]
    assert env["redis"].ttl(env["checkpoints"].key(res.crawl_run_id)) > 0

    # Verify PostgreSQL durable state & queued continuation
    run_row = env["workflow"].get_run(res.crawl_run_id)
    assert run_row["status"] == "running" and run_row["batch_number"] == 1
    assert run_row["checkpoint"] == res.next_request
    assert len(env["workflow"].get_staged_jobs(res.crawl_run_id)) == 4
    queued = env["dispatcher"].pop_next("crawl")
    assert queued is not None
    payload = queued["payload"]
    assert payload["run_id"] == res.crawl_run_id and payload["blueprint_version"] == 1
    assert payload["batch_number"] == 1 and payload["expected_checkpoint"] == res.next_request


def test_interrupt_resume_replay_matches_uninterrupted_crawl(env):
    rule = {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}
    env["workflow"].save_blueprint("co", 1, rule, active=True)
    pages = {i: _json_page([i * 2 - 1, i * 2], total=10) for i in range(1, 6)}
    env["set_handler"](lambda req: pages[int(parse_qs(req.url.query.decode()).get("page", ["1"])[0])])

    # 1. Uninterrupted crawl baseline
    full = env["make_service"](batch_page_limit=10).crawl_company(
        CrawlRequest(company_id="co", company_name="Example", website=SITE)
    )
    assert full.stop_reason == "exhausted" and not full.continuation_queued
    expected_ids = sorted(j["source_job_id"] for j in full.staged_jobs)
    expected_urls = sorted(j["canonical_url"] for j in full.staged_jobs)
    assert len(expected_ids) == 10

    # 2. Interrupted crawl (batch_page_limit=2) with fresh workers + blueprint v2 saved + continuation replays
    b0 = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(company_id="co", company_name="Example", website=SITE)
    )
    assert b0.continuation_queued is True
    task1 = env["dispatcher"].pop_next("crawl")["payload"]

    # Save a v2 candidate blueprint while run is in progress -> resume MUST stay pinned to v1
    env["workflow"].save_blueprint("co", 2, {**HTML_BASE}, active=False)

    # Wrong blueprint version is rejected without fetching
    calls_before = len(env["calls"])
    wrong_ver = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(
            company_id="co", company_name="Example", website=SITE,
            run_id=task1["run_id"], blueprint_version=2, batch_number=1,
            expected_checkpoint=task1["expected_checkpoint"],
        )
    )
    assert wrong_ver.status == "failed" and len(env["calls"]) == calls_before

    # Resume batch 1 on a brand-new CrawlerService instance
    b1 = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(
            company_id="co", company_name="Example", website=SITE,
            run_id=task1["run_id"], blueprint_version=task1["blueprint_version"],
            batch_number=task1["batch_number"], expected_checkpoint=task1["expected_checkpoint"],
        )
    )
    assert b1.continuation_queued is True and b1.batch_number == 1 and b1.blueprint_version == 1
    task2 = env["dispatcher"].pop_next("crawl")["payload"]
    assert task2["run_id"] == b0.crawl_run_id and task2["batch_number"] == 2

    # Replay stale batch 1 continuation -> deduplicated, zero fetches, checkpoint NOT regressed
    calls_before = len(env["calls"])
    replay1 = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(
            company_id="co", company_name="Example", website=SITE,
            run_id=task1["run_id"], blueprint_version=task1["blueprint_version"],
            batch_number=task1["batch_number"], expected_checkpoint=task1["expected_checkpoint"],
        )
    )
    assert replay1.deduplicated is True and len(env["calls"]) == calls_before
    assert env["workflow"].get_run(b0.crawl_run_id)["batch_number"] == 2

    # Resume final batch 2 -> completes and cleans up Redis checkpoint
    b2 = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(
            company_id="co", company_name="Example", website=SITE,
            run_id=task2["run_id"], blueprint_version=task2["blueprint_version"],
            batch_number=task2["batch_number"], expected_checkpoint=task2["expected_checkpoint"],
        )
    )
    assert b2.stop_reason == "exhausted" and not b2.continuation_queued
    assert env["checkpoints"].load(b0.crawl_run_id) is None

    # Replay final batch 2 -> deduplicated, zero fetches
    calls_before = len(env["calls"])
    replay2 = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(
            company_id="co", company_name="Example", website=SITE,
            run_id=task2["run_id"], blueprint_version=task2["blueprint_version"],
            batch_number=task2["batch_number"], expected_checkpoint=task2["expected_checkpoint"],
        )
    )
    assert replay2.deduplicated is True and len(env["calls"]) == calls_before

    # Exact match with uninterrupted crawl
    assert sorted(j["source_job_id"] for j in b2.staged_jobs) == expected_ids
    assert sorted(j["canonical_url"] for j in b2.staged_jobs) == expected_urls
    staged_db = env["workflow"].get_staged_jobs(b0.crawl_run_id)
    assert sorted(j["source_job_id"] for j in staged_db) == expected_ids


def test_redis_checkpoint_expiry_recovers_from_postgres_staged_jobs(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )
    pages = {i: _json_page([i * 2 - 1, i * 2], total=6) for i in range(1, 4)}
    env["set_handler"](lambda req: pages[int(parse_qs(req.url.query.decode()).get("page", ["1"])[0])])

    b0 = env["make_service"](batch_page_limit=1).crawl_company(
        CrawlRequest(company_id="co", company_name="Example", website=SITE)
    )
    assert b0.continuation_queued is True
    task1 = env["dispatcher"].pop_next("crawl")["payload"]

    # Simulate Redis checkpoint expiration/eviction before batch 1 runs
    env["checkpoints"].delete(b0.crawl_run_id)
    assert env["checkpoints"].load(b0.crawl_run_id) is None

    b1 = env["make_service"](batch_page_limit=5).crawl_company(
        CrawlRequest(
            company_id="co", company_name="Example", website=SITE,
            run_id=task1["run_id"], blueprint_version=1,
            batch_number=1, expected_checkpoint=task1["expected_checkpoint"],
        )
    )
    assert b1.stop_reason == "exhausted" and not b1.continuation_queued
    assert sorted(j["source_job_id"] for j in b1.staged_jobs) == ["1", "2", "3", "4", "5", "6"]


def test_cross_batch_repeated_cursor_detected_via_redis(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "cursor", "param": "cursor"}}, active=True
    )
    pages = {
        "": _json_page([1], nxt="c2"),
        "c2": _json_page([2], nxt="c3"),
        "c3": _json_page([3], nxt="c2"),  # Loops back to c2 from batch 0!
    }
    env["set_handler"](lambda req: pages[parse_qs(req.url.query.decode()).get("cursor", [""])[0]])

    b0 = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(company_id="co", company_name="Example", website=SITE)
    )
    assert b0.continuation_queued is True
    task1 = env["dispatcher"].pop_next("crawl")["payload"]
    b1 = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(
            company_id="co", company_name="Example", website=SITE,
            run_id=task1["run_id"], blueprint_version=1,
            batch_number=1, expected_checkpoint=task1["expected_checkpoint"],
        )
    )
    assert b1.stop_reason == "repeated_cursor" and len(env["calls"]) == 3
    assert sorted(j["source_job_id"] for j in b1.staged_jobs) == ["1", "2", "3"]


def test_interrupt_before_enqueue_recovers_via_pending_work(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )
    pages = {1: _json_page([1, 2], total=4), 2: _json_page([3, 4], total=4)}
    env["set_handler"](lambda req: pages[int(parse_qs(req.url.query.decode()).get("page", ["1"])[0])])

    broken_dispatcher = Mock()
    broken_dispatcher.enqueue.side_effect = RuntimeError("queue momentarily unreachable")
    b0 = env["make_service"](batch_page_limit=1, disp=broken_dispatcher).crawl_company(
        CrawlRequest(company_id="co", company_name="Example", website=SITE)
    )
    assert b0.status == "running" and b0.continuation_queued is False
    unsent = env["workflow"].list_unsent_work()
    assert len(unsent) == 1 and unsent[0]["operation_id"] == b0.crawl_run_id and unsent[0]["batch_number"] == 1

    # Recovery sweep resumes the unsent batch and marks pending_work submitted upon claim
    b1 = env["make_service"](batch_page_limit=2).crawl_company(
        CrawlRequest(
            company_id="co", company_name="Example", website=SITE,
            run_id=unsent[0]["operation_id"], blueprint_version=1,
            batch_number=unsent[0]["batch_number"], expected_checkpoint=unsent[0]["request"],
        )
    )
    assert b1.stop_reason == "exhausted" and sorted(j["source_job_id"] for j in b1.staged_jobs) == ["1", "2", "3", "4"]
    assert env["workflow"].list_unsent_work() == []


@pytest.mark.parametrize("discover", [False, True])
def test_scheduler_crawl_endpoint_drains_continuations_and_deduplicates_replay(env, monkeypatch, discover):
    monkeypatch.setattr(DatabaseConfig, "from_env", Mock(return_value=env["config"]))
    monkeypatch.setattr("google.cloud.tasks_v2.CloudTasksClient", Mock())
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    from fastapi.testclient import TestClient
    from services.scheduler.app import create_app

    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )
    pages = {i: _json_page([i], total=3) for i in range(1, 4)}
    env["set_handler"](lambda req: pages[int(parse_qs(req.url.query.decode()).get("page", ["1"])[0])])

    dispatcher = InMemoryCloudTasksDispatcher()
    crawler = CrawlerService(
        repository=env["jobs"], sub_repo=env["sites"],
        checkpoint_store=env["checkpoints"], dispatcher=dispatcher, batch_page_limit=1,
    )
    app = create_app(
        job_config=env["config"], sub_config=env["config"], user_config=env["config"],
        queue_config=env["config"], start_background_loops=False,
        cloud_tasks_config=CloudTasksConfig(project_id="test", auth_token="tok"),
        dispatcher=dispatcher, crawler_service=crawler, email_provider=Mock(),
    )
    slot = f"slot-{int(discover)}"
    initial = dict(company_id="co", company_name=["Example"], website=SITE, task_key=f"crawl:co:{slot}")
    initial.update(run_id="scheduled-1", discover_blueprint=discover, reconcile=False)
    crawler.auto_reconcile = True
    crawler.auto_discover_blueprints = not discover
    app.state.queue_repo.enqueue_crawl_task(company_id="co", schedule_date=slot, payload=initial)
    headers = {"X-CloudTasks-Token": "tok"}

    with TestClient(app) as client:
        r0 = client.post("/tasks/crawl", json=initial, headers=headers)
        assert r0.status_code == 200 and r0.json()["continuation_queued"] is True
        run_id = r0.json()["crawl_run_id"]

        # Drain continuations from the queue
        cont1 = dispatcher.pop_next("crawl")["payload"]
        assert run_id == cont1["run_id"] == "scheduled-1"
        assert cont1["discover_blueprint"] is discover and not cont1["reconcile"]
        r1 = client.post("/tasks/crawl", json=cont1, headers=headers)
        assert r1.status_code == 200 and r1.json()["continuation_queued"] is True

        cont2 = dispatcher.pop_next("crawl")["payload"]
        assert cont2["discover_blueprint"] is discover
        r2 = client.post("/tasks/crawl", json=cont2, headers=headers)
        assert r2.status_code == 200 and r2.json()["continuation_queued"] is False
        assert r2.json()["crawl_run_id"] == run_id

        # Replaying continuation 1 is deduplicated cleanly
        r1_dup = client.post("/tasks/crawl", json=cont1, headers=headers)
        assert r1_dup.status_code == 200 and r1_dup.json()["deduplicated"] is True

    staged = env["workflow"].get_staged_jobs(run_id)
    assert sorted(j["source_job_id"] for j in staged) == ["1", "2", "3"]


def test_max_pages_limit_and_relative_next_link_directory_resolution(env):
    env["workflow"].save_blueprint("co", 1, {**HTML_BASE, "max_pages": 2}, active=True)
    html_pages = {
        "/jobs": _html_page([1], next_href="/board/page2"),
        "/board/page2": _html_page([2], next_href="page3"),
        "/board/page3": _html_page([3]),
    }
    env["set_handler"](lambda req: html_pages[req.url.raw_path.decode()])

    res = env["make_service"]().crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
    assert res.stop_reason == "max_pages_reached" and res.pages_fetched == 2
    assert sorted(j["source_job_id"] for j in res.staged_jobs) == ["1", "2"]
    assert len(env["calls"]) == 2


@pytest.mark.parametrize("case", ["cap", "total", "duplicate", "changed_url", "repair"])
def test_continuation_evidence_survives_redis_loss(env, case, monkeypatch):
    rule = {**API_BASE, "pagination": {"mode": "cursor", "param": "cursor"}}
    env["workflow"].save_blueprint("co", 1, rule, active=True)
    first = _json_page([1, 2], nxt="b", total=3 if case in ("total", "repair") else None)
    last = _json_page([3], total=7 if case in ("total", "repair") else None)
    if case in ("duplicate", "changed_url"):
        row = {"key": 1, "role": "Changed", "link": "/jobs/1" if case == "duplicate" else "/other"}
        last = httpx.Response(200, json={"rows": [row, *last.json()["rows"]]})
    env["set_handler"](lambda req: last if req.url.query else first)
    service = env["make_service"](batch_page_limit=1)
    request = CrawlRequest(company_id="co", company_name="Example", website=SITE,
                           discover_blueprint=case == "repair", max_jobs=1 if case == "cap" else None)
    start = service.crawl_company(request)
    env["checkpoints"].delete(start.crawl_run_id)
    if case == "repair":
        repair = Mock()
        monkeypatch.setattr(service, "_discover_and_execute", repair)
    # A restarted worker has different defaults. The durable mode must win.
    service.auto_reconcile = True
    result = service.crawl_company(request.model_copy(update=dict(
        batch_number=1, blueprint_version=1, run_id=start.crawl_run_id,
        expected_checkpoint=start.next_request)))
    if case == "repair":
        repair.assert_called_once()
        assert env["workflow"].get_blueprint("co", 1)["status"] == "inactive"
    elif case == "cap":
        assert result.verification_outcome == "PARTIAL"
        assert "capped_by_max_jobs" in result.verification_reasons
        assert len(env["workflow"].get_staged_jobs(start.crawl_run_id)) == 1
    else:
        assert result.verification_outcome == "INVALID"


def test_schema_failure_threshold_with_discovery_enabled(env):
    env["workflow"].save_blueprint("co", 1, {**API_BASE, "max_pages": 0}, active=True)
    service = env["make_service"]()
    for count in range(1, 5):
        result = service.crawl_company(CrawlRequest(company_id="co", company_name="Example",
                                                   website=SITE, discover_blueprint=True))
        assert result.status == "failed"
        rule = env["workflow"].get_blueprint("co", 1)
        assert rule["fail_count"] == count
        assert rule["status"] == ("failed" if count == 4 else "active")
    assert not env["calls"]


def test_scheduler_recovers_unsent_work_with_original_settings(env):
    from services.scheduler.scheduler import SchedulerService

    rule = {**API_BASE, "pagination": {"mode": "cursor", "param": "cursor"}}
    env["workflow"].save_blueprint("co", 1, rule, active=True)
    env["set_handler"](lambda req: _json_page([1], nxt="b"))
    broken = Mock()
    broken.enqueue.side_effect = RuntimeError("queue unavailable")
    res = env["make_service"](batch_page_limit=1, disp=broken).crawl_company(
        CrawlRequest(company_id="co", company_name="Example", website=SITE, target_job=["Engineer"],
                     run_id="durable", discover_blueprint=True, reconcile=True, max_jobs=4))
    assert not res.continuation_queued
    worker = env["make_service"]()
    scheduler = SchedulerService(queue_repo=Mock(), sub_repo=env["sites"], user_repo=Mock(),
                                 dispatcher=env["dispatcher"], crawler_service=worker)
    scheduler.enqueue_scheduled_crawls(schedule_date="window")
    payload = env["dispatcher"].pop_next("crawl")["payload"]
    assert payload == broken.enqueue.call_args.kwargs["payload"]
    assert payload["discover_blueprint"] and payload["reconcile"]
    assert payload["run_id"] == "durable"
    assert not env["workflow"].list_unsent_work()


def test_scheduler_assigns_stable_window_run_id_and_flags(env):
    from services.scheduler.scheduler import SchedulerService

    def scheduled(window):
        worker = env["make_service"]()
        worker.auto_reconcile = worker.auto_discover_blueprints = True
        scheduler = SchedulerService(queue_repo=Mock(), sub_repo=env["sites"], user_repo=Mock(),
                                     dispatcher=InMemoryCloudTasksDispatcher(), crawler_service=worker)
        scheduler.enqueue_scheduled_crawls(schedule_date=window)
        return scheduler.dispatcher.pop_next("crawl")["payload"]

    first = scheduled("window")
    assert first["reconcile"] and first["discover_blueprint"]
    assert first["run_id"] == scheduled("window")["run_id"]
    assert first["run_id"] != scheduled("next")["run_id"]


@pytest.mark.parametrize("case", ["total", "duplicate"])
def test_conflicting_pages_in_same_batch(env, case):
    rule = {**API_BASE, "pagination": {"mode": "cursor", "param": "cursor"}}
    env["workflow"].save_blueprint("co", 1, rule, active=True)
    first = _json_page([1], nxt="b", total=2)
    last = _json_page([2], total=7)
    if case == "duplicate":
        last = httpx.Response(200, json={"rows": [
            {"key": 1, "link": "/jobs/1", "role": "Changed title"}, *last.json()["rows"]
        ], "total": 2})
    env["set_handler"](lambda req: last if req.url.query else first)
    result = env["make_service"]().crawl_company(
        CrawlRequest(company_id="co", company_name="Example", website=SITE, reconcile=True))
    assert result.verification_outcome == "INVALID"
    assert result.deactivated_count == 0


def test_repair_cannot_drop_total_reported_only_on_continuation(env):
    rule = {**API_BASE, "pagination": {"mode": "cursor", "param": "cursor"}}
    env["workflow"].save_blueprint("co", 1, rule, active=True)
    env["set_handler"](lambda req: _json_page([3], total=1) if req.url.query
                       else _json_page([1, 2], nxt="b"))
    service = env["make_service"](batch_page_limit=1)
    service.blueprint_generator = lambda ctx: {k: v for k, v in rule.items() if k != "total"}
    request = CrawlRequest(company_id="co", company_name="Example", website=SITE,
                           discover_blueprint=True, reconcile=True)
    start = service.crawl_company(request)
    result = service.crawl_company(request.model_copy(update=dict(
        batch_number=1, blueprint_version=1, run_id=start.crawl_run_id,
        expected_checkpoint=start.next_request)))
    assert result.status == "failed" and result.needs_human_review
    assert not result.reconciled
    assert env["workflow"].get_blueprint("co", 1)["status"] == "inactive"


def test_no_legacy_inventory_path_when_discovery_disabled(env):
    crawler = env["make_service"]()
    crawler.fetcher = Mock()
    result = crawler.crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE,
                                                discover_blueprint=False, reconcile=True))
    assert result.status == "failed"
    crawler.fetcher.discover.assert_not_called()
    assert not env["calls"]


def test_metadata_failure_releases_lease_before_blueprint_selection(env, monkeypatch):
    crawler = env["make_service"]()
    request = CrawlRequest(company_id="co", company_name="Example", website=SITE, run_id="retry")
    def broken_metadata(company_id):
        with db_connection(env["config"]) as db:
            assert db.execute("SELECT 1 FROM company_leases WHERE expires_at>now()").fetchone()
        raise RuntimeError("metadata unavailable")
    with monkeypatch.context() as m:
        m.setattr(env["sites"], "get_company", broken_metadata)
        select = Mock()
        m.setattr(CrawlWorkflow, "current_rule", select)
        with pytest.raises(RuntimeError, match="metadata unavailable"):
            crawler.crawl_company(request)
        select.assert_not_called()
    env["workflow"].save_blueprint("co", 1, API_BASE, active=True)
    env["set_handler"](lambda req: _json_page([1], total=1))
    assert crawler.crawl_company(request).verification_outcome == "COMPLETE"


def test_scheduled_partial_retries_are_bounded(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )
    env["set_handler"](lambda req: _json_page([1, 2]))
    request = CrawlRequest(company_id="co", company_name="Example", website=SITE, run_id="bounded")
    result = env["make_service"]().crawl_company(request, scheduled=True)
    assert result.stop_reason == "duplicate_page"
    assert len(env["calls"]) == 6
    assert len(env["jobs"].list_crawl_runs(company_id="co")) == 3


def test_scheduled_retry_recovers_and_stops(env):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )
    pages = iter([_json_page([1]), _json_page([1]), _json_page([1, 2], total=2)])
    env["set_handler"](lambda req: next(pages))
    request = CrawlRequest(company_id="co", company_name="Example", website=SITE, run_id="recovered")
    result = env["make_service"]().crawl_company(request, scheduled=True)
    assert result.verification_outcome == "COMPLETE"
    assert len(env["calls"]) == 3
    assert result.crawl_run_id != request.run_id


def test_failed_checkpoint_read_allows_immediate_resume(env, monkeypatch):
    env["workflow"].save_blueprint(
        "co", 1, {**API_BASE, "pagination": {"mode": "page", "param": "page", "start": 1, "step": 1}}, active=True
    )
    pages = iter([_json_page([1], total=2), _json_page([2], total=2)])
    env["set_handler"](lambda req: next(pages))
    crawler = env["make_service"](batch_page_limit=1)
    crawler.crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE, partial_retry=1))
    payload = env["dispatcher"].pop_next("crawl")["payload"]
    assert payload["partial_retry"] == 1
    request = CrawlRequest.model_validate(payload)
    with monkeypatch.context() as m:
        m.setattr(env["checkpoints"], "load", Mock(side_effect=RuntimeError("Redis interrupted")))
        with pytest.raises(RuntimeError, match="Redis interrupted"):
            crawler.crawl_company(request, scheduled=True)
    assert crawler.crawl_company(request, scheduled=True).verification_outcome == "COMPLETE"
