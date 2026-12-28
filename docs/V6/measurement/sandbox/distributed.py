"""Local load and failure experiments using the V6 application code."""
import math
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from databases.db import DatabaseConfig, db_connection, _crud_pool
from databases.jobs.repository import JobRepository
from databases.jobs.workflow import CrawlWorkflow
from services.scheduler.cloud_tasks_client import InMemoryCloudTasksDispatcher
from measure import offline, save


@pytest.fixture
def db(cluster, monkeypatch):
    cfg = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    monkeypatch.setenv("DB_POOL_SIZE", "8")
    JobRepository(cfg)
    pool = _crud_pool(cfg, 8)
    try:
        yield cfg
    finally:
        pool.close()
        _crud_pool.cache_clear()


def jobs(site, start, count):
    return [{"canonical_url": f"https://{site}.invalid/jobs/{i}", "title": f"Engineer {i}"}
            for i in range(start, start + count)]


def percentile(samples, p):
    return sorted(samples)[math.ceil(p * len(samples)) - 1]


def test_scale(db):
    flow = CrawlWorkflow(db)
    sites = [f"load{i}" for i in range(200)]
    for site in sites:
        flow.save_blueprint(site, 1, {}, active=True)
    volume, rates, tails = [], [], []
    # Rotate order so each concurrency level runs first, middle and last.
    for trial, order in enumerate([(1, 4, 8), (4, 8, 1), (8, 1, 4)]):
        for workers in order:
            prefix = f"scale-{trial}-{workers}-"
            def work(site):
                start = time.perf_counter()
                worker = CrawlWorkflow(db)
                token = worker.claim(site, prefix + site, 1, ttl=60)
                assert token
                batch = jobs(site, 0, 50)
                assert worker.advance(token, 0, None, batch + batch[:10], outcome="COMPLETE")
                return (time.perf_counter() - start) * 1000

            start = time.perf_counter()
            with ThreadPoolExecutor(workers) as executor:
                durations = list(executor.map(work, sites))
            elapsed = time.perf_counter() - start
            with db_connection(db) as conn:
                counts = conn.execute("""SELECT count(*) AS runs, sum(n) AS rows,
                    min(n) AS smallest, count(*) FILTER (WHERE status='completed') AS completed
                    FROM (SELECT r.id,r.status,count(s.canonical_url) AS n FROM crawl_runs r
                    LEFT JOIN staged_jobs s ON r.id=s.run_id WHERE r.id LIKE %s
                    GROUP BY r.id,r.status) t""", (prefix + "%",)).fetchone()
            assert counts["runs"] == counts["completed"] == len(sites)
            assert counts["smallest"] == 50 and counts["rows"] == 10000
            key = dict(trial=trial+1, workers=workers)
            volume.append(dict(**key, runs=counts["runs"], input_rows=len(sites)*60,
                               staged_rows=int(counts["rows"])))
            rates.append(dict(**key, seconds=round(elapsed, 5),
                              runs_per_second=round(len(sites)/elapsed, 2),
                              staged_rows_per_second=round(int(counts["rows"])/elapsed, 2)))
            tails.append(dict(**key, **{f"p{p}_ms": round(percentile(durations, p/100), 3)
                                        for p in (50, 95, 99)},
                              samples_ms=[round(x, 3) for x in durations]))
    save("volume", volume)
    save("throughput", rates)
    save("tail_latency", tails)


def test_races(db):
    flow = CrawlWorkflow(db)
    results = []
    with ThreadPoolExecutor(8) as executor:
        for i in range(100):
            site = f"race{i}"
            flow.save_blueprint(site, 1, {}, active=True)
            barrier = Barrier(8, timeout=10)

            def compete(n):
                barrier.wait()
                return CrawlWorkflow(db).claim(site, f"{site}-{n}", 1, ttl=60)

            winners = [t for t in executor.map(compete, range(8)) if t]
            assert len(winners) == 1
            assert flow.advance(winners[0], 0, None, [], outcome="CONFIRMED_EMPTY")
            results.append(len(winners))
    save("lease_contention", dict(contenders=8, winners_by_round=results))


def test_resume(db):
    samples = []
    for i in range(50):
        site = f"resume{i}"
        first = CrawlWorkflow(db)
        first.save_blueprint(site, 1, {}, active=True)
        checkpoint = {"page": 2}
        token = first.claim(site, site, 1, ttl=60)
        assert first.advance(token, 0, None, jobs(site, 0, 25), next_request=checkpoint)
        lost = first.claim(site, site, 1, ttl=60, batch=1, expected=checkpoint)
        assert lost
        with db_connection(db) as conn:
            conn.execute("UPDATE company_leases SET expires_at='-infinity' WHERE owner=%s", (lost,))
        start = time.perf_counter()
        replacement = CrawlWorkflow(db)
        saved = replacement.get_run(site)["checkpoint"]
        fresh = replacement.claim(site, site, 1, ttl=60, batch=1, expected=saved)
        assert fresh and fresh != lost
        assert not first.advance(lost, 1, saved, jobs(site, 99, 1), outcome="COMPLETE")
        assert replacement.advance(fresh, 1, saved, jobs(site, 25, 25), outcome="COMPLETE")
        samples.append(round(1000*(time.perf_counter()-start), 3))
        assert {j["canonical_url"] for j in replacement.get_staged_jobs(site)} == {
            j["canonical_url"] for j in jobs(site, 0, 50)}
        assert replacement.get_run(site)["status"] == "completed"
    save("checkpoint_recovery", dict(recovered=len(samples), stale_writes_rejected=len(samples),
                                     p95_ms=percentile(samples, .95), samples_ms=samples))


def test_retries():
    rows = []
    for transient, permanent in [(0, 0), (20, 0), (20, 5)]:
        queue = InMemoryCloudTasksDispatcher(max_attempts=3)
        for i in range(10000):
            assert queue.enqueue("crawl", task_key=f"item-{i}", payload={"i": i})[0]
        attempts = 0
        completed = set()
        while task := queue.pop_next("crawl"):
            attempts += 1
            bucket = task["payload"]["i"] % 100
            if bucket < permanent or (bucket < permanent+transient and not task["retry_count"]):
                queue.requeue_on_failure("crawl", task, "injected")
            else:
                assert task["task_key"] not in completed
                completed.add(task["task_key"])
        dead = queue.dead_letter["crawl"]
        assert len(dead) == permanent*100 and len(completed)+len(dead) == 10000
        assert attempts == 10000 + 100*(transient+2*permanent)
        rows.append(dict(transient_pct=transient, permanent_pct=permanent, tasks=10000,
                         attempts=attempts, amplification=attempts/10000,
                         completed=len(completed), dead_letters=len(dead)))
    save("retry_amplification", rows)
