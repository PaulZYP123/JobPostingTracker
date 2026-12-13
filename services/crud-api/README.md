# CRUD API Service (Django + Django REST Framework)

Manages users, company sources, user-to-company subscriptions, health, and the crawl-plan endpoint in MySQL (`jobalerts_users` and `jobalerts_subscriptions`), sharing the exact repositories used by the crawler and notification services.

## Entry Points (Port 8002)

Production (Gunicorn WSGI):
```bash
PYTHONPATH=. .venv/bin/gunicorn wsgi:application \
  --chdir services/crud-api \
  --bind 0.0.0.0:8002 \
  --workers 1 \
  --threads 4
```

Local development (Django `manage.py`):
```bash
PYTHONPATH=. .venv/bin/python services/crud-api/manage.py runserver 0.0.0.0:8002
```

## Endpoints (Root & `/api/v1` Aliases)
- `GET /health` (`GET /api/v1/health`)
- **Users**: `POST /users`, `GET /users`, `GET /users/{id}`, `PATCH /users/{id}`, `DELETE /users/{id}`
- **Companies**: `POST /companies`, `GET /companies`, `GET /companies/{id}`, `PATCH /companies/{id}`, `DELETE /companies/{id}`
- **Subscriptions**: `POST /subscriptions`, `GET /subscriptions`, `GET /subscriptions/{id}`, `PATCH /subscriptions/{id}`, `DELETE /subscriptions/{id}`
- **Crawl Plan**: `GET /crawl-plan` (`GET /api/v1/crawl-plan`)

## Example Requests

Create a user:
```bash
curl -sS -X POST http://localhost:8002/users \
  -H "Content-Type: application/json" \
  -d '{"email":"newuser@example.com","display_name":"New User","timezone":"America/New_York","digest_hour":10}'
```

Create a company source:
```bash
curl -sS -X POST http://localhost:8002/companies \
  -H "Content-Type: application/json" \
  -d '{"company_id":"stripe","name":"Stripe","career_url":"https://boards.greenhouse.io/stripe"}'
```

Subscribe a user to a company:
```bash
curl -sS -X POST http://localhost:8002/subscriptions \
  -H "Content-Type: application/json" \
  -d '{"user_id":"usr_allan","company_id":"stripe","target_jobs":["Software Engineer","ML Engineer"],"include_existing_jobs":true}'
```
