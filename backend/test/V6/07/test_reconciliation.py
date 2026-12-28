"""Automated tests for V6 Task 7: Job Reconciliation using Verification results."""
from __future__ import annotations

import json
import socket
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qs

import httpx
import pytest

from databases.db import DatabaseConfig, db_connection
from databases.jobs.repository import JobRepository
from databases.jobs.workflow import CrawlWorkflow
from databases.subscriptions.repository import SubscriptionRepository
from services.crawler.blueprint_discovery import DiscoveryLLMContext
from services.crawler.models import CrawlRequest
from services.crawler.pagination import InMemoryPaginationCheckpointStore
from services.crawler.reconciliation import is_candidate_promotable, reconcile_crawl_run
from services.crawler.service import CrawlerService
from services.crawler.verification import VerificationResult
from services.site_access import PublicTransport

SITE = "https://example.org/jobs"
HOSTS = ["example.org"]


class FakeDispatcher:
    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = []

    def enqueue(self, queue: str, *, task_key: str, payload: dict[str, Any]) -> None:
        self.tasks.append({"queue": queue, "task_key": task_key, "payload": payload})


def _vjob(
    idx: int,
    *,
    title: str | None = None,
    url: str | None = None,
    location: str | None = "Toronto",
    employment_type: str | None = "Full-time",
    source_job_id: str | None = None,
) -> dict[str, Any]:
    return {
        "title": title or f"Software Engineer {idx}",
        "canonical_url": url or f"https://example.org/jobs/{idx}",
        "source_job_id": source_job_id or str(idx),
        "location": location,
        "department": "Engineering",
        "employment_type": employment_type,
        "posted_at": 1700000000 + idx,
        "description_snippet": f"Role {idx} description",
        "details": {"source": "test"},
    }


@pytest.fixture
def env(cluster, monkeypatch):
    for key in ("PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("services.site_access.sleep", lambda _s: None)
    monkeypatch.setattr(
        "services.site_access.getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    config = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    sites = SubscriptionRepository(config)
    jobs = JobRepository(config)
    sites.reset_tables()
    jobs.reset_tables()
    wf = CrawlWorkflow(config)
    checkpoints = InMemoryPaginationCheckpointStore()
    dispatcher = FakeDispatcher()
    wire = Mock()
    monkeypatch.setattr(PublicTransport, "handle_request", wire)

    def seed_company(
        company_id: str = "co",
        name: str = "Example",
        career_url: str = SITE,
        *,
        prev_count: int | None = None,
        blueprint: dict[str, Any] | None = None,
        seed_jobs: list[dict[str, Any]] | None = None,
        human_review_needed: bool = False,
    ) -> None:
        sites.create_company(
            company_id=company_id,
            name=name,
            career_url=career_url,
            human_review_needed=human_review_needed,
        )
        if prev_count is not None:
            with db_connection(config) as conn:
                conn.execute(
                    "UPDATE companies SET last_successful_job_count=%s WHERE id=%s",
                    (prev_count, company_id),
                )
        if blueprint is not None:
            wf.save_blueprint(company_id, 1, blueprint, active=True)
        for item in seed_jobs or []:
            with db_connection(config) as conn:
                conn.execute(
                    """INSERT INTO jobs (
                        company_id, company_name, target_job, unique_key, source_job_id,
                        canonical_url, title, location, department, employment_type,
                        description_snippet, details_json, content_hash, extraction_method,
                        is_active, posted_at, first_seen_at, last_seen_at, content_updated_at
                    ) VALUES (%s,%s,'[]',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'blueprint',%s,%s,%s,%s,%s)""",
                    (
                        company_id,
                        json.dumps([name]),
                        item["unique_key"],
                        item.get("source_job_id"),
                        item["canonical_url"],
                        item["title"],
                        item.get("location"),
                        item.get("department"),
                        item.get("employment_type"),
                        item.get("description_snippet"),
                        json.dumps(item.get("details") or {}, sort_keys=True),
                        item.get("content_hash", "a" * 64),
                        item.get("is_active", True),
                        item.get("posted_at"),
                        item.get("first_seen_at", 100),
                        item.get("last_seen_at", 100),
                        item.get("content_updated_at", 100),
                    ),
                )

    def make_crawler(
        *,
        generator: Any = None,
        auto_discover: bool = False,
        auto_reconcile: bool = True,
        batch_page_limit: int = 10,
        use_dispatcher: bool = False,
    ) -> CrawlerService:
        return CrawlerService(
            jobs,
            sub_repo=sites,
            checkpoint_store=checkpoints,
            dispatcher=dispatcher if use_dispatcher else None,
            batch_page_limit=batch_page_limit,
            blueprint_generator=generator,
            auto_discover_blueprints=auto_discover,
            auto_reconcile=auto_reconcile,
        )

    return {
        "config": config,
        "sites": sites,
        "jobs": jobs,
        "wf": wf,
        "wire": wire,
        "checkpoints": checkpoints,
        "dispatcher": dispatcher,
        "seed_company": seed_company,
        "make_crawler": make_crawler,
    }


# ---------------------------------------------------------------------------
# 1. Outcome Matrix: COMPLETE, PARTIAL, INVALID, CONFIRMED_EMPTY
# ---------------------------------------------------------------------------


def test_complete_inserts_updates_touches_deactivates_and_updates_metadata(env):
    env["seed_company"](
        "co_comp",
        "Example",
        prev_count=3,
        human_review_needed=True,
        seed_jobs=[
            {
                "unique_key": "legacy:1",
                "source_job_id": "1",
                "canonical_url": "https://example.org/jobs/1",
                "title": "Software Engineer 1",
                "location": "Toronto",
                "department": "Engineering",
                "employment_type": "Full-time",
                "description_snippet": "Role 1 description",
                "details": {"source": "test"},
                "posted_at": 1700000001,
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 150,
                "content_updated_at": 100,
            },
            {
                "unique_key": "legacy:2",
                "source_job_id": "2",
                "canonical_url": "https://example.org/jobs/2",
                "title": "Old Title 2",
                "location": "Ottawa",
                "employment_type": "Contract",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 150,
                "content_updated_at": 100,
            },
            {
                "unique_key": "legacy:3",
                "source_job_id": "3",
                "canonical_url": "https://example.org/jobs/3",
                "title": "Missing Role 3",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 150,
                "content_updated_at": 100,
            },
            {
                "unique_key": "legacy:4",
                "source_job_id": "4",
                "canonical_url": "https://example.org/jobs/4",
                "title": "Software Engineer 4",
                "location": "Toronto",
                "department": "Engineering",
                "employment_type": "Full-time",
                "description_snippet": "Role 4 description",
                "details": {"source": "test"},
                "posted_at": 1700000004,
                "is_active": False,  # previously inactive -> should reactivate!
                "first_seen_at": 90,
                "last_seen_at": 120,
                "content_updated_at": 90,
            },
        ],
    )

    verified = [
        _vjob(1),  # unchanged (same canonical URL & fields)
        _vjob(2, title="Senior Engineer 2", location="Vancouver", employment_type="Full-time"),  # updated
        _vjob(4),  # reactivated
        _vjob(5),  # brand new
    ]
    verification = VerificationResult(
        outcome="COMPLETE",
        reason="exhausted_matching_total",
        reasons=["exhausted_matching_total"],
        verified_jobs=verified,
        unique_count=4,
        reported_total=4,
        stop_reason="exhausted",
    )

    res = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-complete-1",
        company_id="co_comp",
        company_name=["Example"],
        career_url=SITE,
        verification=verification,
        source_evidence={"type": "json_api", "url": SITE},
        observed_at=500,
    )

    assert res.applied is True and res.deduplicated is False
    assert (res.created_count, res.updated_count, res.unchanged_count, res.deactivated_count) == (1, 2, 1, 1)
    assert res.active_job_count == 4

    by_url = {j["canonical_url"]: j for j in env["jobs"].list_jobs(company_id="co_comp", active_only=False)}
    assert len(by_url) == 5
    # Unchanged j1 preserved first_seen_at & content_updated_at while updating last_seen_at
    assert by_url["https://example.org/jobs/1"]["is_active"] is True
    assert by_url["https://example.org/jobs/1"]["first_seen_at"] == 100
    assert by_url["https://example.org/jobs/1"]["content_updated_at"] == 100
    assert by_url["https://example.org/jobs/1"]["last_seen_at"] == 500
    # Updated j2 kept first_seen_at, updated fields & content_updated_at
    assert by_url["https://example.org/jobs/2"]["title"] == "Senior Engineer 2"
    assert by_url["https://example.org/jobs/2"]["location"] == "Vancouver"
    assert by_url["https://example.org/jobs/2"]["employment_type"] == "Full-time"
    assert by_url["https://example.org/jobs/2"]["first_seen_at"] == 100
    assert by_url["https://example.org/jobs/2"]["content_updated_at"] == 500
    # Missing j3 marked inactive
    assert by_url["https://example.org/jobs/3"]["is_active"] is False
    # Reappearing j4 reactivated
    assert by_url["https://example.org/jobs/4"]["is_active"] is True
    assert by_url["https://example.org/jobs/4"]["first_seen_at"] == 90
    # New j5 inserted
    assert by_url["https://example.org/jobs/5"]["is_active"] is True
    assert by_url["https://example.org/jobs/5"]["first_seen_at"] == 500

    # Career Site metadata updated & human_review_needed cleared
    site = env["sites"].get_company("co_comp")
    assert site["last_crawled_at"] == 500
    assert site["last_successful_job_count"] == 4
    assert site["last_crawl_status"] == "completed"
    assert site["human_review_needed"] is False

    run_row = env["wf"].get_run("run-complete-1")
    assert run_row["verification_status"] == "COMPLETE"
    assert run_row["status"] == "completed"
    assert run_row["reconciled_at"] == 500


def test_reconciliation_matches_existing_jobs_by_normalized_canonical_url(env):
    env["seed_company"](
        "co_norm",
        "Example",
        seed_jobs=[
            {
                "unique_key": "greenhouse:42",
                "source_job_id": "42",
                "canonical_url": "https://example.org/jobs/42",
                "title": "Junior Engineer",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            }
        ],
    )
    verification = VerificationResult(
        outcome="COMPLETE",
        reason="exhausted_board",
        reasons=["exhausted_board"],
        verified_jobs=[_vjob(42, title="Staff Engineer", url="https://EXAMPLE.ORG/jobs/42/?utm_source=feed")],
        unique_count=1,
        stop_reason="exhausted",
    )

    res = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-norm-1",
        company_id="co_norm",
        company_name=["Example"],
        career_url=SITE,
        verification=verification,
        source_evidence={"type": "ats_api", "url": SITE},
        observed_at=600,
    )

    assert res.created_count == 0 and res.updated_count == 1 and res.deactivated_count == 0
    stored = env["jobs"].list_jobs(company_id="co_norm", active_only=False)
    assert len(stored) == 1
    assert stored[0]["unique_key"] == "greenhouse:42"
    assert stored[0]["title"] == "Staff Engineer"


def test_partial_upserts_verified_rows_and_preserves_unseen_jobs_and_baseline(env):
    env["seed_company"](
        "co_part",
        "Example",
        prev_count=50,
        seed_jobs=[
            {
                "unique_key": "u1",
                "canonical_url": "https://example.org/jobs/1",
                "title": "Old Role 1",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            },
            {
                "unique_key": "u2",
                "canonical_url": "https://example.org/jobs/2",
                "title": "Unseen Role 2",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            },
        ],
    )
    verification = VerificationResult(
        outcome="PARTIAL",
        reason="pagination_max_pages_reached",
        reasons=["pagination_max_pages_reached"],
        verified_jobs=[_vjob(1, title="Updated Role 1"), _vjob(3, title="New Role 3")],
        unique_count=2,
        reported_total=50,
        stop_reason="max_pages_reached",
    )

    res = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-partial-1",
        company_id="co_part",
        company_name=["Example"],
        career_url=SITE,
        verification=verification,
        source_evidence={"type": "json_api", "url": SITE},
        observed_at=700,
    )

    assert res.applied is True
    assert (res.created_count, res.updated_count, res.deactivated_count) == (1, 1, 0)
    by_url = {j["canonical_url"]: j for j in env["jobs"].list_jobs(company_id="co_part", active_only=False)}
    assert by_url["https://example.org/jobs/1"]["title"] == "Updated Role 1"
    assert by_url["https://example.org/jobs/2"]["is_active"] is True  # unseen job preserved!
    assert by_url["https://example.org/jobs/3"]["is_active"] is True

    site = env["sites"].get_company("co_part")
    assert site["last_successful_job_count"] == 50  # previous baseline preserved!
    assert site["last_crawl_status"] == "partial"
    assert site["last_crawled_at"] == 700


def test_invalid_preserves_inventory_and_baseline(env):
    env["seed_company"](
        "co_inv",
        "Example",
        prev_count=25,
        seed_jobs=[
            {
                "unique_key": "u1",
                "canonical_url": "https://example.org/jobs/1",
                "title": "Existing Role 1",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            }
        ],
    )
    before = env["jobs"].list_jobs(company_id="co_inv", active_only=False)
    verification = VerificationResult(
        outcome="INVALID",
        reason="unexpected_count_drop: 1 vs previous 25",
        reasons=["unexpected_count_drop: 1 vs previous 25"],
        verified_jobs=[],
        unique_count=0,
        previous_job_count=25,
        stop_reason="exhausted",
    )

    res = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-invalid-1",
        company_id="co_inv",
        company_name=["Example"],
        career_url=SITE,
        verification=verification,
        source_evidence={"type": "html_list", "url": SITE},
        observed_at=800,
    )

    assert res.applied is True
    assert (res.created_count, res.updated_count, res.unchanged_count, res.deactivated_count) == (0, 0, 0, 0)
    assert env["jobs"].list_jobs(company_id="co_inv", active_only=False) == before
    site = env["sites"].get_company("co_inv")
    assert site["last_successful_job_count"] == 25
    assert site["last_crawl_status"] == "invalid"
    assert site["last_crawled_at"] == 800


def test_confirmed_empty_requires_explicit_evidence_and_preserves_active_jobs(env):
    env["seed_company"](
        "co_empty",
        "Example",
        prev_count=10,
        seed_jobs=[
            {
                "unique_key": "u1",
                "canonical_url": "https://example.org/jobs/1",
                "title": "Active Role 1",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            }
        ],
    )
    before = env["jobs"].list_jobs(company_id="co_empty", active_only=False)

    # Without explicit empty_text -> rejected & downgraded to INVALID
    bad_empty = VerificationResult(
        outcome="CONFIRMED_EMPTY",
        reason="confirmed_empty_evidence",
        reasons=["confirmed_empty_evidence"],
        verified_jobs=[],
        unique_count=0,
        stop_reason="exhausted",
    )
    r_bad = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-empty-bad",
        company_id="co_empty",
        company_name=["Example"],
        career_url=SITE,
        verification=bad_empty,
        source_evidence={"type": "empty_only", "url": SITE},  # missing empty_text!
        observed_at=850,
    )
    assert r_bad.outcome == "INVALID"
    assert env["jobs"].list_jobs(company_id="co_empty", active_only=False) == before
    assert env["sites"].get_company("co_empty")["last_crawl_status"] == "invalid"

    # With explicit empty_text -> CONFIRMED_EMPTY, preserves active jobs under complete-only rule
    r_ok = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-empty-ok",
        company_id="co_empty",
        company_name=["Example"],
        career_url=SITE,
        verification=bad_empty,
        source_evidence={"type": "empty_only", "url": SITE, "empty_text": "No openings right now"},
        observed_at=900,
    )
    assert r_ok.outcome == "CONFIRMED_EMPTY" and r_ok.deactivated_count == 0
    assert env["jobs"].list_jobs(company_id="co_empty", active_only=False) == before
    site = env["sites"].get_company("co_empty")
    assert site["last_crawl_status"] == "confirmed_empty"
    assert site["last_successful_job_count"] == 10
    assert site["last_crawled_at"] == 900


# ---------------------------------------------------------------------------
# 2. Candidate Promotion Policy (Scope & Paging Verification + Rollback)
# ---------------------------------------------------------------------------


def test_promote_verified_replacement_only_when_scope_and_paging_pass_and_retain_previous(env):
    v1_rule = {
        "type": "html_list",
        "allowed_hosts": HOSTS,
        "max_pages": 3,
        "selector": ".old",
        "fields": {"title": "h2", "url": "a@href"},
    }
    v2_rule = {
        "type": "json_api",
        "allowed_hosts": HOSTS,
        "max_pages": 5,
        "items": "rows",
        "fields": {"title": "t", "url": "u", "id": "k"},
    }
    env["seed_company"]("co_promo", "Example", blueprint=v1_rule)

    # 1. Candidate fails paging (repeated_cursor) -> MUST NOT promote; v1 stays active!
    v_loop = VerificationResult(
        outcome="PARTIAL",
        reason="pagination_repeated_cursor",
        reasons=["pagination_repeated_cursor"],
        verified_jobs=[_vjob(1)],
        unique_count=1,
        stop_reason="repeated_cursor",
    )
    ok_loop, reason_loop = is_candidate_promotable(
        v2_rule,
        website=SITE,
        final_url=SITE,
        permitted_hosts=set(HOSTS),
        verification=v_loop,
        stop_reason="repeated_cursor",
    )
    assert ok_loop is False and "paging" in reason_loop.lower()

    r_loop = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-promo-loop",
        company_id="co_promo",
        company_name=["Example"],
        career_url=SITE,
        verification=v_loop,
        source_evidence={"type": "json_api", "url": SITE, "pagination": {"stop_reason": "repeated_cursor"}},
        candidate_blueprint=v2_rule,
        permitted_hosts=set(HOSTS),
        observed_at=1000,
    )
    assert r_loop.promoted_blueprint_version is None
    assert r_loop.created_count == 1  # valid partial row still safely upserted
    assert [(b["version"], b["status"]) for b in env["wf"].list_blueprints("co_promo")] == [(1, "active")]

    # 2. Candidate fails scope (unapproved host) -> MUST NOT promote; v1 stays active!
    bad_scope_v2 = {**v2_rule, "allowed_hosts": ["example.org", "attacker.invalid"]}
    v_ok = VerificationResult(
        outcome="COMPLETE",
        reason="exhausted_board",
        reasons=["exhausted_board"],
        verified_jobs=[_vjob(1), _vjob(2)],
        unique_count=2,
        stop_reason="exhausted",
    )
    r_scope = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-promo-scope",
        company_id="co_promo",
        company_name=["Example"],
        career_url=SITE,
        verification=v_ok,
        source_evidence={"type": "json_api", "url": SITE, "pagination": {"stop_reason": "exhausted"}},
        candidate_blueprint=bad_scope_v2,
        permitted_hosts=set(HOSTS),
        observed_at=1010,
    )
    assert r_scope.promoted_blueprint_version is None
    assert [(b["version"], b["status"]) for b in env["wf"].list_blueprints("co_promo")] == [(1, "active")]

    # 3. Candidate passes scope AND paging AND COMPLETE verification -> promoted to v2; v1 retained inactive!
    r_good = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-promo-good",
        company_id="co_promo",
        company_name=["Example"],
        career_url=SITE,
        verification=v_ok,
        source_evidence={"type": "json_api", "url": SITE, "pagination": {"stop_reason": "exhausted"}},
        candidate_blueprint=v2_rule,
        permitted_hosts=set(HOSTS),
        observed_at=1020,
    )
    assert r_good.promoted_blueprint_version == 2
    assert r_good.previous_blueprint_version == 1
    bps = env["wf"].list_blueprints("co_promo")
    assert [(b["version"], b["status"]) for b in bps] == [(1, "inactive"), (2, "active")]
    assert bps[0]["blueprint_json"] == v1_rule  # retained verbatim for rollback!


# ---------------------------------------------------------------------------
# 3. Idempotent Replay of Same run_id (Direct & End-to-End CrawlerService)
# ---------------------------------------------------------------------------


def test_replaying_same_run_id_leaves_jobs_blueprint_and_metadata_unchanged(env):
    v1_rule = {
        "type": "json_api",
        "allowed_hosts": HOSTS,
        "max_pages": 5,
        "items": "rows",
        "total": "total",
        "fields": {"id": "k", "title": "t", "url": "u"},
    }
    v2_rule = {**v1_rule, "max_pages": 8}
    env["seed_company"](
        "co_replay",
        "Example",
        prev_count=2,
        blueprint=v1_rule,
        seed_jobs=[
            {
                "unique_key": "old1",
                "canonical_url": "https://example.org/jobs/1",
                "title": "Eng 1",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            },
            {
                "unique_key": "old2",
                "canonical_url": "https://example.org/jobs/2",
                "title": "Retiring Role",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            },
        ],
    )
    verification = VerificationResult(
        outcome="COMPLETE",
        reason="exhausted_matching_total",
        reasons=["exhausted_matching_total"],
        verified_jobs=[_vjob(1, title="Eng 1 Updated"), _vjob(3, title="Eng 3 New")],
        unique_count=2,
        reported_total=2,
        stop_reason="exhausted",
    )

    first = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-idemp-1",
        company_id="co_replay",
        company_name=["Example"],
        career_url=SITE,
        verification=verification,
        source_evidence={"type": "json_api", "url": SITE, "pagination": {"stop_reason": "exhausted"}},
        candidate_blueprint=v2_rule,
        permitted_hosts=set(HOSTS),
        observed_at=1200,
    )
    assert first.applied is True and first.deduplicated is False and first.promoted_blueprint_version == 2

    jobs_snapshot = env["jobs"].list_jobs(company_id="co_replay", active_only=False)
    bps_snapshot = env["wf"].list_blueprints("co_replay")
    site_snapshot = env["sites"].get_company("co_replay")
    run_snapshot = env["wf"].get_run("run-idemp-1")

    # Replay the EXACT SAME run_id (even with later timestamp & altered jobs!) -> strict no-op!
    replay_verification = VerificationResult(
        outcome="COMPLETE",
        reason="exhausted_matching_total",
        reasons=["exhausted_matching_total"],
        verified_jobs=[_vjob(99, title="Should Never Be Inserted")],
        unique_count=1,
        reported_total=1,
        stop_reason="exhausted",
    )
    replay = reconcile_crawl_run(
        config=env["config"],
        sub_repo=env["sites"],
        run_id="run-idemp-1",
        company_id="co_replay",
        company_name=["Example"],
        career_url=SITE,
        verification=replay_verification,
        source_evidence={"type": "json_api", "url": SITE, "pagination": {"stop_reason": "exhausted"}},
        candidate_blueprint={**v2_rule, "max_pages": 12},
        permitted_hosts=set(HOSTS),
        observed_at=9999,
    )

    assert replay.applied is False and replay.deduplicated is True
    assert env["jobs"].list_jobs(company_id="co_replay", active_only=False) == jobs_snapshot
    assert env["wf"].list_blueprints("co_replay") == bps_snapshot
    assert env["sites"].get_company("co_replay") == site_snapshot
    assert env["wf"].get_run("run-idemp-1") == run_snapshot


# ---------------------------------------------------------------------------
# 4. End-to-End CrawlerService Integration (All Outcomes, Multi-Batch Candidate
#    Promotion, Discovery + Reconciliation, and Task Replay)
# ---------------------------------------------------------------------------


def test_crawler_service_reconciles_complete_partial_empty_invalid_and_deduplicates_replay(env):
    api_rule = {
        "type": "json_api",
        "allowed_hosts": HOSTS,
        "max_pages": 2,
        "items": "rows",
        "total": "total",
        "next": "next",
        "fields": {"id": "k", "title": "t", "url": "u", "employment_type": "emp"},
    }
    env["seed_company"](
        "co_e2e",
        "Example",
        prev_count=2,
        blueprint=api_rule,
        seed_jobs=[
            {
                "unique_key": "k1",
                "canonical_url": "https://example.org/jobs/1",
                "title": "Engineer 1",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            },
            {
                "unique_key": "k2",
                "canonical_url": "https://example.org/jobs/2",
                "title": "Retiring Engineer 2",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            },
        ],
    )

    crawler = env["make_crawler"](auto_reconcile=True)

    # 1. COMPLETE crawl: updates /jobs/1, inserts /jobs/3, deactivates /jobs/2
    env["wire"].side_effect = [
        httpx.Response(
            200,
            json={
                "total": 2,
                "rows": [
                    {"k": "1", "t": "Senior Engineer 1", "u": "/jobs/1", "emp": "Full-time"},
                    {"k": "3", "t": "Staff Engineer 3", "u": "/jobs/3", "emp": "Co-op"},
                ],
            },
        )
    ]
    r1 = crawler.crawl_company(
        CrawlRequest(company_id="co_e2e", company_name="Example", website=SITE, run_id="e2e-run-1")
    )
    assert r1.status == "completed" and r1.verification_outcome == "COMPLETE"
    assert r1.reconciled is True and r1.deduplicated is False
    assert (r1.created_count, r1.updated_count, r1.deactivated_count) == (1, 1, 1)
    assert env["wire"].call_count == 1

    active_after_r1 = {j["canonical_url"]: j for j in env["jobs"].list_jobs(company_id="co_e2e", active_only=True)}
    assert set(active_after_r1.keys()) == {"https://example.org/jobs/1", "https://example.org/jobs/3"}
    assert active_after_r1["https://example.org/jobs/3"]["employment_type"] == "Co-op"
    site_after_r1 = env["sites"].get_company("co_e2e")
    assert site_after_r1["last_successful_job_count"] == 2
    assert site_after_r1["last_crawl_status"] == "completed"

    # 2. Replay the exact same run_id -> ZERO HTTP calls, deduplicated=True, zero DB changes!
    jobs_snap = env["jobs"].list_jobs(company_id="co_e2e", active_only=False)
    bps_snap = env["wf"].list_blueprints("co_e2e")
    r1_replay = crawler.crawl_company(
        CrawlRequest(company_id="co_e2e", company_name="Example", website=SITE, run_id="e2e-run-1")
    )
    assert r1_replay.deduplicated is True and r1_replay.reconciled is False
    assert env["wire"].call_count == 1  # ZERO new HTTP requests!
    assert env["jobs"].list_jobs(company_id="co_e2e", active_only=False) == jobs_snap
    assert env["wf"].list_blueprints("co_e2e") == bps_snap
    assert env["sites"].get_company("co_e2e") == site_after_r1

    # 3. PARTIAL crawl (hits max_pages=2 with next link remaining): inserts /jobs/4, preserves /jobs/1 & /jobs/3 & baseline=2
    env["wire"].side_effect = [
        httpx.Response(200, json={"total": 4, "next": "/jobs?page=2", "rows": [{"k": "4", "t": "ML Engineer 4", "u": "/jobs/4"}]}),
        httpx.Response(200, json={"total": 4, "next": "/jobs?page=3", "rows": [{"k": "5", "t": "Data Engineer 5", "u": "/jobs/5"}]}),
    ]
    r2 = crawler.crawl_company(
        CrawlRequest(company_id="co_e2e", company_name="Example", website=SITE, run_id="e2e-run-2")
    )
    assert r2.status == "partial" and r2.verification_outcome == "PARTIAL"
    assert r2.reconciled is True and r2.created_count == 2 and r2.deactivated_count == 0
    active_after_r2 = {j["canonical_url"] for j in env["jobs"].list_jobs(company_id="co_e2e", active_only=True)}
    assert active_after_r2 == {
        "https://example.org/jobs/1",
        "https://example.org/jobs/3",
        "https://example.org/jobs/4",
        "https://example.org/jobs/5",
    }
    assert env["sites"].get_company("co_e2e")["last_successful_job_count"] == 2  # baseline preserved!
    assert env["sites"].get_company("co_e2e")["last_crawl_status"] == "partial"

    # 4. INVALID crawl (0 rows, no empty_text): preserves ALL 4 active jobs & baseline
    env["wire"].side_effect = [httpx.Response(200, json={"rows": []})]
    r3 = crawler.crawl_company(
        CrawlRequest(company_id="co_e2e", company_name="Example", website=SITE, run_id="e2e-run-3")
    )
    assert r3.status == "failed" and r3.verification_outcome == "INVALID"
    assert r3.deactivated_count == 0
    assert {j["canonical_url"] for j in env["jobs"].list_jobs(company_id="co_e2e", active_only=True)} == active_after_r2
    assert env["sites"].get_company("co_e2e")["last_successful_job_count"] == 2
    assert env["sites"].get_company("co_e2e")["last_crawl_status"] == "invalid"


def test_multibatch_discovery_promotes_candidate_only_after_final_batch_verification(env):
    env["seed_company"](
        "co_mb",
        "Example",
        seed_jobs=[
            {
                "unique_key": "stale",
                "canonical_url": "https://example.org/jobs/stale",
                "title": "Stale Role",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            }
        ],
    )

    def llm(ctx: DiscoveryLLMContext) -> dict[str, Any]:
        return {
            "type": "html_list",
            "allowed_hosts": HOSTS,
            "max_pages": 5,
            "selector": ".job",
            "fields": {"title": "b", "url": "a@href", "id": "@data-id"},
            "next": 'a[rel="next"]',
        }

    p1 = '<div class="job" data-id="1"><b>Role 1</b><a href="/jobs/1">Go</a></div><a rel="next" href="/jobs?page=2">Next</a>'
    p2 = '<div class="job" data-id="2"><b>Role 2</b><a href="/jobs/2">Go</a></div><a rel="next" href="/jobs?page=3">Next</a>'
    p3 = '<div class="job" data-id="3"><b>Role 3</b><a href="/jobs/3">Go</a></div>'
    env["wire"].side_effect = [
        httpx.Response(200, text=p1),
        httpx.Response(200, text=p2),
        httpx.Response(200, text=p3),
    ]

    crawler = env["make_crawler"](
        generator=llm,
        auto_discover=True,
        auto_reconcile=True,
        batch_page_limit=2,
        use_dispatcher=True,
    )

    # Batch 0 hits batch_page_limit=2: candidate stays 'candidate' (NOT prematurely promoted), jobs NOT yet reconciled!
    r0 = crawler.crawl_company(
        CrawlRequest(company_id="co_mb", company_name="Example", website=SITE, run_id="mb-run-1")
    )
    assert r0.status == "running" and r0.continuation_queued is True and r0.reconciled is False
    assert [(b["version"], b["status"]) for b in env["wf"].list_blueprints("co_mb")] == [(1, "candidate")]
    assert [j["canonical_url"] for j in env["jobs"].list_jobs(company_id="co_mb", active_only=True)] == [
        "https://example.org/jobs/stale"
    ]

    # Batch 1 finishes page 3 -> COMPLETE -> promotes v1 to 'active', creates 1/2/3, deactivates 'stale'!
    payload = env["dispatcher"].tasks[0]["payload"]
    r1 = crawler.crawl_company(
        CrawlRequest(**{k: v for k, v in payload.items() if k in CrawlRequest.model_fields})
    )
    assert r1.status == "completed" and r1.verification_outcome == "COMPLETE" and r1.reconciled is True
    assert (r1.created_count, r1.deactivated_count) == (3, 1)
    assert [(b["version"], b["status"]) for b in env["wf"].list_blueprints("co_mb")] == [(1, "active")]
    assert {j["canonical_url"] for j in env["jobs"].list_jobs(company_id="co_mb", active_only=True)} == {
        "https://example.org/jobs/1",
        "https://example.org/jobs/2",
        "https://example.org/jobs/3",
    }
    assert env["sites"].get_company("co_mb")["last_successful_job_count"] == 3
    assert env["wire"].call_count == 3  # pages 1, 2, 3 fetched ONCE each!

    # Replay final continuation batch -> deduplicated no-op, ZERO new HTTP calls!
    snap_jobs = env["jobs"].list_jobs(company_id="co_mb", active_only=False)
    snap_site = env["sites"].get_company("co_mb")
    r1_replay = crawler.crawl_company(
        CrawlRequest(**{k: v for k, v in payload.items() if k in CrawlRequest.model_fields})
    )
    assert r1_replay.deduplicated is True and r1_replay.reconciled is False
    assert env["wire"].call_count == 3
    assert env["jobs"].list_jobs(company_id="co_mb", active_only=False) == snap_jobs
    assert env["sites"].get_company("co_mb") == snap_site


def test_multibatch_candidate_not_promoted_when_batch1_hits_paging_loop(env):
    old_v1 = {
        "type": "json_api",
        "allowed_hosts": HOSTS,
        "max_pages": 2,
        "items": "rows",
        "fields": {"id": "k", "title": "t", "url": "u"},
    }
    env["seed_company"](
        "co_mb_loop",
        "Example",
        prev_count=5,
        blueprint=old_v1,
        seed_jobs=[
            {
                "unique_key": "keep",
                "canonical_url": "https://example.org/jobs/keep",
                "title": "Existing Role",
                "is_active": True,
                "first_seen_at": 100,
                "last_seen_at": 100,
                "content_updated_at": 100,
            }
        ],
    )
    # Stage a candidate v2 (with cursor pagination) on a running crawl where v1 is STILL active
    cand_v2 = {
        "type": "json_api",
        "allowed_hosts": HOSTS,
        "max_pages": 5,
        "items": "rows",
        "next": "next",
        "fields": {"id": "k", "title": "t", "url": "u"},
        "pagination": {"mode": "cursor", "param": "cursor"},
    }
    env["wf"].save_blueprint("co_mb_loop", 2, cand_v2, active=False)

    # Simulate batch 0 already handed off with cursor=c2, and batch 1 receives repeated cursor=c2!
    env["wire"].side_effect = [
        httpx.Response(200, json={"next": "c2", "rows": [{"k": "1", "t": "Eng 1", "u": "/jobs/1"}]}),
        httpx.Response(200, json={"next": "c2", "rows": [{"k": "2", "t": "Eng 2", "u": "/jobs/2"}]}),
    ]
    crawler = env["make_crawler"](auto_reconcile=True, batch_page_limit=1, use_dispatcher=True)
    # Claim & execute batch 0 directly on candidate v2 via CrawlRequest(blueprint_version=2)
    tok = env["wf"].claim_discovery("co_mb_loop", "mb-loop-1", ttl=300, company_name="Example", career_url=SITE)
    assert tok is not None
    # Execute batch 0 staged + pending_work pointing to cursor=c2
    next_req = {"method": "GET", "url": f"{SITE}?cursor=c2", "mode": "cursor", "cursor": "c2", "param": "cursor", "base_url": SITE, "pages_fetched": 1}
    env["checkpoints"].save(
        "mb-loop-1",
        {
            "run_id": "mb-loop-1",
            "company_id": "co_mb_loop",
            "blueprint_version": 2,
            "batch_number": 1,
            "pages_fetched": 1,
            "next_request": next_req,
            "seen_ids": ["1"],
            "seen_urls": ["https://example.org/jobs/1"],
            "visited_requests": [f"GET {SITE}"],
            "visited_cursors": [],
            "reported_total": None,
            "discovered_rule": None,
            "active_paging": {"mode": "cursor", "param": "cursor", "start": 1, "step": 1, "location": "query", "cursor_path": None},
            "base_url": SITE,
            "site_url": SITE,
            "board_info": None,
        },
    )
    assert env["wf"].handoff_candidate_batch(
        tok,
        candidate_version=2,
        jobs=[_vjob(1)],
        next_request=next_req,
    )

    # Batch 1 returns repeated cursor c2 -> PARTIAL -> upserts valid rows, preserves 'keep', DOES NOT promote v2!
    env["wire"].side_effect = [
        httpx.Response(200, json={"next": "c2", "rows": [{"k": "2", "t": "Eng 2", "u": "/jobs/2"}]}),
    ]
    r1 = crawler.crawl_company(
        CrawlRequest(
            company_id="co_mb_loop",
            company_name="Example",
            website=SITE,
            run_id="mb-loop-1",
            blueprint_version=2,
            batch_number=1,
            expected_checkpoint=next_req,
            reconcile=True,
        )
    )
    assert r1.verification_outcome == "PARTIAL" and "repeated_cursor" in (r1.verification_reason or "")
    assert r1.reconciled is True and r1.deactivated_count == 0
    # Unseen 'keep' job preserved AND valid jobs 1, 2 upserted
    active_urls = {j["canonical_url"] for j in env["jobs"].list_jobs(company_id="co_mb_loop", active_only=True)}
    assert active_urls == {"https://example.org/jobs/keep", "https://example.org/jobs/1", "https://example.org/jobs/2"}
    # Candidate v2 was NOT promoted; v1 remains active!
    bps = {b["version"]: b["status"] for b in env["wf"].list_blueprints("co_mb_loop")}
    assert bps[1] == "active" and bps[2] != "active"
    assert env["sites"].get_company("co_mb_loop")["last_successful_job_count"] == 5


@pytest.mark.parametrize("after_write", [False, True])
def test_replay_completes_interrupted_site_update(env, monkeypatch, after_write):
    env["seed_company"]("retry", "Retry", blueprint={
        "type": "json_api", "allowed_hosts": HOSTS, "max_pages": 1, "items": "rows",
        "fields": {"title": "title", "url": "link"}})
    env["wire"].return_value = httpx.Response(200, json={"rows": [{"title": "Engineer", "link": "/1"}]})
    service = env["make_crawler"](auto_reconcile=True)
    request = CrawlRequest(company_id="retry", company_name="Retry", website=SITE, run_id="meta-run")
    record = env["sites"].record_crawl_metadata

    def interrupt(*args, **kwargs):
        if after_write:
            record(*args, **kwargs)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as m:
        m.setattr(env["sites"], "record_crawl_metadata", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            service.crawl_company(request)
    before = env["jobs"].list_jobs(company_id="retry")
    if after_write:
        env["sites"].flag_human_review("retry")
    assert service.crawl_company(request).deduplicated
    assert env["sites"].get_company("retry")["last_successful_job_count"] == 1
    assert bool(env["sites"].get_company("retry")["human_review_needed"]) == after_write
    assert env["jobs"].list_jobs(company_id="retry") == before
    assert env["wire"].call_count == 1


def test_location_array_and_qualifications_round_trip(env):
    rule = {"type": "json_api", "max_pages": 10, "allowed_hosts": HOSTS, "items": "jobs", "total": "total",
            "fields": {"title": "title", "url": "url", "locations": "locations",
                       "qualifications": "qualifications"}}
    env["seed_company"](blueprint=rule)
    crawler = env["make_crawler"]()
    for level in ("Junior", "Senior"):
        row = {"title": "Engineer", "url": SITE + "/1", "locations": ["Toronto, ON", "London"],
               "qualifications": [level, "Python"]}
        env["wire"].return_value = httpx.Response(200, json={"jobs": [row], "total": 1})
        result = crawler.crawl_company(CrawlRequest(company_id="co", company_name="Example", website=SITE))
        assert result.verification_outcome == "COMPLETE"
        job, = env["jobs"].list_jobs(company_id="co")
        assert job["locations"] == row["locations"]
        assert job["qualifications"] == level + "\nPython"
