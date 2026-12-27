## Issue 1 — Custom alert times

Should users be able to choose when they receive job alerts?

## Issue 2 — Multiple careers sites

How should Discovery handle companies with more than one careers site?

## Issue 3 — Google sign-in and session storage

How should the [API gateway](architecture.md#api-gateway) link Google identities to existing accounts and store and revoke sessions in the Auth database?


## Issue 4 — Dashboard lags when returning users open it

Returning users can experience a delay because the dashboard checks the session twice and loads subscriptions and companies one after the other.

## Issue 5 — No fuzzy matching for job titles

Job title filters can miss relevant postings when titles differ slightly in spelling or wording.
