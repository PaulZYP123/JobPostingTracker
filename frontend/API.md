# Frontend integration

The frontend host proxies /api/ to the Django CRUD service on jobalerts-vm. The default UI uses only GET /api/v1/companies?active_only=true and adds q for search. Responses are arrays with id, name, career_url and is_active. Vite forwards only company list GETs to the local Nginx listener.

## Account integration

Set VITE_GATEWAY_BASE_URL to a same-origin gateway prefix such as /gateway/api/v1 only when a trusted proxy routes it through API Gateway and a verified login flow establishes the Django session. The current frontend Nginx configuration lacks this route. Direct requests to Django gateway views require gateway service authentication. Keep service credentials out of browser code.

The adapter reads GET /auth/session and uses authenticated, user_id and email. Django accepts an existing email or user ID at POST /auth/session. This alone does not verify identity. The UI relies on an externally established session and does not offer an email-only login.

- GET /subscriptions filters by user_id and active_only with the maximum limit of 500. There is no offset in the inspected handler. Subscription id identifies the relationship, company_id identifies the card.
- POST /subscriptions sends user_id and company_id with default job preferences. DELETE /subscriptions/{id} removes the relationship. DELETE /auth/session logs out.
- Before writes, GET /auth/csrf sets the cookie and supplies csrf_token for X-CSRFToken. The adapter checks the session again and sends same-origin cookies.
- Django handles resource operations through Redis Streams and returns the operation response directly. The browser never connects to Redis, crawlers or notification workers.

Company management is restricted for subscribers. No subscriber discovery task routes or Google login redirect were present in the inspected gateway URL configuration. These controls remain demo-only.
