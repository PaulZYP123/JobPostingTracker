"""Task 12. Real PostgreSQL restore, Redis pending entries and pagination replay."""
from dataclasses import replace
from pathlib import Path
import socket
import sys
import subprocess
import time
from uuid import uuid4

import httpx
import psycopg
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
from services.scheduler.cloud_tasks_client import InMemoryCloudTasksDispatcher
from services.site_access import PublicTransport

BACKEND = Path(__file__).resolve().parents[3]
SITE = "https://example.org/jobs"
RULE = dict(type="json_api", items="rows", total="total", allowed_hosts=["example.org"],
            max_pages=5, fields=dict(id="id", title="title", url="url"),
            pagination=dict(mode="page", param="page", start=1, step=1))


@pytest.fixture
def store(tmp_path):
    sock = tmp_path / "redis.sock"
    with subprocess.Popen(["redis-server", "--port", "0", "--unixsocket", str(sock),
                           "--dir", str(tmp_path), "--save", "", "--appendonly", "no"],
                          stdout=subprocess.DEVNULL) as proc:
        try:
            for _ in range(100):
                if sock.exists():
                    break
                time.sleep(.02)
            yield f"unix://{sock}"
        finally:
            proc.terminate()


@pytest.fixture
def db(cluster, monkeypatch):
    for key in ("PGHOST", "PGHOSTADDR", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE",
                "PGSSLMODE", "PGSERVICE", "SCHEMA_MANAGED", "CRUD_SCHEMA_MANAGED",
                "DB_POOL_SIZE", "CRUD_POOL_SIZE"):
        monkeypatch.delenv(key, raising=False)
    name = "recovery_" + uuid4().hex
    with psycopg.connect(host=cluster, user="tester", dbname="postgres", autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    cfg = DatabaseConfig(cluster, 5432, "tester", "", name, "postgres")
    UserRepository(cfg).upsert_user(user_id="alice", email="alice@example.test")
    SubscriptionRepository(cfg).upsert_company(company_id="co", name="Example", career_url=SITE)
    JobRepository(cfg)
    CrawlWorkflow(cfg).save_blueprint("co", 1, RULE, active=True)
    with db_connection(cfg) as conn:
        conn.execute("""INSERT INTO jobs (company_id,company_name,target_job,unique_key,canonical_url,
            title,details_json,content_hash,extraction_method,first_seen_at,last_seen_at,content_updated_at)
            VALUES ('co','["Example"]','[]','seed','https://example.org/seed','Seed',
                    '{}',repeat('a',64),'feed',1,2,2)""")
    return cfg


def test_restore_and_detect_drift(db, tmp_path, monkeypatch):
    from scripts.recovery import snapshot, differences

    SubscriptionRepository(db).subscribe(user_id="alice", company_id="co")
    with db_connection(db) as conn:
        # Django migrations leave gaps in column numbers that pg_restore compacts.
        conn.execute("CREATE TABLE migrated(id int, retired int, current_value int)")
        conn.execute("ALTER TABLE migrated DROP COLUMN retired")
        conn.execute("CREATE TABLE django_session(session_key text PRIMARY KEY, session_data text, expire_date timestamptz)")
        conn.execute("INSERT INTO django_session VALUES ('private-key','private-data',now())")
        conn.execute("CREATE SEQUENCE recovery_seq")
        conn.execute("SELECT nextval('recovery_seq')")
        conn.execute("""INSERT INTO notification_digests(id,user_id,scheduled_for,status,created_at,sent_at)
                        VALUES ('mail','alice','slot','sent',1,2)""")
    restored = replace(db, database=db.database + "_copy")
    def tools(config):
        return ["-h", config.host, "-U", config.user, "-p", "5432"]
    archive = tmp_path / "backup.dump"
    subprocess.run(["pg_dump", *tools(db), "-Fc", "-f", archive, db.database], check=True)
    subprocess.run(["createdb", *tools(db), restored.database], check=True)
    subprocess.run(["pg_restore", *tools(db), "-e", "-d", restored.database, archive], check=True)
    def read(config):
        with db_connection(config) as conn:
            return snapshot(conn)
    source = read(db)
    assert "private-" not in str(source)
    assert differences(source, read(restored)) == []
    services = tmp_path / "services.conf"
    services.write_text("".join(
        f"[{label}]\nhost={cfg.host}\nuser=tester\nport=5432\ndbname={cfg.database}\n"
        for label, cfg in [("original", db), ("restored", restored)]
    ))
    monkeypatch.setenv("PGSERVICEFILE", str(services))
    cli = [sys.executable, BACKEND / "scripts/recovery.py"]
    manifest = tmp_path / "manifest.json"
    monkeypatch.setenv("PGSERVICE", "original")
    subprocess.run([*cli, "capture", manifest], check=True)
    monkeypatch.setenv("PGSERVICE", "restored")
    subprocess.run([*cli, "compare", manifest], check=True)
    with db_connection(restored) as conn:
        conn.execute("UPDATE django_session SET session_data='changed'")
        conn.execute("UPDATE jobs SET is_active=false")
        conn.execute("UPDATE notification_digests SET sent_at=3")
        conn.execute("UPDATE subscriptions SET is_active=false")
        conn.execute("UPDATE blueprints SET version=2")
        conn.execute("SELECT nextval('recovery_seq')")
        conn.execute("DROP INDEX idx_users_active")
    assert subprocess.run([*cli, "compare", manifest]).returncode == 1
    changed = differences(source, read(restored))
    assert set(changed) >= {"django_session", "jobs", "notification_digests", "subscriptions",
                            "blueprints", "sequence:recovery_seq", "schema"}


def test_consumer_crash_after_commit(db, store, monkeypatch):
    monkeypatch.syspath_prepend(str(BACKEND / "services/crud-api"))
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "settings")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    import django
    django.setup()
    from gateway_views import build_stream_operation_handler
    from redis_streams import AdapterStreamWorker, RedisStreamTransport, StreamOperationRequest

    transport = RedisStreamTransport(redis_url=store)
    sites = SubscriptionRepository(db)
    def worker(name):
        handler = build_stream_operation_handler(user_repo=UserRepository(db), sub_repo=sites,
                                                stream_backend_name=transport.backend_name)
        return AdapterStreamWorker(transport=transport, handler=handler,
                                   consumer_name=name, inflight_wait_seconds=0)
    old = worker("old")
    req = StreamOperationRequest("request-1", "subscriptions_create", "POST", "/subscriptions",
                                 {}, {}, {"company_id": "co"}, {"user_id": "alice", "authenticated": True})
    cursor = transport.snapshot_response_cursor()
    entry = transport.publish_request(req)
    first = transport.read_worker_batch(consumer_name="old")[0]
    def crash(*args):
        raise SystemExit
    with monkeypatch.context() as patch:
        patch.setattr(transport, "complete_idempotency", crash)
        with pytest.raises(SystemExit):
            old._process_one(*first)
    old.stop()
    row = sites.list_subscriptions(user_id="alice")[0]
    new = worker("new")
    reclaimed = transport.claim_stale_requests(consumer_name="new", min_idle_ms=0)
    assert reclaimed[0][0] == entry
    client = redis.Redis.from_url(store, decode_responses=True)
    pending = lambda: client.xpending_range(transport.request_stream, transport.consumer_group, "-", "+", 10)
    assert pending()[0]["consumer"] == "new"
    new._process_one(*reclaimed[0], reclaimed=True)
    assert pending()  # The crashed worker's Redis lock has not expired yet.
    transport.release_idempotency(new._resolve_idempotency_key(req))
    forbidden = replace(req, request_id="request-2", body={"company_id": "co", "user_id": "alice"},
                        actor={"user_id": "bob", "authenticated": True})
    transport.publish_request(forbidden)
    new._process_one(*transport.read_worker_batch(consumer_name="new")[0])
    new._process_one(*transport.claim_stale_requests(consumer_name="new", min_idle_ms=0)[0], reclaimed=True)
    response = transport.wait_for_response(req.request_id, cursor=cursor, timeout_seconds=1)
    assert response.status_code == 201 and response.body["id"] == row["id"]
    denied = transport.wait_for_response(forbidden.request_id, cursor=cursor, timeout_seconds=1)
    assert denied.status_code == 403 and "id" not in denied.body
    assert not pending() and client.xlen(transport.response_stream) == 2
    assert sites.list_subscriptions(user_id="alice") == [row]
    with db_connection(db) as conn:
        assert conn.execute("SELECT count(*) AS n FROM stream_write_receipts").fetchone()["n"] == 1
    new.stop()


@pytest.mark.parametrize("mode", ["expired", "stale", "changed", "incomplete"])
def test_checkpoint_replay(db, store, monkeypatch, mode):
    monkeypatch.setattr("services.site_access.getaddrinfo",
                        lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])
    calls = []
    def send(self, request):
        page = int(request.url.params.get("page", 1))
        calls.append(page)
        ids = [1, 2] if page == 1 else [3, 4]
        if len(calls) > 1 and mode == "changed" and page == 1:
            ids = [5, 6]
        if mode == "incomplete" and page == 2:
            ids = []
        return httpx.Response(200, json={"total": 4, "rows": [
            dict(id=str(i), title=f"Engineer {i}", url=f"/jobs/{i}") for i in ids]})
    monkeypatch.setattr(PublicTransport, "handle_request", send)
    checkpoints = RedisPaginationCheckpointStore.from_url(store)
    jobs = JobRepository(db)
    service = CrawlerService(jobs, sub_repo=SubscriptionRepository(db), checkpoint_store=checkpoints,
                             dispatcher=InMemoryCloudTasksDispatcher(), auto_reconcile=True,
                             auto_discover_blueprints=False)
    req = CrawlRequest(company_id="co", company_name=["Example"], website=SITE, batch_page_limit=1)
    first = service.crawl_company(req)
    run = first.crawl_run_id
    assert first.continuation_queued
    if mode == "stale":
        checkpoints.save(run, dict(checkpoints.load(run), company_id="other"))
    else:
        assert redis.Redis.from_url(store).expire(checkpoints.key(run), 0)
    replay_start = len(calls)
    continuation = req.model_copy(update=dict(run_id=run, batch_number=1, blueprint_version=1,
                                               expected_checkpoint=first.next_request))
    result = service.crawl_company(continuation)
    assert calls[replay_start] == 1
    active = jobs.list_jobs(company_id="co", active_only=True)
    if mode in ("expired", "stale"):
        assert result.verification_outcome == "COMPLETE"
        assert sorted(j["source_job_id"] for j in result.staged_jobs) == ["1", "2", "3", "4"]
    else:
        assert result.verification_outcome != "COMPLETE"
        assert any(j["title"] == "Seed" for j in active)
    assert service.crawl_company(continuation).deduplicated
    assert jobs.list_jobs(company_id="co", active_only=True) == active


def test_revision_switch_requires_paused_drained_and_compatible():
    from scripts.recovery import switch_revision
    events = []
    def run(*args):
        events.append(args)
        if "describe" in args:
            return "PAUSED"
        if "list" in args:
            return ""
    for blocked in ("RUNNING", "task"):
        with pytest.raises(RuntimeError):
            switch_revision(lambda *args: blocked if ("describe" in args) == (blocked == "RUNNING") else run(*args),
                            "v6-stg-api", "v6-stg-api-00001-abc", [])
    with pytest.raises(RuntimeError):
        switch_revision(run, "v6-stg-api", "v6-stg-api-00001-abc", ["schema"])
    with pytest.raises(ValueError):
        switch_revision(run, "v6-prod-api", "v6-prod-api-00001-abc", [])
    assert not any("update-traffic" in args for args in events)
    for rev in ["v6-stg-api-00002-def", "v6-stg-api-00001-abc"]:
        switch_revision(run, "v6-stg-api", rev, [])
    assert sum("update-traffic" in args for args in events) == 2
    assert not any("resume" in args for args in events)


def test_interrupted_write_and_concurrent_retries(db):
    from concurrent.futures import ThreadPoolExecutor
    from databases.write_receipts import execute_once

    sites = SubscriptionRepository(db)
    def create(_):
        sites.create_subscription(user_id="alice", company_id="co", target_jobs=[],
                                  target_locations=[], include_existing_jobs=False)
        return 201, {"created": True}

    def interrupted(req):
        create(req)
        raise RuntimeError("interrupt before receipt")

    with pytest.raises(RuntimeError, match="interrupt before receipt"):
        execute_once(db, "test", "one", interrupted, None)
    assert not sites.list_subscriptions(user_id="alice")
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: execute_once(db, "test", "one", create, None), range(2)))
    assert results == [(201, {"created": True})] * 2
    assert execute_once(db, "test", "different", create, None)[0] == 409
    assert len(sites.list_subscriptions(user_id="alice")) == 1


def test_reclaim_scans_past_recent_entries(store, monkeypatch):
    monkeypatch.syspath_prepend(str(BACKEND / "services/crud-api"))
    from redis_streams import RedisStreamTransport, StreamOperationRequest

    transport = RedisStreamTransport(redis_url=store)
    for number in range(11):
        last = transport.publish_request(StreamOperationRequest(
            str(number), "health", "GET", "/health", {}, {}, None, {}))
    transport.read_worker_batch(consumer_name="old", count=11)
    transport.client.xclaim(transport.request_stream, transport.consumer_group, "old", 0,
                            [last], idle=120000)
    def claim():
        return transport.claim_stale_requests(consumer_name="new", min_idle_ms=60000, count=1)
    assert claim() == []
    assert claim()[0][0] == last
