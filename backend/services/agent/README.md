# Career site agents

This internal FastAPI service proposes and verifies careers URLs. It does not create company records or write to the jobs database. Run it behind the backend's access controls. The service itself has no public authentication layer.

## Start the server

Configure `GEMINI_API_KEY` (or `OPENAI_API_KEY` as OpenAI fallback) in the server environment or the ignored project `.env` file. Both agents read the same configured key at startup. Restart after rotation. Optional model overrides: `GEMINI_MODEL` (default `gemini-3.1-flash-lite`) or `OPENAI_AGENT_MODEL` / `OPENAI_MODEL` (default `gpt-4o-mini`).

From the repository root, use the project's existing Python environment and dependencies.

```bash
.venv/bin/python -m uvicorn services.agent.app:app --host 127.0.0.1 --port 8004
```

## Agent A

```bash
curl -sS http://127.0.0.1:8004/agents/propose \
  -H 'Content-Type: application/json' \
  -d '{"company_name":"Adobe"}'
```

The agent uses Google Search to propose an employer careers page or a dedicated hosted board. A successful response contains `career_url`, either an HTTP(S) URL or `null` if the company cannot be identified confidently. A proposal still needs verification.

## Agent B

```bash
curl -sS http://127.0.0.1:8004/agents/verify \
  -H 'Content-Type: application/json' \
  -d '{"company_name":"Adobe","candidate_url":"https://adobe.wd5.myworkdayjobs.com/external_experienced"}'
```

The agent sends the company and candidate URL to Gemini. A positive result requires both a company match and successful retrieval of the submitted URL through URL context. Unreadable pages and redirects with a different reported URL can yield a negative result. A negative result includes a hint for manual entry.

```json
{"verified":true,"hint":null}
```

The endpoints also accept the frontend Add New form's `name` and `url` fields as aliases for `company_name` and `candidate_url`. Send only one spelling of each field. These are synchronous backend calls. The frontend's task submission, review and confirmation workflow is separate.

## Errors and tests

Errors use `{"error":{"code":"invalid_input","message":"..."}}`. HTTP 422 means invalid input, 429 indicates rate limiting, 502 indicates provider failure or invalid output, 503 indicates missing or invalid configuration, and 504 indicates a timeout. Do not send credentials in a request body or URL.

Run `.venv/bin/python -m pytest -q services/agent/tests` to exercise the HTTP contract with a fake Gemini transport. The tests need no live credentials or database.
