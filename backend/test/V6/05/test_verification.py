"""Task 5 automated tests: crawl result verification (COMPLETE, PARTIAL, CONFIRMED_EMPTY, INVALID)."""
from __future__ import annotations

import ast
import gzip
import json
import socket
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from bs4 import BeautifulSoup

from databases.db import DatabaseConfig, db_connection
from databases.jobs.repository import JobRepository
from databases.jobs.workflow import CrawlWorkflow
from databases.subscriptions.repository import SubscriptionRepository
from services.crawler.extractors import DeterministicExtractor
from services.crawler.models import CrawlRequest
from services.crawler.service import CrawlerService
from services.crawler.verification import verify_crawl
from services.site_access import PublicTransport

SITE = "https://example.org/jobs"
HOSTS = ["example.org"]


def _job(idx: int, *, title: str | None = None, url: str | None = None, jid: str | None = None) -> dict:
    return {
        "title": f"Engineer {idx}" if title is None else title,
        "canonical_url": f"https://example.org/jobs/{idx}" if url is None else url,
        "source_job_id": str(idx) if jid is None else jid,
        "location": "Toronto",
        "employment_type": "Full-time",
    }


def test_complete_when_exhausted_with_matching_or_absent_total():
    rows = [_job(1), _job(2), _job(3)]
    res_total = verify_crawl(
        rows,
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        reported_total=3,
        stop_reason="exhausted",
        previous_job_count=3,
    )
    assert res_total.outcome == "COMPLETE"
    assert res_total.unique_count == 3 and res_total.duplicates_removed == 0
    assert res_total.reason == "exhausted_matching_total"

    res_no_total = verify_crawl(
        rows,
        allowed_hosts=HOSTS,
        source_evidence={"type": "html_list", "url": SITE},
        reported_total=None,
        stop_reason="exhausted",
        previous_job_count=4,
    )
    assert res_no_total.outcome == "COMPLETE"
    assert res_no_total.reason == "exhausted_board"


@pytest.mark.parametrize("kwargs,expected_fragment", [
    ({"stop_reason": "repeated_cursor"}, "repeated_cursor"),
    ({"stop_reason": "repeated_request"}, "repeated_request"),
    ({"stop_reason": "duplicate_page"}, "duplicate_page"),
    ({"stop_reason": "failed_fetch"}, "failed_fetch"),
    ({"stop_reason": "max_pages_reached"}, "max_pages_reached"),
    ({"stop_reason": "pagination_discovery_failed"}, "pagination_discovery_failed"),
    ({"stop_reason": "batch_limit_reached"}, "batch_limit_reached"),
    ({"stop_reason": "exhausted", "capped": True}, "capped"),
    ({"stop_reason": "exhausted", "paging_controls": {"next": "https://example.org/jobs?page=2"}}, "more_pages"),
    ({"stop_reason": "exhausted", "reported_total": 10}, "incomplete_total"),
    ({"stop_reason": "exhausted", "source_evidence": {"type": "feed", "url": SITE}}, "feed"),
])
def test_partial_when_valid_rows_have_unproven_or_incomplete_coverage(kwargs, expected_fragment):
    base = dict(
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        reported_total=None,
        previous_job_count=100,  # Large prior baseline does not falsely turn partial into INVALID
    )
    base.update(kwargs)
    res = verify_crawl([_job(1), _job(2)], **base)
    assert res.outcome == "PARTIAL"
    assert res.unique_count == 2
    assert expected_fragment in res.reason


def test_confirmed_empty_requires_explicit_evidence_and_no_contradictions():
    ok = verify_crawl(
        [],
        allowed_hosts=HOSTS,
        source_evidence={"type": "empty_only", "url": SITE, "empty_text": "No openings"},
        reported_total=0,
        stop_reason="exhausted",
        previous_job_count=50,
    )
    assert ok.outcome == "CONFIRMED_EMPTY"
    assert "empty" in ok.reason and ok.unique_count == 0

    # Zero jobs without explicit empty evidence -> INVALID
    unexplained = verify_crawl(
        [],
        allowed_hosts=HOSTS,
        source_evidence={"type": "html_list", "url": SITE},
        stop_reason="exhausted",
    )
    assert unexplained.outcome == "INVALID" and "zero" in unexplained.reason

    # Contradictory: empty evidence alongside listings -> INVALID
    contradictory_rows = verify_crawl(
        [_job(1)],
        allowed_hosts=HOSTS,
        source_evidence={"type": "html_list", "url": SITE, "empty_text": "No openings"},
        stop_reason="exhausted",
    )
    assert contradictory_rows.outcome == "INVALID" and "contradict" in contradictory_rows.reason

    # Contradictory: empty evidence with positive reported_total -> INVALID
    contradictory_total = verify_crawl(
        [],
        allowed_hosts=HOSTS,
        source_evidence={"type": "empty_only", "url": SITE, "empty_text": "No openings"},
        reported_total=5,
        stop_reason="exhausted",
    )
    assert contradictory_total.outcome == "INVALID"

    # Empty evidence after a failed fetch -> INVALID
    failed_empty = verify_crawl(
        [],
        allowed_hosts=HOSTS,
        source_evidence={"type": "empty_only", "url": SITE, "empty_text": "No openings"},
        stop_reason="failed_fetch",
    )
    assert failed_empty.outcome == "INVALID"


@pytest.mark.parametrize("bad_row,expected_fragment", [
    (_job(1, title=""), "title"),
    (_job(1, title="   "), "title"),
    (_job(1, title="A"), "title"),
    ({"canonical_url": "https://example.org/jobs/1"}, "title"),
    (_job(1, url=""), "canonical_url"),
    ({"title": "Software Engineer"}, "canonical_url"),
    (_job(1, url="http://127.0.0.1/jobs/1"), "url"),
    (_job(1, url="javascript:alert(1)"), "url"),
    (_job(1, url="/jobs/1"), "url"),
    (_job(1, url="https://user:pass@example.org/jobs/1"), "url"),
])
def test_invalid_on_missing_fields_or_invalid_urls(bad_row, expected_fragment):
    res = verify_crawl(
        [bad_row],
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        stop_reason="exhausted",
    )
    assert res.outcome == "INVALID"
    assert res.verified_jobs == []
    assert expected_fragment in res.reason


def test_invalid_on_wrong_board_or_off_scope_host():
    off_host = verify_crawl(
        [_job(1, url="https://other.org/jobs/1")],
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        stop_reason="exhausted",
    )
    assert off_host.outcome == "INVALID" and "host" in off_host.reason

    wrong_ats_meta = verify_crawl(
        [_job(1, url="https://boards.greenhouse.io/otherco/jobs/1")],
        allowed_hosts=["boards.greenhouse.io", "boards-api.greenhouse.io"],
        source_evidence={"type": "ats_api", "provider": "greenhouse", "board": "otherco", "url": SITE},
        expected_board="co",
        stop_reason="exhausted",
    )
    assert wrong_ats_meta.outcome == "INVALID" and "board" in wrong_ats_meta.reason

    wrong_ats_listing = verify_crawl(
        [_job(1, url="https://boards.greenhouse.io/wrongco/jobs/1")],
        allowed_hosts=["boards.greenhouse.io", "boards-api.greenhouse.io"],
        source_evidence={"type": "ats_api", "provider": "greenhouse", "board": "co", "url": SITE},
        stop_reason="exhausted",
    )
    assert wrong_ats_listing.outcome == "INVALID" and "board" in wrong_ats_listing.reason


def test_deduplication_and_conflicting_duplicate_detection():
    # Identical duplicate row is deduplicated cleanly
    dup_ok = verify_crawl(
        [_job(1), _job(2), _job(1)],
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        reported_total=2,
        stop_reason="exhausted",
    )
    assert dup_ok.outcome == "COMPLETE"
    assert dup_ok.unique_count == 2 and dup_ok.duplicates_removed == 1

    # Conflicting title for the same canonical URL -> INVALID
    conflict = verify_crawl(
        [_job(1, title="Backend Engineer"), _job(1, title="Sales Director")],
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        stop_reason="exhausted",
    )
    assert conflict.outcome == "INVALID" and "conflict" in conflict.reason


@pytest.mark.parametrize("bad_total", [1, -1, True, "3"])
def test_invalid_on_conflicting_or_malformed_totals(bad_total):
    res = verify_crawl(
        [_job(1), _job(2)],
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        reported_total=bad_total,
        stop_reason="exhausted",
    )
    assert res.outcome == "INVALID" and "total" in res.reason


def test_unexpected_count_drop_returns_invalid_only_when_unexplained():
    # Sharp unexplained drop on exhausted board -> INVALID
    dropped = verify_crawl(
        [_job(1), _job(2)],
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        stop_reason="exhausted",
        previous_job_count=10,
    )
    assert dropped.outcome == "INVALID" and "drop" in dropped.reason

    # Acceptable fluctuation (60% of prior baseline) -> COMPLETE
    normal = verify_crawl(
        [_job(i) for i in range(1, 7)],
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        stop_reason="exhausted",
        previous_job_count=10,
    )
    assert normal.outcome == "COMPLETE"

    # Drop explained by partial fetch -> PARTIAL (not INVALID)
    explained = verify_crawl(
        [_job(1), _job(2)],
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        stop_reason="failed_fetch",
        previous_job_count=10,
    )
    assert explained.outcome == "PARTIAL" and "failed_fetch" in explained.reason


def test_verification_module_performs_no_database_imports():
    mod_path = Path(__file__).resolve().parents[3] / "services" / "crawler" / "verification.py"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint({"databases", "psycopg", "pymysql", "sqlite3", "redis"})


def test_crawler_integration_records_verification_without_inventory_writes(cluster, monkeypatch):
    for key in ("PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(key, raising=False)
    config = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    sites = SubscriptionRepository(config)
    jobs = JobRepository(config)
    sites.reset_tables()
    jobs.reset_tables()
    wf = CrawlWorkflow(config)

    monkeypatch.setattr("services.site_access.sleep", lambda _s: None)
    monkeypatch.setattr(
        "services.site_access.getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    handler = [None]
    monkeypatch.setattr(PublicTransport, "handle_request", lambda self, req: handler[0](req))

    def setup_company(cid: str, rule: dict, *, prev_count: int | None = None):
        sites.create_company(company_id=cid, name=cid.title(), career_url=SITE)
        if prev_count is not None:
            with db_connection(config) as conn:
                conn.execute("UPDATE companies SET last_successful_job_count=%s WHERE id=%s", (prev_count, cid))
        with db_connection(config) as conn:
            conn.execute("""INSERT INTO jobs (company_id,company_name,target_job,unique_key,canonical_url,
                            title,details_json,content_hash,extraction_method,first_seen_at,last_seen_at,content_updated_at)
                            VALUES (%s,%s,'[]','seed',%s,'Seed Role','{}',repeat('a',64),'feed',1,2,2)""",
                         (cid, json.dumps([cid.title()]), f"https://example.org/{cid}/seed"))
        wf.save_blueprint(cid, 1, rule, active=True)

    crawler = CrawlerService(jobs, sub_repo=sites)

    # 1. COMPLETE
    setup_company("co_ok", {
        "type": "json_api", "allowed_hosts": HOSTS, "max_pages": 5, "items": "rows", "total": "total",
        "fields": {"id": "k", "title": "t", "url": "u"},
    }, prev_count=2)
    handler[0] = lambda req: httpx.Response(200, json={"total": 2, "rows": [
        {"k": 1, "t": "Eng 1", "u": "/j/1"}, {"k": 2, "t": "Eng 2", "u": "/j/2"},
    ]})
    r_ok = crawler.crawl_company(CrawlRequest(company_id="co_ok", company_name="Co_Ok", website=SITE))
    assert r_ok.verification_outcome == "COMPLETE" and r_ok.verification_reason == "exhausted_matching_total"
    assert wf.get_run(r_ok.crawl_run_id)["verification_status"] == "COMPLETE"

    # 2. PARTIAL (repeated cursor)
    setup_company("co_part", {
        "type": "json_api", "allowed_hosts": HOSTS, "max_pages": 5, "items": "rows", "next": "next",
        "fields": {"id": "k", "title": "t", "url": "u"},
        "pagination": {"mode": "cursor", "param": "cursor"},
    }, prev_count=10)
    handler[0] = lambda req: httpx.Response(200, json={
        "next": "c2",
        "rows": [{"k": 1, "t": "Eng 1", "u": "/j/1"}]
        if not parse_qs(req.url.query.decode()).get("cursor")
        else [{"k": 2, "t": "Eng 2", "u": "/j/2"}],
    })
    r_part = crawler.crawl_company(CrawlRequest(company_id="co_part", company_name="Co_Part", website=SITE))
    assert r_part.verification_outcome == "PARTIAL" and "repeated_cursor" in (r_part.verification_reason or "")
    assert wf.get_run(r_part.crawl_run_id)["verification_status"] == "PARTIAL"

    # 3. CONFIRMED_EMPTY
    setup_company("co_empty", {
        "type": "empty_only", "allowed_hosts": HOSTS, "max_pages": 1,
        "selector": ".job", "empty_text": "No openings",
    }, prev_count=5)
    handler[0] = lambda req: httpx.Response(200, text="<p>No openings</p>")
    r_empty = crawler.crawl_company(CrawlRequest(company_id="co_empty", company_name="Co_Empty", website=SITE))
    assert r_empty.verification_outcome == "CONFIRMED_EMPTY"
    assert wf.get_run(r_empty.crawl_run_id)["verification_status"] == "CONFIRMED_EMPTY"

    # 4. INVALID (unexpected drop against previous_job_count=100)
    setup_company("co_drop", {
        "type": "json_api", "allowed_hosts": HOSTS, "max_pages": 5, "items": "rows", "total": "total",
        "fields": {"id": "k", "title": "t", "url": "u"},
    }, prev_count=100)
    handler[0] = lambda req: httpx.Response(200, json={"total": 2, "rows": [
        {"k": 1, "t": "Eng 1", "u": "/j/1"}, {"k": 2, "t": "Eng 2", "u": "/j/2"},
    ]})
    r_drop = crawler.crawl_company(CrawlRequest(company_id="co_drop", company_name="Co_Drop", website=SITE))
    assert r_drop.verification_outcome == "INVALID" and "drop" in (r_drop.verification_reason or "")
    assert wf.get_run(r_drop.crawl_run_id)["verification_status"] == "INVALID"

    # Verify ZERO writes to the jobs inventory across all four runs
    for cid in ("co_ok", "co_part", "co_empty", "co_drop"):
        stored = jobs.list_jobs(company_id=cid, active_only=False)
        assert len(stored) == 1 and stored[0]["unique_key"] == "seed" and stored[0]["is_active"] is True


def test_real_public_sandbox_snapshots_through_verification():
    sandbox = Path(__file__).resolve().parents[4] / "docs" / "V6" / "sandbox"
    if not (sandbox / "mozilla.json.gz").exists():
        pytest.skip("Public V6 sandbox snapshots not present")

    # Mozilla Greenhouse: 129 jobs matching meta.total -> COMPLETE
    mozilla = json.loads(gzip.open(sandbox / "mozilla.json.gz", "rt").read())
    ext = DeterministicExtractor()
    moz_jobs = [ext._extract_greenhouse(x, "").model_dump(mode="json") for x in mozilla["jobs"]]
    v_moz = verify_crawl(
        moz_jobs,
        allowed_hosts=["job-boards.greenhouse.io", "boards.greenhouse.io", "boards-api.greenhouse.io"],
        source_evidence={"type": "ats_api", "provider": "greenhouse", "board": "mozilla", "url": "https://boards-api.greenhouse.io/v1/boards/mozilla/jobs"},
        reported_total=mozilla["meta"]["total"],
        stop_reason="exhausted",
    )
    assert v_moz.outcome == "COMPLETE" and v_moz.unique_count == 129

    # 37signals explicit empty -> CONFIRMED_EMPTY
    empty_html = BeautifulSoup(gzip.open(sandbox / "empty.html.gz", "rt").read(), "html.parser")
    has_phrase = "we don’t have any job openings right now" in empty_html.get_text(" ", strip=True).lower()
    assert has_phrase
    v_37 = verify_crawl(
        [],
        allowed_hosts=["37signals.com"],
        source_evidence={"type": "empty_only", "url": "https://37signals.com/jobs/", "empty_text": "we don’t have any job openings right now"},
        stop_reason="exhausted",
    )
    assert v_37.outcome == "CONFIRMED_EMPTY"

    # Spotify loading shell (0 jobs, no explicit empty text) -> INVALID
    v_spot = verify_crawl(
        [],
        allowed_hosts=["www.lifeatspotify.com"],
        source_evidence={"type": "html_list", "url": "https://www.lifeatspotify.com/jobs"},
        stop_reason="exhausted",
    )
    assert v_spot.outcome == "INVALID"

    # Lever bare [] without explicit empty evidence -> INVALID
    lever_rows = json.loads(gzip.open(sandbox / "lever.json.gz", "rt").read())
    assert lever_rows == []
    v_lever = verify_crawl(
        [],
        allowed_hosts=["jobs.lever.co", "api.lever.co"],
        source_evidence={"type": "ats_api", "provider": "lever", "board": "lever", "url": "https://api.lever.co/v0/postings/lever?mode=json"},
        stop_reason="exhausted",
    )
    assert v_lever.outcome == "INVALID"


def test_small_board_baseline_does_not_false_alarm_on_normal_turnover():
    # Going from 3 -> 1 at a small company (< min_drop_baseline=5) is normal turnover -> COMPLETE
    res = verify_crawl(
        [_job(1)],
        allowed_hosts=HOSTS,
        source_evidence={"type": "html_list", "url": SITE},
        stop_reason="exhausted",
        previous_job_count=3,
    )
    assert res.outcome == "COMPLETE"

    # Going from 5 -> 2 (< 50% of baseline >= 5) still triggers unexpected_count_drop -> INVALID
    res_drop = verify_crawl(
        [_job(1), _job(2)],
        allowed_hosts=HOSTS,
        source_evidence={"type": "html_list", "url": SITE},
        stop_reason="exhausted",
        previous_job_count=5,
    )
    assert res_drop.outcome == "INVALID" and "drop" in res_drop.reason


def test_canonical_url_normalization_deduplicates_tracking_and_trailing_slash():
    rows = [
        _job(1, title="Backend Engineer", url="https://example.org/jobs/1"),
        _job(1, title="Backend Engineer", url="https://EXAMPLE.ORG/jobs/1/?utm_source=rss"),
    ]
    res = verify_crawl(
        rows,
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        reported_total=1,
        stop_reason="exhausted",
    )
    assert res.outcome == "COMPLETE"
    assert res.unique_count == 1 and res.duplicates_removed == 1

    # Conflicting titles on normalized equivalent URLs -> INVALID
    conflict = verify_crawl(
        [
            _job(1, title="Backend Engineer", url="https://example.org/jobs/1"),
            _job(1, title="Product Manager", url="https://example.org/jobs/1/?utm_medium=social"),
        ],
        allowed_hosts=HOSTS,
        source_evidence={"type": "json_api", "url": SITE},
        stop_reason="exhausted",
    )
    assert conflict.outcome == "INVALID" and "conflict" in conflict.reason


@pytest.mark.parametrize("bad_title", ["Apply Now", "apply", "View Job", "Learn More", "Careers", "Job Details"])
def test_placeholder_cta_titles_rejected_as_invalid(bad_title):
    res = verify_crawl(
        [_job(1, title=bad_title)],
        allowed_hosts=HOSTS,
        source_evidence={"type": "html_list", "url": SITE},
        stop_reason="exhausted",
    )
    assert res.outcome == "INVALID" and "placeholder_job_title" in res.reason


def test_real_title_containing_careers_word_is_allowed():
    res = verify_crawl(
        [_job(1, title="Careers Platform Engineer")],
        allowed_hosts=HOSTS,
        source_evidence={"type": "html_list", "url": SITE},
        stop_reason="exhausted",
    )
    assert res.outcome == "COMPLETE"


def test_workday_2000_result_cap_returns_partial():
    rows = [_job(i, url=f"https://acme.wd5.myworkdayjobs.com/External/job/NY/Role_{i}") for i in range(1, 2001)]
    res = verify_crawl(
        rows,
        allowed_hosts=["acme.wd5.myworkdayjobs.com"],
        source_evidence={"type": "ats_api", "provider": "workday", "board": "External", "url": "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs"},
        reported_total=2000,
        stop_reason="exhausted",
    )
    assert res.outcome == "PARTIAL" and "workday_result_cap_2000" in res.reason
