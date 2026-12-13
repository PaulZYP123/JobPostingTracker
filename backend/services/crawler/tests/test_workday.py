"""Offline CXS responses, trimmed to exercise pagination on small boards."""

import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from services.crawler.extractors import CareerSiteFetcher, DeterministicExtractor, detect_ats_from_url
from services.crawler.service import _infer_parser_hint, _match_scheduled_urls
from services.crawler.workday import normalize_posting_url


FIXTURES = Path(__file__).parent / "fixtures" / "workday"
BOARD = "https://pfizer.wd1.myworkdayjobs.com/PfizerCareers"


def response(name):
    status = {"limited": 429, "error": 503}.get(name, 200)
    return httpx.Response(
        status,
        content=(FIXTURES / f"{name}.json").read_bytes(),
        headers={"Retry-After": "3"} if status == 429 else {},
    )


def discover(*pages, max_jobs=None):
    offsets = []
    replies = iter(pages)

    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == "https://pfizer.wd1.myworkdayjobs.com/wday/cxs/pfizer/PfizerCareers/jobs"
        body = json.loads(request.content)
        offsets.append(body["offset"])
        assert body == {"appliedFacets": {}, "limit": 20, "offset": offsets[-1], "searchText": ""}
        page = next(replies)
        return response(page) if isinstance(page, str) else page

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = CareerSiteFetcher(client).discover(BOARD, max_jobs=max_jobs)
    return result, offsets


@pytest.mark.parametrize("path", [
    "/en-US/External_Careers/?source=abc",
    "/External_Careers/job/City/Role_123",
    "/wday/cxs/acme/External_Careers/jobs",
])
def test_workday_board_resolution(path):
    assert detect_ats_from_url("https://ACME.wd12.myworkdayjobs.com" + path) == (
        "workday", "External_Careers", {"host": "acme.wd12.myworkdayjobs.com", "tenant": "acme"}
    )
    assert detect_ats_from_url("https://acme.wd1.myworkdayjobs.com.example.org/Board") is None
    assert detect_ats_from_url("https://acme.wd1.myworkdayjobs.com/en-US/") is None


def test_linked_single_page_and_snapshot_mapping():
    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, text=(
                '<a href="https://adobe.wd5.myworkdayjobs.com/en-US/external_experienced">Jobs</a>'
            ))
        assert request.url.path == "/wday/cxs/adobe/external_experienced/jobs"
        return response("single")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = CareerSiteFetcher(client, ats_only=True).discover("https://example.org/careers")
    assert result.is_complete and result.strategy_used == "structured_api:workday"
    candidate, = result.candidates
    assert candidate.unique_key == "workday:R171055"
    assert _infer_parser_hint(candidate.unique_key, candidate.content_type) == "workday"
    job, method = DeterministicExtractor().extract(candidate)
    assert method == result.strategy_used
    assert job.location == "McLean" and job.source_job_id == "R171055"
    assert job.title == "Adobe Customer Value and Experience Account Executive - Public Sector"
    assert job.canonical_url == (
        "https://adobe.wd5.myworkdayjobs.com/external_experienced/job/McLean/"
        "Adobe-Customer-Solutions--ACS--Account-Executive---Public-Sector_R171055"
    )
    assert job.posted_at is None and job.details["postedOn"] == "Posted 3 Days Ago"


def test_recruiting_host_and_localized_urls():
    def handle(request):
        assert str(request.url) == "https://wd3.myworkdaysite.com/wday/cxs/acme/External/jobs"
        return response("single")

    board = "https://wd3.myworkdaysite.com/en-GB/recruiting/acme/External"
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = CareerSiteFetcher(client).discover(board)
    url = result.candidates[0].canonical_url
    assert url.startswith("https://wd3.myworkdaysite.com/recruiting/acme/External/job/")
    assert normalize_posting_url(url.replace("/recruiting", "/en-GB/recruiting")) == url


def test_known_url_and_reused_id_are_distinct_even_on_large_boards():
    result, _ = discover("single")
    candidate, = result.candidates
    stored = {f"other:{i}": f"{BOARD}/job/Role_{i}" for i in range(501)}
    stored[candidate.unique_key] = candidate.canonical_url + "?source=referral"
    other = replace(candidate, canonical_url=candidate.canonical_url + "?position=2")
    jobs, known = _match_scheduled_urls([other, candidate, candidate], stored)
    assert known == {candidate.unique_key}
    assert len(jobs) == 2 and jobs[0].unique_key != jobs[1].unique_key
    assert jobs[0].canonical_url == other.canonical_url and jobs[0].unique_key not in known
    assert jobs[1].unique_key in known


def test_unsupported_scheduled_site_does_not_fall_back_to_html():
    def handle(request):
        assert request.url.path == "/careers"
        return httpx.Response(200, text='<a href="/jobs/123">Engineer</a>')

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = CareerSiteFetcher(client, ats_only=True).discover("https://example.org/careers")
    assert not result.is_complete and not result.candidates and result.warnings


def test_workday_uses_first_total_and_raw_page_sizes():
    result, offsets = discover("first", "second", "last")
    assert result.is_complete and offsets == [0, 2, 3]
    jobs = [DeterministicExtractor().extract(item)[0] for item in result.candidates]
    assert [job.source_job_id for job in jobs] == ["4967773", "R2", "R3", "R4"]
    assert jobs[0].title == "Senior Associate, Senior Data Manager, Clinical Data Sciences"
    assert jobs[0].location == "India - Chennai"
    assert jobs[0].canonical_url == (
        BOARD + "/job/India---Chennai/Senior-Associate--Senior-Data-Manager--Clinical-Data-Sciences_4967773"
    )
    assert jobs[1].posted_at == 1796083200


def test_empty_board_and_user_cap():
    result, offsets = discover("empty")
    assert result.is_complete and not result.candidates and offsets == [0]
    result, offsets = discover("first", max_jobs=1)
    assert not result.is_complete and len(result.candidates) == 1 and offsets == [0]


@pytest.mark.parametrize("page, count", [
    ("empty", 2), ("error", 2), ("first", 2), ("overlap", 3),
    (httpx.Response(200, text="bad json"), 2),
    (httpx.Response(200, json={"jobPostings": [None, {}]}), 2),
])
def test_unreliable_later_page_preserves_distinct_results(page, count):
    result, offsets = discover("first", page)
    assert offsets == [0, 2]
    assert len({item.canonical_url for item in result.candidates}) == len(result.candidates) == count
    assert not result.is_complete and result.warnings


def test_workday_bounded_rate_limit_retries(monkeypatch):
    delays = []
    monkeypatch.setattr("services.crawler.workday.time.sleep", delays.append)
    result, offsets = discover("limited", "first", "limited", "limited", "limited")
    assert delays == [3, 3, 3] and offsets == [0, 0, 2, 2, 2]
    assert not result.is_complete and len(result.candidates) == 2
    assert "429" in result.warnings[0]
    with pytest.raises(httpx.HTTPStatusError):
        discover("limited", "limited", "limited")


@pytest.mark.parametrize("payload", [{}, {"jobPostings": []}, {"total": 0, "jobPostings": None}])
def test_malformed_first_page_is_a_failure(payload):
    with pytest.raises(ValueError):
        discover(httpx.Response(200, json=payload))
