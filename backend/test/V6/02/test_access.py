"""Exercise real validation and the request sent to the HTTP transport, without networking."""
import socket
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from databases.db import DatabaseConfig, db_connection
from databases.jobs.repository import JobRepository
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.agent.models import VerificationRequest
from services.agent.service import AgentService
from services.crawler.extractors import CareerSiteFetcher
from services.crawler.models import CrawlRequest
from services.crawler.service import CrawlerService
from services.site_access import SiteAccessError, UnsafeDestination

SITE = "https://example.invalid/jobs"
PUBLIC = "93.184.216.34"


@pytest.fixture
def network(monkeypatch):
    requests, delays, lookups = [], [], []
    replies = []

    def resolve(host, *args, **kwargs):
        lookups.append(host)
        if host == "missing.invalid":
            raise socket.gaierror("unavailable")
        addresses = [PUBLIC, "127.0.0.1"] if host == "mixed.invalid" else [PUBLIC]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in addresses]

    def send(self, request):
        requests.append(request)
        assert request.url.host == PUBLIC
        assert request.extensions["sni_hostname"] == request.headers["host"]
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("services.site_access.getaddrinfo", resolve)
    monkeypatch.setattr("services.site_access.sleep", delays.append)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return replies, requests, delays, lookups


@pytest.mark.parametrize("failure", [403, 404, 410, 429, 500, 503, "captcha", "timeout", "dns"])
def test_three_attempts(network, failure):
    replies, requests, delays, lookups = network
    for _ in range(3):
        if failure == "timeout":
            replies.append(httpx.ReadTimeout("timed out"))
        elif failure == "captcha":
            replies.append(httpx.Response(200, text="<title>Verify you are human</title>"))
        elif failure != "dns":
            replies.append(httpx.Response(failure))
    with pytest.raises(SiteAccessError):
        CareerSiteFetcher().discover("https://missing.invalid/jobs" if failure == "dns" else SITE)
    assert delays == [3, 3] and len(lookups) == 3
    assert len(requests) == (0 if failure == "dns" else 3)


@pytest.mark.parametrize("url", ["http://127.0.0.1/jobs", "https://mixed.invalid/jobs",
                                 "https://user:pass@example.invalid", "http://[::1]/",
                                 "file:///jobs", "https://localhost/jobs", "https://a.local/"])
def test_reject_without_sending(network, url):
    _, requests, delays, _ = network
    with pytest.raises(UnsafeDestination):
        CareerSiteFetcher().discover(url)
    assert requests == delays == []


def test_redirect_retry_and_final_response_reuse(network):
    replies, requests, delays, lookups = network
    replies.extend([httpx.Response(302, headers={"Location": "https://board.invalid/list"}),
                    httpx.Response(429, headers={"Retry-After": "7"}),
                    httpx.Response(200, text="<h1>Careers</h1>")])
    result = CareerSiteFetcher().discover(SITE)
    assert delays == [7]
    assert lookups == ["example.invalid", "board.invalid", "board.invalid"]
    assert [r.url.path for r in requests] == ["/jobs", "/list", "/list"]
    assert result.candidates[0].canonical_url == "https://board.invalid/list"
    assert result.candidates[0].raw_content == "<h1>Careers</h1>"


def test_unsafe_redirect_in_agent_verification(network, monkeypatch):
    replies, requests, delays, _ = network
    replies.append(httpx.Response(302, headers={"Location": "https://mixed.invalid/jobs"}))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    result = AgentService().verify(VerificationRequest(company_name="Example", candidate_url=SITE))
    assert not result.verified and result.hint
    assert len(requests) == 1 and not delays


def test_workday_post_has_one_retry_budget(network):
    replies, requests, delays, _ = network
    replies.append(httpx.Response(200, text="<h1>Careers</h1>"))
    replies.extend(httpx.Response(429, headers={"Retry-After": "1"}) for _ in range(3))
    with pytest.raises(SiteAccessError):
        CareerSiteFetcher().discover("https://example.wd1.myworkdayjobs.com/Jobs")
    assert [request.method for request in requests] == ["GET", "POST", "POST", "POST"]
    assert delays == [3, 3]


@pytest.fixture
def stores(cluster, monkeypatch):
    for key in ("PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(key, raising=False)
    config = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    users, sites, jobs = UserRepository(config), SubscriptionRepository(config), JobRepository(config)
    users.reset_tables()
    sites.reset_tables()
    jobs.reset_tables()
    users.create_user(user_id="u1", email="one@example.invalid")
    return users, sites, jobs


@pytest.mark.parametrize("unsafe", [True, False])
def test_failed_crawl_preserves_inventory_and_flags_site(stores, network, unsafe):
    _, sites, jobs = stores
    replies, requests, delays, _ = network
    sites.create_company(company_id="c1", name="Example", career_url=SITE)
    with db_connection(jobs.config) as conn:
        conn.execute("""INSERT INTO jobs (company_id,company_name,target_job,unique_key,canonical_url,
                        title,details_json,content_hash,extraction_method,first_seen_at,last_seen_at,content_updated_at)
                        VALUES ('c1','["Example"]','[]','j1','https://example.invalid/1','Engineer',
                                '{}',repeat('a',64),'feed',1,2,2)""")
    if unsafe:
        replies.append(httpx.Response(302, headers={"Location": "http://127.0.0.1/"}))
    else:
        replies.extend(httpx.Response(503) for _ in range(3))
    before = jobs.list_jobs(company_id="c1")
    result = CrawlerService(jobs, sub_repo=sites).crawl_company(
        CrawlRequest(company_id="c1", company_name="Example", website=SITE), scheduled=True)
    assert result.status == "failed" and result.deactivated_count == 0
    assert jobs.list_jobs(company_id="c1") == before and len(before) == 1
    assert jobs.list_crawl_runs(company_id="c1")[0]["error_message"]
    site = sites.get_company("c1")
    assert site["human_review_needed"] and site["last_crawl_status"] == "failed"
    assert len(requests) == (1 if unsafe else 3)
    assert delays == ([] if unsafe else [3, 3])


@pytest.mark.parametrize("manual,verified", [(True, True), (False, True), (False, False)])
def test_add_new_and_confirm(stores, monkeypatch, manual, verified):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "services/crud-api"))
    from discovery import DiscoveryWorkflow

    users, sites, _ = stores
    agents = Mock()
    agents.propose.return_value = SITE
    agents.verify.return_value = (verified, "Correct the URL")
    if manual:
        sites.create_company(company_id="c1", name="Example", career_url=SITE)
    flow = DiscoveryWorkflow(user_repo=users, sub_repo=sites, agent_client=agents)
    try:
        monkeypatch.setattr(flow._executor, "submit", lambda fn, arg: fn(arg))
        code, task = flow.submit_task(user_id="u1", name="Example", url=SITE if manual else None)
        assert code == 202
        if manual:
            agents.propose.assert_not_called()
        else:
            agents.propose.assert_called_once_with("Example")
        agents.verify.assert_called_once_with("Example", SITE)
        state = flow.store.get(task["id"])
        assert not sites.list_subscriptions_for_user("u1")
        if not verified:
            assert state["status"] == "Failed" and state["error"] == "Correct the URL"
            assert not sites.list_companies()
            return
        assert state["status"] == "Awaiting confirmation"
        assert state["review"]["existing_id"] == ("c1" if manual else None)
        assert len(sites.list_companies()) == int(manual)
        code, saved = flow.confirm_task(task["id"], actor_uid="u1", is_staff=False)
        assert code == 200 and len(sites.list_companies()) == 1
        assert [s["company_id"] for s in sites.list_subscriptions_for_user("u1")] == [saved["id"]]
    finally:
        flow.close()


def test_terminal_failure_is_not_retried_by_queue(stores, network, monkeypatch):
    # The scheduler module also constructs a default app at import time.
    monkeypatch.setattr(DatabaseConfig, "from_env", Mock(return_value=stores[2].config))
    monkeypatch.setattr("google.cloud.tasks_v2.CloudTasksClient", Mock())
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    from fastapi.testclient import TestClient
    from services.scheduler.app import create_app
    from services.scheduler.cloud_tasks_client import CloudTasksConfig, InMemoryCloudTasksDispatcher

    users, sites, jobs = stores
    replies, requests, delays, _ = network
    sites.create_company(company_id="c1", name="Example", career_url=SITE)
    replies.extend(httpx.Response(403) for _ in range(3))
    app = create_app(
        job_config=jobs.config, sub_config=sites.config, user_config=users.config,
        queue_config=jobs.config, start_background_loops=False,
        cloud_tasks_config=CloudTasksConfig(project_id="test", auth_token="test-token"),
        dispatcher=InMemoryCloudTasksDispatcher(), email_provider=Mock(),
    )
    task = dict(company_id="c1", company_name=["Example"], website=SITE, task_key="crawl:c1:one")
    app.state.queue_repo.enqueue_crawl_task(company_id="c1", schedule_date="one", payload=task)
    with TestClient(app) as client:
        for duplicate in (False, True):
            response = client.post("/tasks/crawl", json=task, headers={"X-CloudTasks-Token": "test-token"})
            assert response.status_code == 200
            assert response.json()["needs_human_review"]
            assert response.json()["deduplicated"] is duplicate
    audit = app.state.queue_repo.get_task_by_key("crawl", task["task_key"])
    assert audit["status"] == "failed" and "403" in audit["last_error"]
    assert len(requests) == 3 and delays == [3, 3]


def test_unsafe_destination_during_retry_stops_immediately(network, monkeypatch):
    replies, requests, delays, _ = network
    answers = iter([PUBLIC, "169.254.169.254"])
    monkeypatch.setattr("services.site_access.getaddrinfo",
                        lambda *a, **kw: [(2, 1, 6, "", (next(answers), 443))])
    replies.append(httpx.Response(503))
    with pytest.raises(UnsafeDestination):
        CareerSiteFetcher().discover(SITE)
    assert len(requests) == 1 and delays == [3]


def test_retry_after_http_date_and_long_cooldown(network):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    replies, requests, delays, _ = network
    later = datetime.now(timezone.utc) + timedelta(seconds=20)
    replies.extend([httpx.Response(429, headers={"Retry-After": format_datetime(later, usegmt=True)}),
                    httpx.Response(503, headers={"Retry-After": "3600"})])
    with pytest.raises(SiteAccessError, match="cooldown"):
        CareerSiteFetcher().discover(SITE)
    assert len(requests) == 2 and len(delays) == 1 and 18 <= delays[0] <= 20


def test_direct_board_is_checked_before_api(network):
    replies, requests, _, _ = network
    replies.append(httpx.Response(302, headers={"Location": "http://localhost/"}))
    with pytest.raises(UnsafeDestination):
        CareerSiteFetcher().discover("https://jobs.lever.co/example")
    assert [r.headers["host"] for r in requests] == ["jobs.lever.co"]


def test_approved_api_response_is_not_refetched(network):
    replies, requests, _, _ = network
    api = "https://boards-api.greenhouse.io/v1/boards/example/jobs?content=true"
    replies.extend([httpx.Response(302, headers={"Location": api}),
                    httpx.Response(200, json={"jobs": []})])
    result = CareerSiteFetcher().discover(SITE)
    assert result.strategy_used == "structured_api:greenhouse"
    assert len(requests) == 2


def test_missing_proposal_and_confirmation_race(stores, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "services/crud-api"))
    from discovery import DiscoveryWorkflow

    users, sites, _ = stores
    agents = Mock()
    agents.propose.return_value = None
    agents.verify.return_value = (True, None)
    flow = DiscoveryWorkflow(user_repo=users, sub_repo=sites, agent_client=agents)
    try:
        monkeypatch.setattr(flow._executor, "submit", lambda fn, arg: fn(arg))
        _, missing = flow.submit_task(user_id="u1", name="Example")
        assert flow.store.get(missing["id"])["status"] == "Failed"
        agents.verify.assert_not_called()
        _, task = flow.submit_task(user_id="u1", name="Example", url=SITE)
        assert flow.store.get(task["id"])["review"]["existing_id"] is None
        sites.create_company(company_id="other", name="Example", career_url=SITE)
        code, saved = flow.confirm_task(task["id"], actor_uid="u1", is_staff=False)
        assert code == 200 and saved["id"] == "other" and len(sites.list_companies()) == 1
    finally:
        flow.close()


def test_crud_models_reject_unsafe_career_urls(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "services/crud-api"))
    from models import _validate_career_url

    for bad in ("http://127.0.0.1/jobs", "https://localhost/jobs", "https://app.local/careers",
                "https://user:pass@example.org/jobs", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            _validate_career_url(bad)
    assert _validate_career_url("https://example.org/careers") == "https://example.org/careers"


def test_crawler_app_wires_sub_repo_for_access_failures(stores, network, monkeypatch):
    monkeypatch.setattr(DatabaseConfig, "from_env", Mock(return_value=stores[2].config))
    from fastapi.testclient import TestClient
    from services.crawler.app import create_app

    _, sites, jobs = stores
    replies, requests, delays, _ = network
    sites.create_company(company_id="c1", name="Example", career_url=SITE)
    replies.extend(httpx.Response(503) for _ in range(3))
    app = create_app(mysql_config=jobs.config, sub_config=sites.config)
    with TestClient(app) as client:
        res = client.post("/crawl", json={"company_id": "c1", "company_name": "Example", "website": SITE})
    assert res.status_code == 200 and res.json()["status"] == "failed" and res.json()["needs_human_review"]
    assert sites.get_company("c1")["human_review_needed"] is True
    assert len(requests) == 3 and delays == [3, 3]
