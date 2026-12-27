# V5 Budget

Monthly planning estimates in USD using the rates carried forward from December 12, 2026. Google Cloud prices use Iowa (us-central1). Estimates assume 730 hours of always-on compute and 30 days of workload per month.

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

The launch estimate includes managed Google Cloud API Gateway at the HTTPS edge. The React frontend, Django application gateway, workers, cron, and Redis share one Compute Engine VM in this cost model. The application gateway uses separate Redis request and response streams. PostgreSQL runs on one single-zone Cloud SQL instance. The estimate assumes that the planned Google OAuth integration runs in Django, that the Auth database's user and session records fit in the same Cloud SQL instance, and that Redis fits on the VM. Launch includes user-initiated Company Discovery, provider-specific crawlers including Workday, and odd-hour digests from a verified domain. [V5 architecture](architecture.md#api-gateway)

| Workload per month | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| Companies crawled | 200 | 400 | 500 |
| Active digest users | 10 | 200 | 500 |
| New companies submitted through Add New | 20 | 80 | 150 |
| Crawl tasks at 12 runs per company per day | 72,000 | 144,000 | 180,000 |
| Digest tasks at 12 runs per active user per day | 3,600 | 72,000 | 180,000 |
| Baseline Cloud Tasks operations for crawls and digests | 151,200 | 432,000 | 720,000 |

Crawls start on even hours. Digest tasks start on odd hours, and emails are sent only when jobs match. The monthly model uses 12 slots per day for each workflow. Discovery starts when a user selects Add New. Cloud Tasks estimates cover scheduled crawls and digests, with one create and one delivery per task and payloads within a 32 KB billing unit. Retries, larger payloads, other Cloud Tasks calls, and workloads sharing the billing account affect the free allowance. [Cloud Tasks pricing](https://cloud.google.com/tasks/pricing)

The launch scenarios assume total Google Cloud API Gateway calls across the billing account stay within the first 2 million per month. Additional calls and applicable data transfer can add charges. [API Gateway pricing](https://cloud.google.com/api-gateway/pricing)

| Monthly cost | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| Frontend, Django with its HTTP adapter, Redis, scheduler, and workers on Compute Engine. [VM pricing](https://cloud.google.com/products/compute/pricing/general-purpose) | e2-small · $12.23 | e2-small · $12.23 | e2-medium · $24.46 |
| Cloud SQL compute. [Cloud SQL pricing](https://cloud.google.com/sql/pricing) | db-f1-micro · $7.67 | db-g1-small · $25.55 | 1 vCPU and 3.75 GiB · $49.31 |
| Cloud SQL SSD and backup storage at $0.17 and $0.08 per GiB-month, respectively. [Cloud SQL pricing](https://cloud.google.com/sql/pricing) | 10 GiB SSD + 5 GiB backups · $2.10 | 10 GiB SSD + 5 GiB backups · $2.10 | 20 GiB SSD + 10 GiB backups · $4.20 |
| VM disk, public IPv4, and domain. Includes a $15/year domain allowance and 10 GiB of standard disk, or 20 GiB at growth. [Disk](https://cloud.google.com/compute/disks-image-pricing) · [IPv4](https://cloud.google.com/vpc/network-pricing) | $5.30 | $5.30 | $5.70 |
| Google Cloud API Gateway within the assumed call allowance. [API Gateway pricing](https://cloud.google.com/api-gateway/pricing) | $0.00 | $0.00 | $0.00 |
| Cloud Tasks for scheduled crawls and digests. [Queue pricing](https://cloud.google.com/tasks/pricing) | $0.00 | $0.00 | $0.00 |
| Resend base plan. Free supports 100/day and 3,000/month. Pro includes 50,000/month. [Resend pricing](https://resend.com/pricing) | Free · $0.00 | Pro · $20.00 | Pro · $20.00 |
| Company discovery model calls. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-lite) | $0.10 | $0.38 | $0.72 |
| **Launch total before email upgrades or overages** | **$27.40** | **$65.56** | **$104.39** |

If every digest task produced an email, the pilot would send up to 120 per day and 3,600 per month. Small launch and growth would send up to 72,000 and 180,000 per month. These volumes exceed the base allowances shown above. Actual sends depend on how often new jobs match. The totals exclude any plan upgrade or overages.

The discovery estimate budgets two automatic URL attempts per new company on average. Each automatic attempt uses one proposal and one verification call. A manual attempt uses verification only. Budget 8,000 input and 1,000 output tokens per call at Gemini 2.5 Flash-Lite rates of $0.10 and $0.40 per million tokens. One Google Search-grounded proposal per attempt is assumed to fit within the shared allowance of 1,500 grounded prompts per day on the paid tier. Excess grounding costs $35 per 1,000 prompts. Each automatic retry that requests a fresh proposal also counts toward that allowance. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-lite)

At an average of 30 seconds per crawl, the scenarios require at least 2, 4, and 5 concurrent crawls, respectively, to clear each even-hour crawl batch before the next odd-hour digest slot. These are minimum worker slots before retries and slow sites. Shared-core Cloud SQL instances in the pilot and small launch sit outside the Cloud SQL uptime SLA. [Cloud SQL pricing](https://cloud.google.com/sql/pricing)

## Next round · Non-outsourcing crawling

For planning, assume 10% of the existing companies use the non-outsourcing path. Each of these sites runs its saved script on the normal crawl schedule. Budget one generation or refresh per custom-script site per month, with up to three test attempts per refresh. Each attempt budgets two Gemini calls for generation and verification, at 20,000 input and 3,000 output tokens per call.

The runner estimate uses one isolated Cloud Run Job per script execution, with 1 vCPU, 512 MiB memory, and 60 billed seconds at $0.00114 per execution before free-tier credits. Actual billed time includes startup and execution. Script versions and review flags use the launch Cloud SQL instance and are assumed to fit its storage allowance. [Cloud Run pricing](https://cloud.google.com/run/pricing) · [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-lite)

| Incremental workload or cost | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| Sites using a custom script | 20 | 40 | 50 |
| Scheduled runs plus script tests | 7,260 | 14,520 | 18,150 |
| Isolated runner compute before free-tier credits | $8.28 | $16.55 | $20.69 |
| Model calls for script generation and verification | $0.38 | $0.77 | $0.96 |
| **Next-round increase** | **$8.66** | **$17.32** | **$21.65** |
| **Launch plus next round before email upgrades or overages** | **$36.06** | **$82.88** | **$126.04** |

With the full Cloud Run Jobs monthly free allowance available, the runner line would fall by up to $5.22 in each of these scenarios. The custom-site share and billed seconds per run drive the runner cost. At the pilot workload, every additional 10 sites on the same schedule would add about $4.14 per month in runner compute before credits. [Cloud Run pricing](https://cloud.google.com/run/pricing)

These estimates cover recurring service charges. One-time migration and development work, manual review, business mailbox subscriptions, network transfer, usage-based logging, container image storage, taxes, a separate Redis instance, and high availability are outside the totals.
