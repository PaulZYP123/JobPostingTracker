# V4 Budget

Monthly planning estimates in USD as of December 12, 2026. Google Cloud prices use Iowa (us-central1). Estimates assume 730 hours of always-on compute and 30 days of workload per month.

## Prototype

The prototype uses one e2-micro Compute Engine VM for FastAPI, the database, the scheduler, and workers. The estimate includes a small live company-discovery test and uses the file outbox or Resend Free for test digests.

| Item | Monthly estimate |
| --- | ---: |
| VM compute at $0.008376428/hour, 10 GiB of standard disk, and one public IPv4 address. [Compute Engine](https://cloud.google.com/products/compute/pricing/general-purpose) · [Disk](https://cloud.google.com/compute/disks-image-pricing) · [IPv4](https://cloud.google.com/vpc/network-pricing) | $10.16 |
| Cloud Tasks within its monthly free allowance. Local tests can use the in-memory dispatcher. [Cloud Tasks](https://cloud.google.com/tasks/pricing) | $0.00 |
| Test email via the file outbox or Resend Free. [Resend](https://resend.com/pricing) | $0.00 |
| Optional live discovery for 10 new companies using the model and search assumptions below. [Gemini](https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-lite) | $0.00–$0.05 |
| **Prototype total before eligible compute and disk credits** | **$10.16–$10.21** |

## Production launch

Launch includes Django and its workers on one VM, one single-zone Cloud SQL instance for the application's data, company discovery, provider-specific crawlers including Workday, and daily digests from a verified domain. The scheduler and discovery relay share the VM. The company and user counts are planning scenarios.

| Workload per month | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| Companies crawled | 200 | 400 | 500 |
| Active digest users | 10 | 200 | 500 |
| New companies queued for discovery | 20 | 80 | 150 |
| Crawl tasks at 23 runs per company per day | 138,000 | 276,000 | 345,000 |
| Digest tasks at one per active user per day | 300 | 6,000 | 15,000 |
| Baseline Cloud Tasks operations | 276,640 | 564,160 | 720,300 |

Crawling runs every hour except 9 a.m. Digests run at 9 a.m. and are sent only when jobs match. Discovery starts after a new company is added. Queue estimates assume one create and one delivery per task with payloads within a 32 KB billing unit. Retries, larger payloads, other API calls, and workloads sharing the billing account affect the free allowance. [Cloud Tasks pricing](https://cloud.google.com/tasks/pricing)

| Monthly cost | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| Django app, frontend, scheduler, and workers on Compute Engine. [VM pricing](https://cloud.google.com/products/compute/pricing/general-purpose) | e2-small · $12.23 | e2-small · $12.23 | e2-medium · $24.46 |
| Cloud SQL compute. [Cloud SQL pricing](https://cloud.google.com/sql/pricing) | db-f1-micro · $7.67 | db-g1-small · $25.55 | 1 vCPU and 3.75 GiB · $49.31 |
| Cloud SQL SSD and backup storage at $0.17 and $0.08 per GiB-month, respectively. [Cloud SQL pricing](https://cloud.google.com/sql/pricing) | 10 GiB SSD + 5 GiB backups · $2.10 | 10 GiB SSD + 5 GiB backups · $2.10 | 20 GiB SSD + 10 GiB backups · $4.20 |
| VM disk, public IPv4, and domain. Includes a $15/year domain allowance and 10 GiB of standard disk, or 20 GiB at growth. [Disk](https://cloud.google.com/compute/disks-image-pricing) · [IPv4](https://cloud.google.com/vpc/network-pricing) | $5.30 | $5.30 | $5.70 |
| Cloud Tasks for discovery, crawls, and digests. [Queue pricing](https://cloud.google.com/tasks/pricing) | $0.00 | $0.00 | $0.00 |
| Resend. Free supports 100/day and 3,000/month. Pro includes 50,000/month. [Resend pricing](https://resend.com/pricing) | Free · $0.00 | Pro · $20.00 | Pro · $20.00 |
| Company discovery model calls. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-lite) | $0.10 | $0.38 | $0.72 |
| **Launch total** | **$27.40** | **$65.56** | **$104.39** |

Discovery assumes two URL attempts per new company on average, with one proposal and one verification call per attempt. Budget 8,000 input and 1,000 output tokens per call at Gemini 2.5 Flash-Lite rates of $0.10 and $0.40 per million tokens. One Google Search-grounded proposal per attempt is assumed to fit within the shared allowance of 1,500 grounded prompts per day on the paid tier. Excess grounding costs $35 per 1,000 prompts. For example, discovering 500 companies in one day at the four-attempt limit would use 2,000 grounded proposals, costing $17.50 for grounding if the full daily allowance is otherwise available. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-lite)

At an average of 30 seconds per crawl, the scenarios require at least 2, 4, and 5 concurrent crawls, respectively, to clear each hourly batch. These are minimum worker slots before retries and slow sites. Shared-core Cloud SQL instances in the pilot and small launch sit outside the Cloud SQL uptime SLA. [Cloud SQL pricing](https://cloud.google.com/sql/pricing)

## Next round · Non-outsourcing crawling

For planning, assume 10% of the existing companies use the non-outsourcing path. Each of these sites runs its saved script on the normal crawl schedule. Budget one generation or refresh per custom-script site per month, with up to three test attempts per refresh. Each attempt budgets two Gemini calls for generation and verification, at 20,000 input and 3,000 output tokens per call.

The runner estimate uses one isolated Cloud Run Job per script execution, with 1 vCPU, 512 MiB memory, and 60 billed seconds at $0.00114 per execution before free-tier credits. Actual billed time includes startup and execution. Script versions and review flags use the launch Cloud SQL instance and are assumed to fit its storage allowance. [Cloud Run pricing](https://cloud.google.com/run/pricing) · [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-lite)

| Incremental workload or cost | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| Sites using a custom script | 20 | 40 | 50 |
| Scheduled runs plus script tests | 13,860 | 27,720 | 34,650 |
| Isolated runner compute before free-tier credits | $15.80 | $31.60 | $39.50 |
| Model calls for script generation and verification | $0.38 | $0.77 | $0.96 |
| **Next-round increase** | **$16.18** | **$32.37** | **$40.46** |
| **Launch plus next round** | **$43.58** | **$97.93** | **$144.85** |

With the full Cloud Run Jobs monthly free allowance available, the runner line would fall by up to $5.22 in each of these scenarios. The custom-site share and billed seconds per run drive the runner cost. At the pilot workload, every additional 10 sites on the same schedule would add about $7.90 per month in runner compute before credits. [Cloud Run pricing](https://cloud.google.com/run/pricing)

These estimates cover recurring service charges. One-time migration and development work, manual review, business mailbox subscriptions, network transfer, usage-based logging, container image storage, taxes, and high availability are outside the totals.
