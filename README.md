# JobPostingTracker

JobPostingTracker is a project for tracking new job postings on company career websites and notifying users by email. Users will be able to subscribe to companies they are interested in and receive updates with job titles and links, reducing the need to check each website manually.

The planned workflow crawls subscribed company websites, stores and updates job listings, matches new jobs to user subscriptions, and sends email notifications. The project is in its initial development stage; see the [roadmap](docs/roadmap.md) for the implementation order.

## Architecture

The original architecture diagram outlines four services—CRUD API, scheduler, crawler, and notifications—and three databases for users, subscriptions, and jobs.

![Original JobPostingTracker architecture diagram showing subscription management, scheduled crawling, job storage, and email notifications](docs/images/architecture.png)
