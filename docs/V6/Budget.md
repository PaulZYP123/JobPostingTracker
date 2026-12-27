# V6 Budget

The baseline assumes **7 billed seconds per crawl batch**. This is a planning estimate pending benchmarks.

Monthly estimates in USD for the [planned V6 stack](MigrationPlan.md#planned-tech-stack) after application cutover. The scenarios retain the V5 company and subscriber counts. They assume 30 days, Google Cloud in Iowa (`us-central1`), request-based Cloud Run billing, zero minimum Cloud Run instances, an always-on Redis and consumer VM, provisioned Cloud SQL and unused account-level free allowances. Runtime and traffic figures are planning assumptions pending measurements.

## Prototype

Run Angular, Django and the workers locally with Redis, PostgreSQL, saved blueprints and the email outbox for **$0 in incremental cloud charges**. A deployed test environment incurs usage charges under the same rules as production. Keep test email recipients and queues separate.

## Production launch

| Monthly workload | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| Companies | 200 | 400 | 500 |
| Opted-in subscribers | 10 | 200 | 500 |
| New company submissions | 20 | 80 | 150 |
| Scheduled crawls | 72,000 | 144,000 | 180,000 |
| Crawl batches including continuations | 79,200 | 158,400 | 198,000 |
| Digest checks | 3,600 | 72,000 | 180,000 |
| Emails at a 20% match rate | 720 | 14,400 | 36,000 |
| Combined Angular asset, proxy and Django requests | 10,000 | 100,000 | 250,000 |
| Cloud Tasks operations | 165,640 | 460,960 | 756,300 |
| Cloud Run vCPU-seconds | 561,640 | 1,203,040 | 1,618,940 |
| Cloud Run GiB-seconds | 613,460 | 1,266,800 | 1,641,070 |
| Redis and CRUD consumer VM | e2-small | e2-small | e2-medium |
| Cloud SQL instance | db-f1-micro | db-g1-small | 1 vCPU, 3.75 GiB |
| Cloud SQL SSD / backups (GiB) | 10 / 5 | 10 / 5 | 20 / 10 |

| Monthly cost | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| Cloud Run CPU | $9.16 | $24.55 | $34.53 |
| Cloud Run memory | $0.63 | $2.27 | $3.20 |
| Cloud SQL compute | $7.67 | $25.55 | $49.31 |
| Cloud SQL SSD and backups | $2.10 | $2.10 | $4.20 |
| Redis and CRUD consumer VM | $12.23 | $12.23 | $24.46 |
| VM disk and IPv4 allowance | $4.05 | $4.05 | $4.45 |
| Cloud Run requests and API Gateway | $0.00 | $0.00 | $0.00 |
| Cloud Scheduler and Cloud Tasks | $0.00 | $0.00 | $0.00 |
| Artifact Registry | $0.45 | $0.45 | $0.45 |
| Domain allowance | $1.25 | $1.25 | $1.25 |
| Resend | $0.00 | $20.00 | $20.00 |
| Company discovery and blueprint generation | $0.29 | $0.76 | $1.20 |
| Network transfer and operational contingency | $2.00 | $5.00 | $10.00 |
| **Estimated total** | $39.83 | $98.21 | $153.05 |

## Cloud Run and scheduling

The [Angular dashboard](architecture.md#angular-dashboard) uses an Nginx service on Cloud Run. The model counts a proxied API request once for Nginx and once for Django. The [dashboard loading sequence](LaggingSolution.md) uses one session lookup, one catalog request and, for signed-in users, one subscription request. These calls are included in web traffic. Measure Django time waiting for Redis replies within the web request duration. Parallel loading reduces elapsed time without eliminating the catalog or subscription call.

- **Compute.** Each crawl batch uses 1 vCPU for 7 billed seconds, including startup and network waits. Assume 90% use 1 GiB and 10% use 2 GiB for Chromium. Each batch therefore averages 7.7 GiB-seconds. Assume one extra batch for 10% of scheduled crawls. All other requests use 1 vCPU and 0.5 GiB, with 0.2 seconds per web request, 1 second per digest check, 10 seconds per discovery and 1 second per scheduler invocation. This assumes no savings from overlapping requests.
- **Rates.** Apply [Cloud Run request-based pricing](https://cloud.google.com/run/pricing) once across all services. CPU costs $0.000024 per vCPU-second above 180,000 and memory costs $0.0000025 per GiB-second above 360,000. Both Cloud Run requests and [API Gateway calls](https://cloud.google.com/api-gateway/pricing) stay under their respective 2 million allowances.
- **Dispatch.** Three [Cloud Scheduler jobs](https://cloud.google.com/scheduler/pricing) cover even-hour crawls, odd-hour digests and an assumed hourly recovery sweep, or 1,440 invocations. Each company and opted-in subscriber gets 360 scheduled checks. [Cloud Tasks](https://cloud.google.com/tasks/pricing) counts one creation and one delivery per crawl batch, digest check or company submission at up to 32 KB each. The first million operations are free, then $0.40 per million. Retries add operations and compute.
- **Deployment.** Allow 5 GiB of images including rollback versions at [Artifact Registry](https://cloud.google.com/artifact-registry/pricing) rates of $0.10 per GiB-month after 0.5 GiB free. The domain allowance is $15 per year.

## Database, email and model usage

The [V5 hosting estimates](../V5%20%28second%20sprint%29/Budget.md) supply the monthly [Cloud SQL](https://cloud.google.com/sql/pricing) and [VM](https://cloud.google.com/products/compute/pricing/general-purpose) allowances. These are planning inputs, not a current provider quote. The VM line assumes Redis and persistent CRUD consumers share one host. The disk and IPv4 allowance excludes the separately listed domain. Use private networking for Redis. Remove the IPv4 allowance if the deployment has no billable public address.

Cloud SQL holds application data, sessions, blueprint versions and recovery records. Redis holds request and response streams plus temporary pagination checkpoints. Both stay provisioned between runs. Measure peak stream backlog, checkpoint memory, database connections and backup growth. The estimate excludes high availability, a separate managed Redis service and dedicated networking infrastructure.

[Resend](https://resend.com/pricing) Free allows 100 emails per day and 3,000 per month. The pilot assumes 24 per day on average. Pro allows 50,000 per month for $20. Growth exceeds that allowance if more than 27.8% of checks generate email. Opt-outs and empty digests produce no sends. Burst upgrades and overages are extra.

The model retains the [V5 model cost assumptions](../V5%20%28second%20sprint%29/Budget.md) for comparison. Budget $0.0048 per new company for URL discovery. For 10% of companies, allow one custom blueprint generation or repair cycle monthly with three calls at $0.0032 each. Round each category to cents before adding. Saved rules, ATS templates and deterministic verification incur no model calls.

## Capacity and migration costs

**Crawl duration drives the estimate.** Holding batch counts, database usage and all other costs constant gives these monthly totals.

| Average billed time per crawl batch | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| **7 seconds (baseline)** | $39.83 | $98.21 | $153.05 |
| 10 seconds | $46.19 | $110.93 | $168.95 |
| 30 seconds | $88.56 | $195.67 | $274.88 |

At growth, another 10 billed seconds per batch adds $52.97 per month at the assumed memory mix. Benchmark browser and ordinary requests separately. At 7 seconds per batch, one worker slot clears the pilot and small launch workloads in about 26 and 51 minutes respectively. Growth needs at least two concurrent slots to clear 550 batches in under an hour, before retries. Tune queue dispatch and database connection limits together.

During migration, count the existing Cloud SQL instance and retained VM once. Add only temporary duplicate services, additional disks, snapshot storage and parallel test traffic for their actual overlap. Measure retries, browser launches and blueprint repairs separately before resizing the pilot.

The contingency is a planning allowance for network transfer, logs, secrets and backup history. Replace it with measured charges after staging. The totals exclude taxes, engineering time, manual review, separate staging infrastructure and any usage above the modeled allowances.
