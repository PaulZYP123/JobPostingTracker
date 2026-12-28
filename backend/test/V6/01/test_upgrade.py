from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import subprocess

import psycopg
import pytest

from databases.db import db_connection
from databases.jobs.repository import JobRepository
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from databases.jobs.workflow import CrawlWorkflow


def snapshot(cfg):
    with db_connection(cfg) as conn:
        return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()
                for table in ("users", "companies", "subscriptions", "jobs", "crawl_tasks",
                              "notification_tasks", "notification_digests", "notification_digest_jobs")}


def test_upgrade_repeat_and_restore(config, tmp_path):
    before = snapshot(config)
    assert [len(rows) for rows in before.values()] == [2, 1, 2, 1, 1, 1, 1, 1]
    env = dict(os.environ, PGHOST=config.host, PGUSER=config.user, PGPORT="5432")
    dump = tmp_path / "v5.dump"
    subprocess.run(["pg_dump", "-Fc", "-f", dump, config.database], env=env, check=True)
    for _ in range(2):
        users = UserRepository(config)
        SubscriptionRepository(config)
        JobRepository(config)
        after = snapshot(config)
        for table, rows in before.items():
            assert [{k: row[k] for k in rows[0]} for row in after[table]] == rows
        assert users.get_user("u2")["notification_turned_on"] is False
        assert users.get_user("u1")["notification_turned_on"] is True
        assert users.get_user("u1")["target_employment_type"] == []
        assert after["companies"][0]["last_successful_job_count"] is None
    users.update_user("u1", notification_turned_on=False, target_employment_type=["Intern", "Intern"])
    users = UserRepository(config)
    row = users.upsert_user(email="one@example.invalid")
    assert not row["notification_turned_on"] and row["target_employment_type"] == ["Intern"]
    assert users.update_user("u1", target_employment_type=[])["target_employment_type"] == []
    assert not users.create_user(email="new@example.invalid", notification_turned_on=False)["notification_turned_on"]
    subprocess.run(["createdb", "restored"], env=env, check=True)
    try:
        subprocess.run(["pg_restore", "-e", "-d", "restored", dump], env=env, check=True)
        assert snapshot(replace(config, database="restored")) == before
    finally:
        subprocess.run(["dropdb", "restored"], env=env, check=True)


@pytest.fixture
def workflow(config):
    JobRepository(config)
    flow = CrawlWorkflow(config)
    flow.save_blueprint("c1", 1, {"type": "feed"}, active=True)
    return flow


def test_version_and_active_constraints(workflow, config):
    workflow.save_blueprint("c1", 2, {"type": "feed"})
    with pytest.raises(psycopg.errors.UniqueViolation):
        workflow.save_blueprint("c1", 3, {}, active=True)
    with pytest.raises(psycopg.errors.UniqueViolation):
        workflow.save_blueprint("c1", 2, {})
    with db_connection(config) as conn:
        row = conn.execute("SELECT * FROM blueprints WHERE status='active'").fetchone()
        assert row["blueprint_json"] == {"type": "feed"} and row["fail_count"] == 0


def test_lease_and_replayed_batches(workflow, config):
    def claim(run):
        return workflow.claim("c1", run, 1, ttl=60)

    with ThreadPoolExecutor(2) as pool:
        tokens = list(pool.map(claim, ["r1", "r1"]))
    assert tokens.count(None) == 1
    old = next(t for t in tokens if t)
    assert claim("r2") is None
    with db_connection(config) as conn:
        conn.execute("UPDATE company_leases SET expires_at=clock_timestamp()-interval '1 second'")
    new = claim("r1")
    assert new and new != old
    jobs = [{"canonical_url": "https://example.invalid/2", "title": "Developer"}]
    assert not workflow.advance(old, 0, None, jobs, outcome="COMPLETE")
    assert workflow.advance(new, 0, None, jobs, next_request={"page": 2})
    assert not workflow.advance(new, 0, None, jobs, next_request={"page": 2})
    assert claim("r1") is None
    assert workflow.claim("c1", "r1", 2, ttl=60, batch=1, expected={"page": 2}) is None
    resumed = workflow.claim("c1", "r1", 1, ttl=60, batch=1, expected={"page": 2})
    assert not workflow.advance(resumed, 1, {"page": 3}, [], outcome="COMPLETE")
    assert workflow.advance(resumed, 1, {"page": 2}, jobs, outcome="COMPLETE")
    assert claim("r1") is None
    JobRepository(config).finish_crawl_run(run_id="r1", status="failed")
    assert not workflow.advance(resumed, 1, {"page": 2}, [], outcome="INVALID")
    with db_connection(config) as conn:
        assert conn.execute("SELECT count(*) FROM staged_jobs").fetchone()["count"] == 1
        pending = conn.execute("SELECT * FROM pending_work").fetchall()
        assert len(pending) == 1 and pending[0]["submitted_at"] is not None
        run = conn.execute("SELECT * FROM crawl_runs WHERE id='r1'").fetchone()
        assert run["verification_status"] == "COMPLETE" and run["batch_number"] == 2
        assert run["blueprint_version"] == 1 and run["checkpoint"] is None


def test_failed_batch_rolls_back_and_replacement_fences_old_run(workflow, config):
    owner = workflow.claim("c1", "old", 1, ttl=60)
    with pytest.raises(psycopg.errors.CheckViolation):
        workflow.advance(owner, 0, None, [{"canonical_url": "valid"}, {"canonical_url": ""}],
                         next_request={"page": 2})
    with db_connection(config) as conn:
        assert not conn.execute("SELECT * FROM staged_jobs").fetchall()
        assert not conn.execute("SELECT * FROM pending_work").fetchall()
        assert conn.execute("SELECT batch_number FROM crawl_runs").fetchone()["batch_number"] == 0
        conn.execute("UPDATE company_leases SET expires_at=now()")
    replacement = workflow.claim("c1", "new", 1, ttl=60)
    assert workflow.advance(replacement, 0, None, [], outcome="PARTIAL")
    assert not workflow.advance(owner, 0, None, [], outcome="COMPLETE")
    assert workflow.claim("c1", "old", 1, ttl=60) is None


def test_type_preferences_and_disabled_delivery(config):
    from services.notification.service import NotificationService

    users = UserRepository(config)
    service = NotificationService(job_repo=JobRepository(config), user_repo=users,
                                  sub_repo=SubscriptionRepository(config), email_provider=None)
    users.update_user("u1", locations=[], target_employment_type=["Intern"])
    with db_connection(config) as conn:
        conn.execute("UPDATE jobs SET unique_key='new-job', posted_at=1700000101")
    assert service.select_eligible_jobs_for_user("u1") == []
    users.update_user("u1", target_employment_type=[])
    assert [j["unique_key"] for j in service.select_eligible_jobs_for_user("u1")] == ["new-job"]
    users.update_user("u1", notification_turned_on=False)
    assert service.send_digest_for_user(user_id="u1").job_count == 0
    assert users.get_user("u1")["last_notified_at"] == 1700000100


def test_upgrade_missing_job_column_and_existing_opt_out(config):
    with db_connection(config) as conn:
        conn.execute("ALTER TABLE jobs DROP COLUMN employment_type")
        conn.execute("ALTER TABLE users ADD COLUMN notification_turned_on BOOLEAN DEFAULT FALSE")
    JobRepository(config)
    users = UserRepository(config)
    assert not users.get_user("u1")["notification_turned_on"]
    with db_connection(config) as conn:
        assert conn.execute("SELECT employment_type FROM jobs").fetchone()["employment_type"] is None


def test_mysql_to_postgres_preference_conversion():
    from databases.migration.migrate_mysql_to_postgres import MIGRATION_SPECS, _convert_row

    table = next(spec.tables[0] for spec in MIGRATION_SPECS if spec.logical_name == "users")
    source = dict.fromkeys(table.columns)
    source.update(notification_turned_on=0, target_employment_type='["Intern","Full-time"]')
    converted = dict(zip(table.columns, _convert_row(source, table)))
    assert converted["notification_turned_on"] is False
    assert converted["target_employment_type"] == ["Intern", "Full-time"]
