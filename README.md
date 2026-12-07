# JobPostingTracker

JobPostingTracker is a group project for tracking job posts on company career websites and notifying users about new opportunities.

The current implementation includes an API for managing users, companies, and subscriptions, a crawler for known career sites, and email digests matched to user preferences. The V3 design adds automatic career-site discovery and calls for hourly discovery and crawls, plus a daily digest at 9 a.m.

- [V3 architecture](docs/V3/architecture.md) describes the workflows, services, and databases.
- [V3 to-do list and implementation status](docs/V3/ToDo.md) tracks what's in place and what's planned.
