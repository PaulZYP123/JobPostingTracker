## Issue 3 — Custom alert times

Should users be able to choose when they receive job alerts?

## Issue 5 — Multiple careers sites

How should Discovery handle companies with more than one careers site?

## Issue 6 — Google sign-in and session storage

How should the [API gateway](architecture.md#api-gateway) link Google identities to existing accounts and store and revoke sessions in the Auth database?


## Issue 7 — Dashboard lags when returning users open it

Returning users can experience a delay because the dashboard checks the session twice and loads subscriptions and companies one after the other.

## Issue 8 — Cannot edit job alert preferences

Users cannot edit job title or location filters for their company subscriptions in the frontend.

## Issue 9 — Missing unsubscribe button in alert emails

Job alert emails have no unsubscribe button, so recipients must visit the website to stop alerts.

## Issue 10 — Non-outsourcing companies remain unsupported

The production crawler cannot track openings at companies that host their own job listings without a supported third-party applicant tracking system.

## Issue 11 — No grouping by employment type

Job postings are not grouped into internships and full-time roles.

## Issue 12 — No fuzzy matching for job titles

Job title filters can miss relevant postings when titles differ slightly in spelling or wording.
