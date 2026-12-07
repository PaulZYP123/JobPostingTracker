# CRUD API Service (V2 Step 4)

Manages users, company sources, and user-to-company subscriptions in MySQL (`jobalerts_users` and `jobalerts_subscriptions`), sharing the exact repositories used by the crawler and notification services.

## Endpoints (Port 8002)
- `GET /health`
- **Users**: `POST /users`, `GET /users`, `GET /users/{id}`, `PATCH /users/{id}`, `DELETE /users/{id}`
- **Companies**: `POST /companies`, `GET /companies`, `GET /companies/{id}`, `PATCH /companies/{id}`, `DELETE /companies/{id}`
- **Subscriptions**: `POST /subscriptions`, `GET /subscriptions`, `GET /subscriptions/{id}`, `PATCH /subscriptions/{id}`, `DELETE /subscriptions/{id}`
- **Crawl Plan**: `GET /crawl-plan`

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
