"""Offline HTTP contract tests with a fake Gemini endpoint."""

import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from services.agent.app import create_app
from services.agent.service import AgentService


KEY = "fake-server-only-secret"
URL = "https://jobs.example.com/Acme"
COMPANY = {"company_name": "Acme"}
CHECK = {**COMPANY, "candidate_url": URL}


def reply(result, retrieved=None):
    candidate = {
        "content": {"parts": [{"text": json.dumps(result)}]},
        "finishReason": "STOP",
    }
    if retrieved:
        candidate["urlContextMetadata"] = {"urlMetadata": [{
            "retrievedUrl": retrieved,
            "urlRetrievalStatus": "URL_RETRIEVAL_STATUS_SUCCESS",
        }]}
    return httpx.Response(200, json={"candidates": [candidate]})


@pytest.fixture(autouse=True)
def configuration(monkeypatch, caplog, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.setenv("GEMINI_MODEL", "test-model")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    caplog.set_level(logging.DEBUG)
    yield
    captured = capsys.readouterr()
    assert KEY not in caplog.text + captured.out + captured.err


def client_for(handler):
    return TestClient(create_app(AgentService(httpx.MockTransport(handler))))


def test_agents_share_server_key_and_use_different_tools(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return reply({"career_url": URL})
        return reply({"verified": True}, URL)

    client = client_for(handle)
    result = client.post("/agents/propose", json={"company_name": " Acme "})
    assert result.status_code == 200 and result.json() == {"career_url": URL}
    monkeypatch.setenv("GEMINI_API_KEY", "changed-after-startup")
    result = client.post("/agents/verify", json=CHECK)
    assert result.status_code == 200 and result.json() == {"verified": True, "hint": None}
    assert len(calls) == 2
    for request, tool, fields in zip(calls, ["google_search", "url_context"], [COMPANY, CHECK]):
        assert request.headers["x-goog-api-key"] == KEY
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/models/test-model:generateContent"
        assert KEY not in request.content.decode()
        body = json.loads(request.content)
        assert body["tools"] == [{tool: {}}]
        assert json.loads(body["contents"][0]["parts"][0]["text"]) == fields


@pytest.mark.parametrize("decision, retrieved", [(False, URL), (True, None), (True, URL + "/other")])
def test_verification_requires_both_retrieval_and_company_match(decision, retrieved):
    client = client_for(lambda request: reply({"verified": decision}, retrieved))
    result = client.post("/agents/verify", json=CHECK)
    assert result.status_code == 200
    assert result.json()["verified"] is False and result.json()["hint"]


def test_no_proposal():
    client = client_for(lambda request: reply({"career_url": None}))
    assert client.post("/agents/propose", json=COMPANY).json() == {"career_url": None}


def test_frontend_add_company_fields():
    # Automatic and manual examples from the frontend's discovery service tests.
    url = "https://example.org/jobs"
    client = client_for(lambda request: reply({"career_url": url}))
    result = client.post("/agents/propose", json={"name": "New Co"})
    assert result.json() == {"career_url": url}
    client = client_for(lambda request: reply({"verified": True}, url))
    result = client.post("/agents/verify", json={"name": "Manual", "url": url})
    assert result.json() == {"verified": True, "hint": None}
    assert client.post("/agents/verify", json={**CHECK, "url": url}).status_code == 422


@pytest.mark.parametrize("path, body", [
    ("propose", {}), ("propose", {"company_name": 1}), ("propose", {"company_name": " "}),
    ("propose", {"company_name": "x" * 201}), ("propose", {**COMPANY, "api_key": KEY}),
    ("verify", COMPANY), ("verify", {"candidate_url": URL}), ("verify", {**CHECK, "key": KEY}),
    *(("verify", {**COMPANY, "candidate_url": value}) for value in [
        "not-a-url", "ftp://example.com", "http://localhost", "http://127.0.0.1/jobs",
        "https://user:password@example.com", "https://example.com/a b", "https://", 42,
    ]),
])
def test_invalid_input_is_rejected_without_calling_provider(path, body):
    client = client_for(lambda request: pytest.fail("unexpected provider request"))
    result = client.post("/agents/" + path, json=body)
    assert result.status_code == 422 and result.json()["error"]["code"] == "invalid_input"
    assert KEY not in result.text


@pytest.mark.parametrize("path, body", [("propose", COMPANY), ("verify", CHECK)])
@pytest.mark.parametrize("failure, status, code", [
    ("missing_key", 503, "agent_unavailable"),
    ("timeout", 504, "provider_timeout"),
    ("rate_limit", 429, "rate_limited"),
    ("transport", 502, "provider_error"),
    ("server", 502, "provider_error"),
    ("malformed", 502, "invalid_result"),
    ("wrong_type", 502, "invalid_result"),
    ("echo", 502, "invalid_result"),
])
def test_safe_errors(monkeypatch, path, body, failure, status, code):
    if failure == "missing_key":
        monkeypatch.delenv("GEMINI_API_KEY")

    def handle(request):
        if failure == "timeout":
            raise httpx.ReadTimeout(KEY)
        if failure == "transport":
            raise RuntimeError(KEY)
        if failure == "rate_limit":
            return httpx.Response(429, text=KEY)
        if failure == "server":
            return httpx.Response(500, text=KEY)
        if failure == "malformed":
            return httpx.Response(200, text=KEY)
        if failure == "wrong_type":
            return reply({"career_url": "javascript:alert(1)"} if path == "propose" else {"verified": "true"})
        if failure == "echo":
            return reply({"career_url": URL + "/" + KEY})
        pytest.fail("unexpected provider request")

    result = client_for(handle).post("/agents/" + path, json=body)
    assert result.status_code == status and result.json()["error"]["code"] == code
    assert KEY not in result.text


def test_openai_provider_fallback_propose_and_verify(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setenv("OPENAI_AGENT_MODEL", "gpt-4o-mini")
    calls = []

    def handle(request):
        calls.append(request)
        if str(request.url) == URL:
            return httpx.Response(
                200,
                text="<html><head><title>Acme Careers</title></head><body>Open roles at Acme</body></html>",
            )
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert str(request.url) == "https://api.openai.com/v1/responses"
        body = json.loads(request.content)
        if body.get("tools"):
            return httpx.Response(200, json={"output_text": json.dumps({"career_url": URL})})
        return httpx.Response(200, json={"output_text": json.dumps({"verified": True})})

    client = client_for(handle)
    proposed = client.post("/agents/propose", json={"company_name": "Acme"})
    assert proposed.status_code == 200 and proposed.json() == {"career_url": URL}
    verified = client.post("/agents/verify", json=CHECK)
    assert verified.status_code == 200 and verified.json() == {"verified": True, "hint": None}
    assert len(calls) == 3
