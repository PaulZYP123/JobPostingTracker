import httpx
import pytest
from unittest.mock import Mock

from databases.db import DatabaseConfig, db_connection
from databases.jobs.repository import JobRepository
from databases.jobs.workflow import CrawlWorkflow
from services.crawler.models import CrawlRequest
from services.crawler.service import CrawlerService
from services.site_access import PublicTransport

SITE = "https://example.org/jobs"
BASE = {"allowed_hosts": ["example.org"], "max_pages": 2}
HTML = {"type": "html_list", "selector": ".job",
        "fields": {"title": "b", "url": "a@href", "id": "@data-id"}}
CARD = '<article class="job" data-id="42"><b>Engineer</b><a href="/42">Apply</a></article>'
EMPTY = {"type": "empty_only", "selector": ".job", "empty_text": "No openings"}
DATA = '{"rows":[{"key":42,"role":"Engineer","link":"/42"}],"total":3,"next":"abc"}'
API = {"type": "json_api", "items": "rows", "total": "total", "next": "next",
       "fields": {"id": "key", "title": "role", "url": "link"}}


@pytest.fixture
def run(cluster, monkeypatch):
    config = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    repo = JobRepository(config)
    repo.reset_tables()
    with db_connection(config) as db:
        db.execute("""INSERT INTO jobs (company_id,company_name,target_job,unique_key,canonical_url,
                    title,details_json,content_hash,extraction_method,first_seen_at,last_seen_at,content_updated_at)
                    VALUES ('co','["Example"]','[]','old','https://example.org/old','Old',
                            '{}',repeat('a',64),'feed',1,2,2)""")
    before = repo.list_jobs(company_id="co")
    llm = Mock()
    client = CrawlerService(repo, llm_extractor=llm)
    wire = Mock()
    monkeypatch.setattr(PublicTransport, "handle_request", wire)

    def execute(rule, *responses, url=SITE, attempts=1):
        CrawlWorkflow(config).save_blueprint("co", 1, {**BASE, **rule}, active=True)
        wire.side_effect = list(responses)
        for _ in range(attempts):
            result = client.crawl_company(CrawlRequest(company_id="co", company_name="Example",
                                                      website=url, use_llm=True), scheduled=True)
        assert not llm.mock_calls
        assert repo.list_jobs(company_id="co", active_only=False) == before
        with db_connection(config) as db:
            staged = db.execute("SELECT payload FROM staged_jobs WHERE run_id=%s",
                                (result.crawl_run_id,)).fetchall()
            assert [r["payload"] for r in staged] == result.staged_jobs
            record = db.execute("SELECT status,fail_count FROM blueprints").fetchone()
        return result, record, wire

    return execute


@pytest.mark.parametrize("rule,source", [
    (HTML, CARD),
    ({**HTML, "render": True}, f"<script>document.write('{CARD}')</script>"),
    (API, DATA),
    ({**API, "type": "embedded_json", "selector": "#data"}, f'<script id="data">{DATA}</script>'),
    ({"type": "feed"}, "<rss><channel><item><guid>42</guid><title>Engineer</title>"
                       "<link>https://example.org/42</link></item></channel></rss>"),
    ({"type": "json_ld"}, '<script type="application/ld+json">{"@type":"JobPosting",'
                          '"identifier":{"value":"42"},"url":"/42","title":"Engineer"}</script>'),
])
def test_sources(run, rule, source):
    result, _, wire = run(rule, httpx.Response(200, text=source))
    assert result.status == "partial", result.error_message
    assert wire.call_count == 1 and result.source_evidence["url"] == SITE
    job, = result.staged_jobs
    assert (job["source_job_id"], job["title"], job["canonical_url"]) == ("42", "Engineer", "https://example.org/42")
    if source == DATA or rule["type"] == "embedded_json":
        assert result.reported_total == 3 and result.paging_controls["next"] == "abc"


def test_greenhouse(run):
    result, _, wire = run({"type":"ats_api","allowed_hosts":["boards.greenhouse.io","boards-api.greenhouse.io"]},
                          httpx.Response(200, text="Board"), httpx.Response(200, json={
                              "jobs":[{"id":42,"title":"Engineer","absolute_url":"https://boards.greenhouse.io/co/jobs/42"}],
                              "meta":{"total":1}}), url="https://boards.greenhouse.io/co")
    assert wire.call_args.args[0].url.path == "/v1/boards/co/jobs"
    assert result.staged_jobs[0]["source_job_id"] == "42" and result.reported_total == 1


@pytest.mark.parametrize("rule", [{"type":"unknown"}, {**HTML,"max_pages":0},
                                  {**HTML,"max_pages":100000}, {**HTML,"selector":"["},
                                  {**API,"allowed_hosts":["other.org"]}, {**API,"script":"bad"}])
def test_fail_before_request(run, rule):
    result, record, wire = run(rule, attempts=4)
    assert result.status == "failed" and wire.call_count == 0
    assert record == {"status":"failed","fail_count":4}


def test_scope_on_redirect(run):
    result, record, wire = run(API, httpx.Response(302, headers={"Location":"https://other.org/"}))
    assert result.status == "failed" and wire.call_count == 1 and record["fail_count"] == 1


@pytest.mark.parametrize("body,valid", [("No openings",True),("Loading",False),("No openings"+CARD,False)])
def test_empty(run, body, valid):
    result, _, _ = run(EMPTY, httpx.Response(200,text=body))
    assert not result.staged_jobs
    assert (result.status == "partial") == valid
    if valid:
        assert result.source_evidence["empty_text"] == "No openings"


@pytest.mark.parametrize("attempts,status,count", [(3, "active", 3), (5, "failed", 4)])
def test_threshold_and_no_legacy_fallback(run, attempts, status, count):
    result, record, wire = run({**HTML, "max_pages": -1}, attempts=attempts)
    assert record == {"status": status, "fail_count": count}
    assert result.status == "failed" and not wire.called


@pytest.mark.parametrize("rule", [{**API, "endpoint": "https://other.org/api"},
                                  {**API, "fields": {"title":"name","url":"link..url"}},
                                  {**HTML, "items": "rows"},
                                  {"type":"ats_api","allowed_hosts":["boards.greenhouse.io"]}])
def test_invalid_source_configuration(run, rule):
    url = "https://boards.greenhouse.io/co" if rule["type"] == "ats_api" else SITE
    result, record, wire = run(rule, url=url)
    assert result.status == "failed" and record["fail_count"] == 1 and not wire.called


def test_malformed_row_does_not_stage_partial_batch(run):
    source = DATA.replace('}],"total"', '},{"key":43,"role":"Invalid"}],"total"')
    result, record, _ = run(API, httpx.Response(200, text=source))
    assert result.status == "failed" and not result.staged_jobs and record["fail_count"] == 1


def test_atom_and_custom_mapping(run):
    feed = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>91</id><title>Analyst</title>' \
           '<link href="/91"/><city>Toronto</city></entry></feed>'
    result, _, _ = run({"type":"feed","fields":{"id":"id","url":"link","title":"title","location":"city"}},
                       httpx.Response(200,text=feed))
    job, = result.staged_jobs
    assert job["source_job_id"] == "91" and job["location"] == "Toronto"


def test_single_posting_uses_final_page_url(run):
    source = '<script type="application/ld+json">{"@type":"JobPosting","title":"Engineer"}</script>'
    result, _, _ = run({"type":"json_ld"}, httpx.Response(302, headers={"Location":"/42"}),
                       httpx.Response(200, text=source))
    assert result.staged_jobs[0]["canonical_url"] == "https://example.org/42"


@pytest.mark.parametrize("urls", [[None,None], ["/42","/42/"], ["/42",None]])
def test_multiple_postings_require_distinct_urls(run, urls):
    import json
    rows = [{"@type":"JobPosting","title":"Engineer","url":url} for url in urls]
    source = '<script type="application/ld+json">' + json.dumps(rows) + '</script>'
    result, _, _ = run({"type":"json_ld"}, httpx.Response(200,text=source))
    assert result.status == "failed" and not result.staged_jobs


def test_embedded_assignment_with_indexed_path(run):
    rule = {"type":"embedded_json", "selector":"script", "assignment":"window.board",
            "items":"groups.0.jobs", "fields":{"title":"name","id":"key"}, "url_prefix":"/co/"}
    source = '<script>window.board = {"groups":[{"jobs":[{"key":"42","name":"Engineer"}]}]}; throw Error();</script>'
    result, _, _ = run(rule, httpx.Response(200,text=source))
    assert result.staged_jobs[0]["canonical_url"] == "https://example.org/co/42"


def test_render_uses_scoped_script_and_fetch(run):
    source = '<script src="https://other.org/bad.js"></script><script src="/jobs.js"></script>'
    script = "fetch('/data').then(r=>r.text()).then(t=>document.body.innerHTML=t)"
    result, _, wire = run({**HTML,"render":True}, httpx.Response(200,text=source),
                          httpx.Response(200,text=script,headers={"content-type":"application/javascript"}),
                          httpx.Response(200,text=CARD))
    assert [call.args[0].url.path for call in wire.call_args_list] == ["/jobs","/jobs.js","/data"]
    assert result.staged_jobs[0]["source_job_id"] == "42", result.error_message


def test_optional_fields_and_missing_next_key_do_not_fail(run):
    rule = {
        "type": "json_api", "items": "rows", "total": "total", "next": "next",
        "fields": {"id": "key", "title": "role", "url": "link", "location": "loc", "employment_type": "emp"},
    }
    body = '{"rows":[{"role":"Engineer","link":"/42"},{"key":43,"role":"Designer","link":"/43","loc":"Toronto","emp":"Full-time"}]}'
    result, record, _ = run(rule, httpx.Response(200, text=body))
    assert result.status == "partial" and record["fail_count"] == 0
    assert result.reported_total is None and result.paging_controls == {}
    assert len(result.staged_jobs) == 2
    assert result.staged_jobs[0]["location"] is None and result.staged_jobs[0]["employment_type"] is None
    assert result.staged_jobs[1]["location"] == "Toronto" and result.staged_jobs[1]["employment_type"] == "Full-time"


def test_html_optional_fields_formatted_total_and_hrefless_next(run):
    rule = {
        "type": "html_list", "selector": ".job", "total": ".count",
        "fields": {"title": "b", "url": "a@href", "location": ".loc", "employment_type": ".emp"},
    }
    body = ('<span class="count">1,234 openings</span>'
            '<div class="job"><b>Engineer</b><a href="/42">Apply</a></div>'
            '<a rel="next">Next</a>')
    result, record, _ = run(rule, httpx.Response(200, text=body))
    assert result.status == "partial" and record["fail_count"] == 0
    assert result.reported_total == 1234 and result.paging_controls == {}
    assert result.staged_jobs[0]["location"] is None


def test_empty_only_ignores_hrefless_next(run):
    res_empty, _, _ = run(EMPTY, httpx.Response(200, text='<p>No openings</p><a rel="next">Next</a>'))
    assert res_empty.status == "partial" and res_empty.source_evidence["empty_text"] == "No openings"


def test_html_list_ignores_hidden_empty_text(run):
    rule_hl = {**HTML, "empty_text": "No openings"}
    res_hidden, _, _ = run(rule_hl, httpx.Response(200, text='<div hidden>No openings</div><p>Loading</p>'))
    assert res_hidden.status == "failed"


def test_atom_prefers_alternate_link(run):
    feed = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>91</id><title>Analyst</title>'
            '<link rel="alternate" href="https://example.org/jobs/91"/>'
            '<link rel="self" href="https://example.org/feed/91"/></entry></feed>')
    result, _, _ = run({"type": "feed"}, httpx.Response(200, text=feed))
    assert result.status == "partial" and result.staged_jobs[0]["canonical_url"] == "https://example.org/jobs/91"


def test_workday_ats_api(run):
    wd_rule = {"type": "ats_api", "allowed_hosts": ["acme.wd1.myworkdayjobs.com"], "max_pages": 1}
    wd_reply = {"total": 25, "jobPostings": [{
        "title": "Backend Engineer", "externalPath": "/job/Toronto/Backend-Engineer_R42",
        "locationsText": "Toronto", "timeType": "Full time", "bulletFields": ["R42"],
    }]}
    res_wd, _, wire_wd = run(wd_rule, httpx.Response(200, text="Workday"), httpx.Response(200, json=wd_reply),
                             url="https://acme.wd1.myworkdayjobs.com/External_Careers")
    assert res_wd.status == "partial", res_wd.error_message
    assert res_wd.reported_total == 25 and res_wd.paging_controls == {"next": {"offset": 1}}
    assert res_wd.staged_jobs[0]["source_job_id"] == "R42"
    assert wire_wd.call_args.args[0].method == "POST"


def test_redirected_greenhouse_board(run):
    gh_rule = {"type": "ats_api", "allowed_hosts": ["example.org", "boards.greenhouse.io", "boards-api.greenhouse.io"]}
    res_gh, _, _ = run(
        gh_rule,
        httpx.Response(302, headers={"Location": "https://boards.greenhouse.io/co"}),
        httpx.Response(200, text="Board"),
        httpx.Response(200, json={"jobs": [{"id": 7, "title": "Engineer", "absolute_url": "https://boards.greenhouse.io/co/jobs/7"}], "meta": {"total": 1}}),
        url=SITE,
    )
    assert res_gh.status == "partial", res_gh.error_message
    assert res_gh.staged_jobs[0]["source_job_id"] == "7" and res_gh.reported_total == 1


def test_render_supports_root_url_without_trailing_slash(run):
    result, _, _ = run({**HTML, "render": True},
                       httpx.Response(200, text=f"<script>document.write('{CARD}')</script>"),
                       url="https://example.org")
    assert result.status == "partial", result.error_message
    assert result.staged_jobs[0]["source_job_id"] == "42"


def test_render_allows_scoped_json_post_xhr_and_blocks_off_scope_post(run):
    source = (
        '<div id="root"></div><script>'
        'fetch("https://other.org/graphql",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"}).catch(()=>{});'
        'fetch("/api/graphql",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({q:"jobs"})})'
        '.then(r=>r.json()).then(d=>{document.getElementById("root").innerHTML='
        '`<article class="job" data-id="${d.id}"><b>${d.title}</b><a href="${d.url}">Go</a></article>`;});'
        '</script>'
    )
    result, _, wire = run(
        {**HTML, "render": True},
        httpx.Response(200, text=source),
        httpx.Response(200, json={"id": "88", "title": "GraphQL Engineer", "url": "/jobs/88"}),
    )
    assert result.status == "partial", result.error_message
    assert [(c.args[0].method, c.args[0].url.path) for c in wire.call_args_list] == [
        ("GET", "/jobs"),
        ("POST", "/api/graphql"),
    ]
    assert result.staged_jobs[0]["title"] == "GraphQL Engineer"
    assert result.staged_jobs[0]["source_job_id"] == "88"


@pytest.mark.parametrize("date,expected", [
    ("<pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate>", 1735689600),
    ("<published>2025-01-01T00:00:00Z</published>", 1735689600),
    ("<updated>2025-01-01T00:00:00Z</updated>", 1704067200),
    ("<pubDate>invalid</pubDate>", 1704067200),
    ("", 1704067200),
])
def test_feed_publication_date_or_matching_board_card(run, date, expected):
    board = """<li><a href="/42/">Engineer</a><a href="/location">Toronto</a>
        <span class="listing-posted">Posted: <time datetime="2024-01-01T00:00:00Z"></time></span></li>
        <li><a href="/43">Engineer</a><time datetime="2026-01-01"></time></li>"""
    feed = f"<rss><item><title>Engineer</title><link>https://example.org/42</link>{date}</item></rss>"
    result, _, wire = run({"type": "feed", "endpoint": "/rss"},
                          httpx.Response(200, text=board), httpx.Response(200, text=feed))
    assert result.staged_jobs[0]["posted_at"] == expected
    assert wire.call_count == 2
    assert result.verification_outcome == "PARTIAL"


def test_feed_does_not_guess_dates(run):
    board = """<li><a href="/42">Engineer</a><time datetime="2024-01-01">Deadline</time></li>
        <li><a href="/43">Engineer</a><time itemprop="datePosted" datetime="2025-01-01"></time></li>"""
    feed = "<rss><item><title>Engineer</title><link>https://example.org/42</link></item></rss>"
    result, _, _ = run({"type": "feed", "endpoint": "/rss"},
                       httpx.Response(200, text=board), httpx.Response(200, text=feed))
    assert result.staged_jobs[0]["posted_at"] is None
