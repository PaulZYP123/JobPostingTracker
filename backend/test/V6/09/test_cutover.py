"""Cloud Run cutover contracts, exercised without cloud credentials."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from databases.db import DatabaseConfig
from databases.subscriptions.repository import SubscriptionRepository

CRUD = Path(__file__).resolve().parents[3] / "services/crud-api"


@pytest.fixture
def workflow(cluster, monkeypatch):
    monkeypatch.syspath_prepend(str(CRUD))
    from discovery import DiscoveryWorkflow
    from discovery_queue import Operations

    sites = SubscriptionRepository(DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres"))
    ops = Operations(sites.config)
    ops.migrate()
    agent = Mock()
    agent.verify.return_value = False, "Please correct the URL"
    return DiscoveryWorkflow(user_repo=Mock(), sub_repo=sites, operations=ops, agent_client=agent)


def test_crash_after_commit_and_concurrent_sweeps(workflow):
    from discovery_queue import Operations

    send = Mock(side_effect=SystemExit)
    workflow.store.send = send
    with pytest.raises(SystemExit):
        workflow.submit_task(user_id="a", name="Mozilla", operation_key="one")
    restarted = Operations(workflow.sub_repo.config)
    restarted.send = Mock()
    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(lambda _: restarted.sweep(), range(2))) == 1
    restarted.send.assert_called_once()
    key = restarted.send.call_args.args[0]
    assert restarted.get(key)["status"] == "Queued"
    assert restarted.sweep() == 0


def test_retry_ownership_and_terminal_replay(workflow):
    workflow.store.send = Mock(side_effect=TimeoutError)
    args = dict(user_id="a", name="Python", url="https://www.python.org/jobs/", operation_key="two")
    code, data = workflow.submit_task(**args)
    assert code == 202
    key = data["id"]
    assert workflow.submit_task(**dict(args, name="Other"))[0] == 409
    workflow.store.send = Mock()
    assert workflow.submit_task(**args)[1]["id"] == key
    assert workflow.get_task_response(key, actor_uid="b", is_staff=False)[0] == 403
    assert workflow.confirm_task(key, actor_uid="b", is_staff=False)[0] == 403
    for _ in range(2):
        workflow.store.execute(key, workflow._run_task)
    assert workflow.store.get(key)["status"] == "Failed"
    workflow.agent_client.verify.assert_called_once()


def test_named_oidc_task(monkeypatch):
    monkeypatch.syspath_prepend(str(CRUD))
    from discovery_queue import submit
    from google.api_core.exceptions import AlreadyExists

    monkeypatch.setenv("DISCOVERY_QUEUE", "projects/p/locations/us-central1/queues/staging-discovery")
    monkeypatch.setenv("DISCOVERY_URL", "https://discovery.run.app")
    monkeypatch.setenv("DISCOVERY_INVOKER", "queue@example.invalid")
    client = Mock()
    client.create_task.side_effect = AlreadyExists("accepted")
    submit("disc_test", client)
    task = client.create_task.call_args.kwargs["task"]
    assert task["name"].endswith("/tasks/disc_test")
    req = task["http_request"]
    assert json.loads(req["body"]) == {"id": "disc_test"}
    assert req["oidc_token"] == {"audience": "https://discovery.run.app",
                                 "service_account_email": "queue@example.invalid"}


def test_private_worker_rejects_anonymous(monkeypatch):
    monkeypatch.syspath_prepend(str(CRUD))
    from discovery_worker import application
    import httpx

    monkeypatch.setenv("DISCOVERY_URL", "https://discovery.run.app")
    monkeypatch.setenv("DISCOVERY_INVOKER", "queue@example.invalid")
    with httpx.Client(transport=httpx.WSGITransport(app=application), base_url="https://worker") as client:
        assert client.post("/execute", json={"id": "disc_test"}).status_code == 401
        assert client.post("/sweep").status_code == 404


def test_anonymous_discovery_never_reaches_stream(monkeypatch):
    monkeypatch.syspath_prepend(str(CRUD))
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "settings")
    import django
    django.setup()
    from gateway_views import GatewayDiscoveryTaskListCreateView
    from rest_framework.test import APIRequestFactory

    bridge = Mock()
    view = GatewayDiscoveryTaskListCreateView.as_view(token_verifier=Mock(), stream_bridge=bridge)
    request = APIRequestFactory().post("/gateway/api/v1/discovery/tasks", {"name": "Mozilla"},
                                       format="json", HTTP_X_REQUEST_ID="anon")
    response = view(request)
    assert response.status_code == 401 and response["X-Request-ID"] == "anon"
    bridge.dispatch.assert_not_called()


def test_review_survives_worker_restart_and_duplicate_delivery(workflow):
    from discovery_queue import Operations

    workflow.store.send = Mock()
    workflow.agent_client.propose.return_value = "https://www.python.org/jobs/"
    workflow.agent_client.verify.return_value = True, None
    _, task = workflow.submit_task(user_id="owner", name="Python", operation_key="review")
    key = task["id"]
    workflow.store = Operations(workflow.sub_repo.config)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: workflow.store.execute(key, workflow._run_task), range(2)))
    workflow.agent_client.verify.assert_called_once()
    assert workflow.store.get(key)["status"] == "Awaiting confirmation"
    workflow.user_repo.get_user.return_value = {"new_subscriber_policy": "only_new"}
    code, company = workflow.confirm_task(key, actor_uid="owner", is_staff=False)
    assert code == 200
    workflow.store = Operations(workflow.sub_repo.config)
    assert workflow.confirm_task(key, actor_uid="owner", is_staff=False) == (200, company)
    assert len(workflow.sub_repo.list_subscriptions_for_user("owner")) == 1


def test_sweep_rejects_missing_identity(monkeypatch):
    monkeypatch.syspath_prepend(str(CRUD))
    from discovery_worker import application
    import httpx

    monkeypatch.setenv("DISCOVERY_ROLE", "sweep")
    monkeypatch.setenv("SWEEP_URL", "https://sweep.run.app")
    monkeypatch.setenv("SWEEP_INVOKER", "scheduler@example.invalid")
    with httpx.Client(transport=httpx.WSGITransport(app=application), base_url="https://worker") as client:
        assert client.post("/sweep").status_code == 401
        assert client.post("/execute").status_code == 404
