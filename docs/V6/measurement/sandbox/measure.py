"""Explicitly invoked measurements. No scheduled jobs, provider API or production DB."""
import gzip
import json
import socket
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from psycopg_pool import PoolTimeout

from databases.db import DatabaseConfig, db_connection, _crud_pool
from services.crawler.extractors import DeterministicExtractor
from services.scheduler.cloud_tasks_client import InMemoryCloudTasksDispatcher

ROOT = Path(__file__).resolve().parent
crawl = import_module("V6.06.test_blueprint_discovery")
crawler_env = crawl.env
email_env = import_module("V6.08.test_emailing").env


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def local_only(sock, address):
        if sock.family != socket.AF_UNIX:
            raise AssertionError("Network access disabled")
        return connect(sock, address)
    connect = socket.socket.connect
    monkeypatch.setattr(socket.socket, "connect", local_only)


def save(folder, rows):
    (ROOT / folder / "results.json").write_text(json.dumps(rows, indent=2) + "\n")


def test_backlog():
    archive = ROOT.parents[1] / "sandbox/mozilla.json.gz"
    with gzip.open(archive) as f:
        jobs = json.load(f)["jobs"]
    assert len(jobs) == 129
    rows = []
    for workers, retry_every in [(1, 0), (4, 0), (4, 5)]:
        samples = []
        for _ in range(5):
            queue = InMemoryCloudTasksDispatcher()
            for i in range(100):
                queue.enqueue("crawl", task_key=str(i), payload={"index": i})

            def process(task):
                time.sleep(0.01)  # controlled I/O delay
                if retry_every and not task["retry_count"] and task["payload"]["index"] % retry_every == 0:
                    return False
                extractor = DeterministicExtractor()
                assert len({extractor._extract_greenhouse(j, "").source_job_id for j in jobs}) == 129
                return True

            done = set()
            attempts = 0
            start = time.perf_counter()
            with ThreadPoolExecutor(workers) as pool:
                while queue.describe_queue("crawl")["pending_count"]:
                    batch = queue.list_pending_tasks("crawl", limit=100)
                    tasks = [queue.pop_next("crawl") for _ in batch]
                    for task, ok in zip(tasks, pool.map(process, tasks)):
                        attempts += 1
                        if ok:
                            done.add(task["task_key"])
                        else:
                            assert queue.requeue_on_failure("crawl", task, "injected") == "retrying"
            samples.append(round(time.perf_counter() - start, 4))
            assert len(done) == 100 and not queue.dead_letter["crawl"]
            assert attempts == (120 if retry_every else 100)
        median = statistics.median(samples)
        rows.append(dict(workers=workers, tasks=len(done), attempts=attempts,
                         drain_seconds=samples, median_seconds=median,
                         tasks_per_second=round(len(done)/median, 2)))
    save("backlog", rows)


def test_rules(crawler_env):
    env = crawler_env
    rule = dict(type="html_list", allowed_hosts=crawl.BASE_HOSTS, max_pages=3, selector=".card",
                fields={"title": "h2", "url": "a@href", "id": "@data-id"})
    env["seed_company"](blueprint=rule)
    rows = []
    for selector in ["card", "card", "new", "new", "new", "latest", "latest", "latest"]:
        html = ''.join(f'<div class="{selector}" data-id="{i}"><h2>Engineer {i}</h2>'
                       f'<a href="/jobs/{i}">View</a></div>' for i in (201, 202))
        env["wire"].side_effect = [httpx.Response(200, text=html)]
        generator = Mock(return_value={**rule, "selector": "." + selector})
        result = env["make_crawler"](generator=generator).crawl_company(
            crawl.CrawlRequest(company_id="co", company_name="Example", website=crawl.SITE))
        assert result.verification_outcome == "COMPLETE" and len(result.staged_jobs) == 2
        rows.append(dict(layout=selector, version=result.blueprint_version,
                         generator_calls=generator.call_count, hit=not generator.called))
    hits = sum(r["hit"] for r in rows)
    assert hits == 6
    save("rule_reuse", dict(hits=hits, hit_rate=hits/len(rows), runs=rows))


@pytest.mark.parametrize("mode", ["normal", "receipt", "ambiguous"])
def test_delivery(email_env, tmp_path, monkeypatch, mode):
    service = email_env
    accepted = []
    original = service.email_provider.send

    def record(message):
        result = original(message)
        if not result.deduplicated:
            accepted.append(message.digest_id)
        return result

    send = Mock(side_effect=record)
    monkeypatch.setattr(service.email_provider, "send", send)

    def deliver():
        return service.send_digest_for_user(user_id="alice", digest_key=mode)

    if mode == "ambiguous":
        service.email_provider = Mock()
        service.email_provider.name = "smtp"
        send = service.email_provider.send
        send.side_effect = SystemExit
        with pytest.raises(SystemExit):
            deliver()
    elif mode == "receipt":
        with monkeypatch.context() as m:
            m.setattr(service.user_repo, "mark_digest_sent", Mock(side_effect=SystemExit))
            with pytest.raises(SystemExit):
                deliver()
    else:
        deliver()
    statuses = [deliver().status for _ in range(10)]
    messages = len(list(tmp_path.glob("*.eml")))
    assert send.call_count == (2 if mode == "receipt" else 1)
    assert len(accepted) == messages
    assert messages == int(mode != "ambiguous")
    assert statuses[-1] == ("skipped_ambiguous" if mode == "ambiguous" else "skipped_already_sent")
    (ROOT / "duplicate_alerts" / (mode + ".json")).write_text(json.dumps(dict(
        attempts=11, provider_calls=send.call_count, files=messages, retries=statuses,
        accepted=len(accepted), duplicate_rate=(len(accepted)-len(set(accepted)))/len(accepted) if accepted else None), indent=2) + "\n")


def test_pool(cluster, monkeypatch):
    cfg = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    monkeypatch.setenv("DB_POOL_SIZE", "4")
    pool = _crud_pool(cfg, 4)
    rows = []

    def probe(_):
        try:
            with db_connection(cfg) as db:
                db.execute("SELECT pg_sleep(0.025)")
            return True
        except PoolTimeout:
            return False

    try:
        with ThreadPoolExecutor(8) as workers:
            for held in (0, 3, 4, 0):
                with ExitStack() as stack:
                    for _ in range(held):
                        stack.enter_context(db_connection(cfg))
                    start = time.perf_counter()
                    outcomes = list(workers.map(probe, range(8)))
                    elapsed = time.perf_counter() - start
                    failures = outcomes.count(False)
                    rows.append(dict(held=held, attempts=8, timeouts=failures,
                                     exhaustion_rate=failures/8, seconds=round(elapsed, 3)))
                    assert failures == (8 if held == 4 else 0)
    finally:
        pool.close()
        _crud_pool.cache_clear()
    save("pool_exhaustion", rows)
