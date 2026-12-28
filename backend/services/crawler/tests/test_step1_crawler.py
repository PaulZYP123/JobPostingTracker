"""Verification tests for V2 Roadmap Step 1 against MySQL."""

from __future__ import annotations

import json
import os
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from databases.jobs.repository import JobRepository, MySQLConfig
from services.crawler.app import create_app
from services.crawler.extractors import (
    CareerSiteFetcher,
    DeterministicExtractor,
    DiscoveryResult,
    ExtractionError,
    RawJobCandidate,
)
from services.crawler.models import CrawlRequest, RetryExtractionsRequest
from services.crawler.tests.legacy_service import LegacyCrawlerService
from services.crawler.utils import compute_content_hash


REPO_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(REPO_ROOT / ".env")


@pytest.fixture()
def mysql_test_config() -> MySQLConfig:
    test_db = os.getenv("MYSQL_TEST_DATABASE", "jobalerts_jobs_test")
    return MySQLConfig.from_env(database_override=test_db)


@pytest.fixture()
def repo(mysql_test_config: MySQLConfig) -> JobRepository:
    repository = JobRepository(config=mysql_test_config)
    repository.reset_tables()
    yield repository
    repository.reset_tables()


class FakeFetcher:
    """Controllable fetcher for verifying all Step 1 invariants deterministically."""

    def __init__(self, responses: list[DiscoveryResult | Exception]) -> None:
        self._responses = list(responses)
        self.call_count = 0

    def discover(self, website: str, max_jobs: int | None = None) -> DiscoveryResult:
        self.call_count += 1
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FlakyExtractor(DeterministicExtractor):
    """Fails once on demand so retry-without-redownload can be verified."""

    def __init__(self, fail_once: bool = True) -> None:
        super().__init__()
        self.fail_once = fail_once
        self.extract_calls = 0

    def extract(self, candidate: RawJobCandidate):
        self.extract_calls += 1
        if self.fail_once:
            self.fail_once = False
            raise ExtractionError("Simulated transient extraction failure")
        return super().extract(candidate)


def _greenhouse_candidate(
    job_id: int,
    title: str,
    location: str = "San Francisco, CA",
    updated_at: str = "2026-12-01T10:00:00Z",
    first_published: str = "2026-11-20T09:00:00Z",
) -> RawJobCandidate:
    payload = {
        "id": job_id,
        "title": title,
        "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{job_id}",
        "location": {"name": location},
        "departments": [{"name": "Engineering"}],
        "updated_at": updated_at,
        "first_published": first_published,
        "content": f"<p>Role description for {title}</p>",
    }
    raw = json.dumps(payload, sort_keys=True)
    return RawJobCandidate(
        unique_key=f"greenhouse:{job_id}",
        canonical_url=payload["absolute_url"],
        content_type="json",
        raw_content=raw,
        content_hash=compute_content_hash(raw),
        source_job_id=str(job_id),
        parser_hint="greenhouse",
    )


def test_repeated_crawl_dedupes_updates_changed_and_skips_unchanged(repo: JobRepository) -> None:
    extractor = FlakyExtractor(fail_once=False)
    c1 = _greenhouse_candidate(101, "Backend Engineer", "Remote")
    c2_v1 = _greenhouse_candidate(102, "ML Engineer", "New York, NY")
    c2_v2 = _greenhouse_candidate(
        102, "Senior ML Engineer", "New York, NY", updated_at="2026-12-05T10:00:00Z"
    )

    fetcher = FakeFetcher(
        [
            DiscoveryResult(strategy_used="structured_api:greenhouse", candidates=[c1, c2_v1], is_complete=True),
            DiscoveryResult(strategy_used="structured_api:greenhouse", candidates=[c1, c2_v2], is_complete=True),
        ]
    )
    service = LegacyCrawlerService(repository=repo, fetcher=fetcher, deterministic_extractor=extractor)

    req = CrawlRequest(
        company_name=["Acme Corp"],
        website="https://boards.greenhouse.io/acme",
        target_job=["Backend Engineer", "ML Engineer"],
    )
    r1 = service.crawl_company(req)
    assert r1.status == "completed"
    assert r1.company_name == ["Acme Corp"]
    assert r1.target_job == ["Backend Engineer", "ML Engineer"]
    assert r1.created_count == 2
    assert r1.updated_count == 0
    assert extractor.extract_calls == 2

    j1_before = repo.get_job_by_unique_key("acme-corp", "greenhouse:101")
    j2_before = repo.get_job_by_unique_key("acme-corp", "greenhouse:102")
    assert j1_before is not None and j2_before is not None
    assert j1_before["company_name"] == ["Acme Corp"]
    assert j1_before["target_job"] == ["Backend Engineer", "ML Engineer"]
    # All timestamps are integer Unix epoch seconds (2026-11-20T09:00:00Z == 1795165200)
    assert isinstance(j1_before["posted_at"], int)
    assert isinstance(j1_before["first_seen_at"], int)
    assert j1_before["posted_at"] == 1795165200
    assert j1_before["first_seen_at"] != j1_before["posted_at"]

    time.sleep(1.1)

    r2 = service.crawl_company(req)
    assert r2.status == "completed"
    assert r2.created_count == 0
    assert r2.unchanged_count == 1
    assert r2.updated_count == 1
    assert extractor.extract_calls == 3

    all_jobs = repo.list_jobs(company_id="acme-corp", active_only=False)
    assert len(all_jobs) == 2

    j1_after = repo.get_job_by_unique_key("acme-corp", "greenhouse:101")
    j2_after = repo.get_job_by_unique_key("acme-corp", "greenhouse:102")
    assert j1_after is not None and j2_after is not None
    assert j1_after["first_seen_at"] == j1_before["first_seen_at"]
    assert j1_after["content_updated_at"] == j1_before["content_updated_at"]
    assert j1_after["last_seen_at"] > j1_before["last_seen_at"]
    assert j2_after["title"] == "Senior ML Engineer"
    assert j2_after["first_seen_at"] == j2_before["first_seen_at"]
    assert j2_after["content_updated_at"] > j2_before["content_updated_at"]


def test_failed_and_partial_crawls_do_not_deactivate_jobs(repo: JobRepository) -> None:
    c1 = _greenhouse_candidate(201, "Staff Engineer")
    c2 = _greenhouse_candidate(202, "Data Engineer")

    fetcher = FakeFetcher(
        [
            DiscoveryResult(strategy_used="structured_api:greenhouse", candidates=[c1, c2], is_complete=True),
            RuntimeError("503 Service Unavailable"),
            DiscoveryResult(strategy_used="structured_api:greenhouse", candidates=[c1], is_complete=False),
            DiscoveryResult(strategy_used="structured_api:greenhouse", candidates=[c1], is_complete=True),
        ]
    )
    service = LegacyCrawlerService(repository=repo, fetcher=fetcher)
    req = CrawlRequest(company_name="Beta Inc", website="https://boards.greenhouse.io/beta")

    r1 = service.crawl_company(req)
    assert r1.created_count == 2
    assert len(repo.list_jobs(company_id="beta-inc", active_only=True)) == 2

    r2 = service.crawl_company(req)
    assert r2.status == "failed"
    assert r2.deactivated_count == 0
    assert len(repo.list_jobs(company_id="beta-inc", active_only=True)) == 2

    r3 = service.crawl_company(req)
    assert r3.status == "partial"
    assert r3.deactivated_count == 0
    assert len(repo.list_jobs(company_id="beta-inc", active_only=True)) == 2

    r4 = service.crawl_company(req)
    assert r4.status == "completed"
    assert r4.deactivated_count == 1
    active = repo.list_jobs(company_id="beta-inc", active_only=True)
    assert len(active) == 1
    assert active[0]["source_job_id"] == "201"


def test_failed_extraction_retries_from_preserved_snapshot_without_redownload(
    repo: JobRepository,
) -> None:
    c1 = _greenhouse_candidate(301, "Platform Engineer")
    fetcher = FakeFetcher(
        [DiscoveryResult(strategy_used="structured_api:greenhouse", candidates=[c1], is_complete=True)]
    )
    extractor = FlakyExtractor(fail_once=True)
    service = LegacyCrawlerService(repository=repo, fetcher=fetcher, deterministic_extractor=extractor)

    req = CrawlRequest(company_name="Gamma LLC", website="https://boards.greenhouse.io/gamma")
    r1 = service.crawl_company(req)
    assert r1.status == "partial"
    assert r1.extraction_failed_count == 1
    assert len(repo.list_jobs(company_id="gamma-llc", active_only=False)) == 0
    assert len(repo.list_failed_snapshots(company_id="gamma-llc")) == 1
    assert fetcher.call_count == 1

    retry_res = service.retry_failed_extractions(RetryExtractionsRequest(company_id="gamma-llc"))
    assert retry_res.attempted == 1
    assert retry_res.succeeded == 1
    assert retry_res.still_failed == 0
    assert fetcher.call_count == 1

    jobs = repo.list_jobs(company_id="gamma-llc", active_only=True)
    assert len(jobs) == 1
    assert jobs[0]["title"] == "Platform Engineer"


def test_http_api_health_and_jobs_endpoints(
    mysql_test_config: MySQLConfig, repo: JobRepository
) -> None:
    app = create_app(mysql_config=mysql_test_config)
    client = TestClient(app)

    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["database_engine"] == mysql_test_config.engine

    res = client.get("/jobs")
    assert res.status_code == 200
    assert res.json() == []


def test_scheduled_url_reconciliation_and_reactivation(repo: JobRepository) -> None:
    known = _greenhouse_candidate(1, "Original title")
    removed = _greenhouse_candidate(2, "Removed role")
    new = _greenhouse_candidate(3, "New role")
    # The provider changed the ID, content and tracking parameters for a known URL.
    relisted = replace(
        _greenhouse_candidate(4, "Revised title"),
        canonical_url=known.canonical_url + "/?utm_source=referral",
    )
    strategy = "structured_api:greenhouse"
    current = DiscoveryResult(strategy, [relisted, new, new])
    extractor = FlakyExtractor(fail_once=False)
    service = LegacyCrawlerService(repo, FakeFetcher([
        DiscoveryResult(strategy, [known, removed]),
        current, current,
        DiscoveryResult(strategy, [known, new, removed]),
        DiscoveryResult(strategy, [known, _greenhouse_candidate(5, "")]),
        DiscoveryResult(strategy, []),
    ]), extractor)
    req = CrawlRequest(company_id="acme", company_name="Acme", website="https://boards.greenhouse.io/acme")
    assert service.crawl_company(req, scheduled=True).created_count == 2
    result = service.crawl_company(req, scheduled=True)
    assert (result.discovered_count, result.created_count, result.unchanged_count) == (2, 1, 1)
    assert result.deactivated_count == 1
    saved = repo.get_job_by_unique_key("acme", known.unique_key)
    assert saved["title"] == "Original title" and saved["last_crawl_run_id"] == result.crawl_run_id
    assert {job["canonical_url"] for job in repo.list_jobs(company_id="acme")} == {
        known.canonical_url, new.canonical_url
    }
    assert service.crawl_company(req, scheduled=True).unchanged_count == 2
    assert len(repo.list_jobs(company_id="acme", active_only=False)) == 3
    assert service.crawl_company(req, scheduled=True).unchanged_count == 3
    assert len(repo.list_jobs(company_id="acme")) == 3
    assert extractor.extract_calls == 3
    failed = service.crawl_company(req, scheduled=True)
    assert failed.status == "partial" and failed.extraction_failed_count == 1
    assert len(repo.list_jobs(company_id="acme")) == 3
    assert service.crawl_company(req, scheduled=True).deactivated_count == 3


def test_scheduled_workday_persists_partial_results_and_protects_missing(repo: JobRepository) -> None:
    fixtures = Path(__file__).parent / "fixtures" / "workday"
    pages = iter(["single", "error", "first", "error", "first", "first", "second", "last"])

    def handle(request):
        name = next(pages)
        return httpx.Response(
            503 if name == "error" else 200, content=(fixtures / f"{name}.json").read_bytes()
        )

    req = CrawlRequest(company_id="board", company_name="Board", website="https://board.wd5.myworkdayjobs.com/External")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        service = LegacyCrawlerService(repo, CareerSiteFetcher(client))
        assert service.crawl_company(req, scheduled=True).created_count == 1
        assert service.crawl_company(req, scheduled=True).status == "failed"
        partial = service.crawl_company(req, scheduled=True)
        assert partial.status == "partial" and partial.created_count == 2
        capped = service.crawl_company(req.model_copy(update={"max_jobs": 1}), scheduled=True)
        assert capped.status == "partial"
        assert len(repo.list_jobs(company_id="board")) == 3
        complete = service.crawl_company(req, scheduled=True)
        assert complete.status == "completed" and complete.deactivated_count == 1
        assert complete.unchanged_count == complete.created_count == 2
        assert len(repo.list_jobs(company_id="board")) == 4
