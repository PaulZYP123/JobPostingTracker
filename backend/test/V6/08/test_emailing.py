"""V6 email workflow with private PostgreSQL and an isolated email outbox."""
import time
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup

from databases.db import DatabaseConfig, db_connection
from databases.jobs.repository import JobRepository
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.notification.providers import ConsoleFileEmailProvider
from services.notification.service import NotificationService
from services.scheduler.cloud_tasks_client import InMemoryCloudTasksDispatcher
from services.scheduler.scheduler import SchedulerService


@pytest.fixture
def env(cluster, tmp_path, monkeypatch):
    monkeypatch.setenv("EMAIL_UNSUBSCRIBE_SECRET", "s" * 48)
    monkeypatch.setenv("EMAIL_UNSUBSCRIBE_URL", "https://testserver/unsubscribe")
    cfg = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    jobs, users, sites = JobRepository(cfg), UserRepository(cfg), SubscriptionRepository(cfg)
    jobs.reset_tables()
    sites.reset_tables()
    users.reset_tables()
    users.create_user(user_id="alice", email="alice@example.org", target_titles=["Engineer"],
                      locations=["Toronto"], target_employment_type=["Internship"])
    users.create_user(user_id="off", email="off@example.org", notification_turned_on=False)
    for company in ("alpha", "beta"):
        sites.create_company(company_id=company, name=company, career_url=f"https://{company}.org")
        for uid in ("alice", "off"):
            sites.subscribe(user_id=uid, company_id=company)
    now = int(time.time())
    with db_connection(cfg) as conn:
        for key, kind, age in [
            ("coop", "Co-op", 10), ("intern", "Intern", 20), ("beta", "coop", 30),
            ("full", "Full-time", 50), ("missing", None, 60), ("old", "Intern", 31*86400),
            ("future", "Intern", -86400), ("undated", "Intern", None), ("inactive", "Intern", 5),
            ("title", "Intern", 5), ("location", "Intern", 5), ("other", "Intern", 5),
        ]:
            company = key if key in ("beta", "other") else "alpha"
            conn.execute("""INSERT INTO jobs (company_id,company_name,target_job,unique_key,canonical_url,
                title,location,employment_type,posted_at,is_active,details_json,content_hash,
                extraction_method,first_seen_at,last_seen_at,content_updated_at)
                VALUES (%s,%s,'[]',%s,%s,%s,%s,%s,%s,%s,'{}','hash','fixture',1,1,1)""",
                (company, f'["{company}"]', key, f"https://example.org/{key}",
                 "Sales" if key == "title" else "Engineer <Lead>",
                 "London" if key == "location" else "Toronto", kind,
                 now-age if age is not None else None, key != "inactive"))
    return NotificationService(job_repo=jobs, user_repo=users, sub_repo=sites,
                               email_provider=ConsoleFileEmailProvider(tmp_path))


def test_selection(env):
    def keys():
        return {j["unique_key"] for j in env.select_eligible_jobs_for_user("alice")}
    assert keys() == {"coop", "intern", "beta"}
    env.user_repo.update_user("alice", target_employment_type=["Full time"])
    assert keys() == {"full"}
    env.user_repo.update_user("alice", target_employment_type=[])
    assert keys() == {"full", "missing", "coop", "intern", "beta"}
    with db_connection(env.user_repo.config) as db:
        db.execute("UPDATE users SET last_notified_at=(SELECT posted_at FROM jobs WHERE unique_key='intern')")
    assert keys() == {"coop"}


def test_queue_consent_and_empty(env, tmp_path):
    scheduler = SchedulerService(queue_repo=Mock(), user_repo=env.user_repo, sub_repo=env.sub_repo,
                                 dispatcher=InMemoryCloudTasksDispatcher())
    tasks = scheduler.enqueue_scheduled_digests(digest_key="one")["tasks"]
    assert [t["payload"]["user_id"] for t in tasks] == ["alice"]
    env.user_repo.update_user("alice", notification_turned_on=False)
    assert env.send_digest_for_user(user_id="alice", digest_key="one").status == "no_new_jobs"
    env.user_repo.update_user("alice", notification_turned_on=True, target_titles=["Director"])
    assert env.send_digest_for_user(user_id="alice", digest_key="two").status == "no_new_jobs"
    assert not list(tmp_path.iterdir())


def test_last_moment_opt_out(env, tmp_path, monkeypatch):
    persist = env.user_repo.create_or_get_digest

    def disable(**kwargs):
        result = persist(**kwargs)
        env.user_repo.update_user("alice", notification_turned_on=False)
        return result

    monkeypatch.setattr(env.user_repo, "create_or_get_digest", disable)
    assert env.send_digest_for_user(user_id="alice").status == "no_new_jobs"
    assert not list(tmp_path.iterdir())


def test_layout_confirmation_and_reenable(env, monkeypatch):
    from services.notification.unsubscribe import confirmation
    import django
    from django.test import RequestFactory
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "services/crud-api"))
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "settings")
    django.setup()
    from serializers import UserUpdateSerializer
    send = Mock(wraps=env.email_provider.send)
    monkeypatch.setattr(env.email_provider, "send", send)
    assert env.send_digest_for_user(user_id="alice").status == "sent"
    msg = send.call_args.args[0]
    soup = BeautifulSoup(msg.html_body, "html.parser")
    assert [s.text for s in soup.select("details summary")] == ["alpha", "beta"]
    assert "Engineer &lt;Lead&gt;" in msg.html_body
    assert all(term in msg.text_body for term in ("alpha", "beta", "Toronto", "Co-op"))
    link = soup.find("a", string="Unsubscribe")["href"]
    assert link in msg.text_body
    token = parse_qs(urlsplit(link).query)["token"][0]
    factory = RequestFactory()
    def enabled():
        return env.user_repo.get_user("alice")["notification_turned_on"]
    assert confirmation(factory.get(link), env.user_repo).status_code == 200 and enabled()
    for bad in ("", "garbage", token + "x"):
        assert confirmation(factory.post("/", {"token": bad}), env.user_repo).status_code == 400
        assert enabled()
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: 9999999999)
        assert confirmation(factory.post("/", {"token": token}), env.user_repo).status_code == 400
    assert confirmation(factory.post("/", {"token": token}), env.user_repo).status_code == 200
    assert not enabled()
    for value in (True, False, True):
        patch = UserUpdateSerializer(data={"notification_turned_on": value})
        assert patch.is_valid()
        env.user_repo.update_user("alice", **patch.validated_data)
        assert enabled() is value


def test_accepted_replay(env, tmp_path, monkeypatch):
    send = Mock(wraps=env.email_provider.send)
    monkeypatch.setattr(env.email_provider, "send", send)
    def deliver():
        return env.send_digest_for_user(user_id="alice", digest_key="retry")
    with monkeypatch.context() as m:
        m.setattr(env.user_repo, "mark_digest_sent", Mock(side_effect=RuntimeError("interrupted")))
        assert deliver().provider_message_id
    assert env.user_repo.get_user("alice")["last_notified_at"] is None
    finish = Mock(wraps=env.user_repo.mark_digest_sent)
    monkeypatch.setattr(env.user_repo, "mark_digest_sent", finish)
    deliver()
    cutoff = env.user_repo.get_user("alice")["last_notified_at"]
    assert cutoff and deliver().status == "skipped_already_sent"
    assert env.user_repo.get_user("alice")["last_notified_at"] == cutoff
    assert finish.call_count == send.call_count == len(list(tmp_path.glob("*.eml"))) == 1


def test_public_confirmation_requires_csrf(env, monkeypatch):
    import django
    from django.test import Client, override_settings
    from pathlib import Path
    from types import ModuleType
    from services.notification.unsubscribe import unsubscribe_url

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "services/crud-api"))
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "settings")
    django.setup()
    from routing import build_urlpatterns
    urls = ModuleType("email_confirmation_urls")
    urls.urlpatterns = build_urlpatterns(env.user_repo, env.sub_repo, developer_api_key="isolated-test")
    link = unsubscribe_url(env.user_repo.get_user("alice"), int(time.time()))
    with override_settings(ROOT_URLCONF=urls, ALLOWED_HOSTS=["testserver"]):
        client = Client(enforce_csrf_checks=True)
        page = client.get(link, secure=True)
        assert page.status_code == 200
        assert page.headers["Referrer-Policy"] == "strict-origin"
        form = BeautifulSoup(page.content, "html.parser").form
        assert form["action"] == "/unsubscribe"
        fields = {item["name"]: item["value"] for item in form.select("input")}
        assert client.post(form["action"], {"token": fields["token"]}, secure=True,
                           HTTP_ORIGIN="https://testserver").status_code == 403
        assert client.post(form["action"], fields, secure=True, HTTP_ORIGIN="null").status_code == 403
        assert env.user_repo.get_user("alice")["notification_turned_on"]
        assert client.post(form["action"], fields, secure=True, HTTP_ORIGIN="https://testserver").status_code == 200
        assert not env.user_repo.get_user("alice")["notification_turned_on"]
        for value in (True, False, True):
            response = client.patch("/api/v1/users/alice", {
                "notification_turned_on": value, "target_employment_type": ["Intern"],
            }, content_type="application/json", HTTP_X_DEVELOPER_KEY="isolated-test", secure=True)
            assert response.status_code == 200
            assert response.json()["notification_turned_on"] is value
            assert response.json()["target_employment_type"] == ["Intern"]
            assert len(env.sub_repo.list_subscriptions_for_user("alice")) == 2


def test_smtp_interruption_without_receipt_never_resends(env):
    env.email_provider = Mock(name="smtp")
    env.email_provider.name = "smtp"
    env.email_provider.send.side_effect = SystemExit
    with pytest.raises(SystemExit):
        env.send_digest_for_user(user_id="alice", digest_key="smtp")
    replay = env.send_digest_for_user(user_id="alice", digest_key="smtp")
    assert replay.status == "skipped_ambiguous"
    assert env.email_provider.send.call_count == 1
    assert env.user_repo.get_user("alice")["last_notified_at"] is None


def test_restart_between_outbox_acceptance_and_recording(env, tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(env.user_repo, "mark_digest_sent", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            env.send_digest_for_user(user_id="alice", digest_key="restart")
    assert env.user_repo.get_user("alice")["last_notified_at"] is None
    env.email_provider = ConsoleFileEmailProvider(tmp_path)
    result = env.send_digest_for_user(user_id="alice", digest_key="restart")
    assert result.status == "sent"
    assert env.user_repo.get_user("alice")["last_notified_at"] == result.sent_at
    assert len(list(tmp_path.glob("*.eml"))) == 1


def test_provider_independent_dates_and_secondary_location(env, monkeypatch):
    monkeypatch.delenv("EMAIL_UNSUBSCRIBE_SECRET")
    monkeypatch.delenv("EMAIL_UNSUBSCRIBE_URL")
    service = NotificationService(job_repo=env.job_repo, user_repo=env.user_repo,
                                  sub_repo=env.sub_repo, email_provider=env.email_provider)
    with db_connection(env.job_repo.config) as db:
        db.execute("UPDATE jobs SET locations=ARRAY['London','Toronto'] WHERE unique_key='location'")
    assert {j["unique_key"] for j in service.select_eligible_jobs_for_user("alice")} == {
        "coop", "intern", "beta", "location",
    }


def test_recovery_uses_provider_acceptance_time(env, monkeypatch):
    from services.notification.providers import SendResult
    accepted = int(time.time()) + 45
    send = Mock(return_value=SendResult("test", "receipt", accepted_at=accepted))
    monkeypatch.setattr(env.email_provider, "send", send)
    with monkeypatch.context() as m:
        m.setattr(env.user_repo, "mark_digest_sent", Mock(side_effect=RuntimeError("interrupted")))
        assert env.send_digest_for_user(user_id="alice", digest_key="receipt").status == "failed"
    result = env.send_digest_for_user(user_id="alice", digest_key="receipt")
    assert result.sent_at == env.user_repo.get_user("alice")["last_notified_at"] == accepted
    send.assert_called_once()


def test_manual_pipeline_requests_verified_writes(env, monkeypatch):
    from services.notification.models import ManualPipelineRequest
    crawl = Mock(return_value=Mock(status="completed", discovered_count=0, created_count=0,
                                   updated_count=0, unchanged_count=0))
    monkeypatch.setattr(env.crawler_service, "crawl_company", crawl)
    env.run_manual_pipeline(ManualPipelineRequest(user_id="alice"))
    assert crawl.call_count == 2
    assert all(call.args[0].discover_blueprint and call.args[0].reconcile for call in crawl.call_args_list)
