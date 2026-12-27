# V6 Budget

The baseline assumes **7 billed seconds per crawl batch**. This is a planning estimate pending benchmarks.

Monthly estimates in USD for the [planned serverless stack](MigrationPlan.md#planned-tech-stack) after the database cutover. The scenarios retain the V5 company and subscriber counts. They assume 30 days, Google Cloud in Iowa (`us-central1`), request-based Cloud Run billing, zero minimum instances and unused account-level free allowances. Runtime and traffic figures are planning assumptions pending measurements.

## Prototype

Run Angular, Django and the workers locally with PostgreSQL, saved blueprints and the email outbox for **$0 in incremental cloud charges**. A deployed test environment incurs usage charges under the same rules as production. Keep test email recipients and queues separate.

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
| Neon CU-hours | 60 | 120 | 190 |
| Neon database storage in GB | 5 | 10 | 20 |

| Monthly cost | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| Cloud Run CPU | $9.16 | $24.55 | $34.53 |
| Cloud Run memory | $0.63 | $2.27 | $3.20 |
| Neon Launch compute | $6.36 | $12.72 | $20.14 |
| Neon storage | $1.75 | $3.50 | $7.00 |
| Cloud Run requests and API Gateway | $0.00 | $0.00 | $0.00 |
| Cloud Scheduler and Cloud Tasks | $0.00 | $0.00 | $0.00 |
| Artifact Registry | $0.45 | $0.45 | $0.45 |
| Domain allowance | $1.25 | $1.25 | $1.25 |
| Resend | $0.00 | $20.00 | $20.00 |
| Company discovery and blueprint generation | $0.29 | $0.76 | $1.20 |
| Network transfer and operational contingency | $2.00 | $5.00 | $10.00 |
| **Estimated total** | $21.89 | $70.50 | $97.77 |

## Cloud Run and scheduling

The [Angular dashboard](architecture.md#angular-dashboard) uses an Nginx service on Cloud Run. The model counts a proxied API request once for Nginx and once for Django. The previous VM, its disk and public IP, and the Redis server are retired. No dedicated frontend VM or browser fleet remains.

- **Compute.** Each crawl batch uses 1 vCPU for 7 billed seconds, including startup and network waits. Assume 90% use 1 GiB and 10% use 2 GiB for Chromium. Each batch therefore averages 7.7 GiB-seconds. Assume one extra batch for 10% of scheduled crawls. All other requests use 1 vCPU and 0.5 GiB, with 0.2 seconds per web request, 1 second per digest check, 10 seconds per discovery and 1 second per scheduler invocation. This assumes no savings from overlapping requests.
- **Rates.** Apply [Cloud Run request-based pricing](https://cloud.google.com/run/pricing) once across all services. CPU costs $0.000024 per vCPU-second above 180,000 and memory costs $0.0000025 per GiB-second above 360,000. Both Cloud Run requests and [API Gateway calls](https://cloud.google.com/api-gateway/pricing) stay under their respective 2 million allowances.
- **Dispatch.** Three [Cloud Scheduler jobs](https://cloud.google.com/scheduler/pricing) cover even-hour crawls, odd-hour digests and an assumed hourly recovery sweep, or 1,440 invocations. Each company and opted-in subscriber gets 360 scheduled checks. [Cloud Tasks](https://cloud.google.com/tasks/pricing) counts one creation and one delivery per crawl batch, digest check or company submission at up to 32 KB each. The first million operations are free, then $0.40 per million. Retries add operations and compute.
- **Deployment.** Allow 5 GiB of images including rollback versions at [Artifact Registry](https://cloud.google.com/artifact-registry/pricing) rates of $0.10 per GiB-month after 0.5 GiB free. The domain allowance is $15 per year.

## Database, email and model usage

[Neon Launch](https://neon.com/pricing) costs $0.106 per compute-unit hour and $0.35 per GB-month for database storage. The scenarios assume different active hours and compute sizes. At 0.25 CU, 60 CU-hours represents 240 active hours. Recovery sweeps, dashboard traffic and open transactions can keep the database active. Measure actual suspension and cross-provider data transfer.

[Resend](https://resend.com/pricing) Free allows 100 emails per day and 3,000 per month. The pilot assumes 24 per day on average. Pro allows 50,000 per month for $20. Growth exceeds that allowance if more than 27.8% of checks generate email. Opt-outs and empty digests produce no sends. Burst upgrades and overages are extra.

The model retains the [V5 model cost assumptions](../V5%20%28second%20sprint%29/Budget.md) for comparison. Budget $0.0048 per new company for URL discovery. For 10% of companies, allow one custom blueprint generation or repair cycle monthly with three calls at $0.0032 each. Round each category to cents before adding. Saved rules, ATS templates and deterministic verification incur no model calls.

## Capacity and migration costs

**Crawl duration drives the estimate.** Holding batch counts, database usage and all other costs constant gives these monthly totals.

| Average billed time per crawl batch | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| **7 seconds (baseline)** | $21.89 | $70.50 | $97.77 |
| 10 seconds | $28.25 | $83.22 | $113.67 |
| 30 seconds | $70.62 | $167.96 | $219.60 |

At growth, another 10 billed seconds per batch adds $52.97 per month at the assumed memory mix. Benchmark browser and ordinary requests separately. At 7 seconds per batch, one worker slot clears the pilot and small launch workloads in about 26 and 51 minutes respectively. Growth needs at least two concurrent slots to clear 550 batches in under an hour, before retries. Tune queue dispatch and database connection limits together.

During migration, add the actual overlapping VM, disk, IP and Cloud SQL charges from the [V5 hosting model](../V5%20%28second%20sprint%29/Budget.md) for the time those resources remain provisioned. Count Neon only from its activation. Avoid counting shared domain and email subscriptions twice.

The contingency is a planning allowance for network transfer, logs, secrets and backup history. Replace it with measured charges after staging. The totals exclude taxes, engineering time, manual review, separate staging infrastructure and any usage above the modeled allowances.
