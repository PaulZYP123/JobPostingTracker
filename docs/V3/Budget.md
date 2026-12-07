# Budget

These are monthly planning estimates in USD as of December 7, 2026. Production prices use Google Cloud's Iowa region (us-central1). Compute estimates use 730 hours per month, and workload estimates use 30 days.

### Prototype

The prototype already runs on a Google Compute Engine VM. For budgeting, assume an e2-micro in Iowa (us-central1) running 730 hours per month, with the app and database on the same VM.

| Item | Monthly cost calculation | Estimate |
| --- | --- | ---: |
| App and database | $6.11 for VM compute (730 hours × $0.008376428/hour) + $0.40 for 10 GiB of standard disk + $3.65 for one public IPv4 address (730 hours × $0.005/hour). Before free-tier credits and data transfer. [Compute pricing](https://cloud.google.com/products/compute/pricing/general-purpose?hl=en) · [Disk pricing](https://cloud.google.com/compute/disks-image-pricing) · [IP pricing](https://cloud.google.com/vpc/network-pricing) | $10.16 |
| Task queue | Use the in-memory dispatcher for tests. Cloud Tasks costs $0 within the first 1 million eligible operations per billing account each month. [Cloud Tasks pricing](https://cloud.google.com/tasks/pricing) | $0.00 |
| Email | The existing Gmail SMTP account or file outbox can send or preview test digests at no added email cost. Gmail account sending limits apply. Resend Free is also an option and includes up to 3,000 emails per month with a 100-per-day cap. [Gmail sending limits](https://support.google.com/mail/answer/22839?hl=en) · [Resend pricing](https://resend.com/pricing) | $0.00 |
| Optional LLM calls | 100 Gemini 2.5 Flash-Lite calls × 2,000 input and 500 output tokens per call. At paid rates of $0.10 and $0.40 per million tokens, respectively, that is $0.04. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-lite) | $0.00–$0.04 |
| **Total** | **Estimated prototype hosting and optional LLM usage** | **$10.16–$10.20** |

Eligible e2-micro compute and standard disk usage may be covered by the [Google Cloud Free Tier](https://docs.cloud.google.com/free/docs/free-cloud-features#compute).

### Production Level

Start with the **pilot at about $27 USD per month**. Each tier assumes one hourly crawl per company and at most one daily digest per active user. Each tier assumes one VM serving the frontend and running the API, scheduler, and workers, plus one single-zone Cloud SQL instance.

| Monthly cost | Pilot | Small launch | Growth |
| --- | ---: | ---: | ---: |
| **Estimated total** | **$27.34** | **$65.58** | **$109.22** |
| Workload | 200 companies and 10 users | 400 companies and 200 users | 500 companies and 500 users |
| Crawl tasks (companies × 24 hours × 30 days) | 144,000 | 288,000 | 360,000 |
| VM compute, 730 hours. [Compute Engine pricing](https://cloud.google.com/products/compute/pricing/general-purpose?hl=en) | e2-small × $0.016752855/hour = $12.23 | e2-small × $0.016752855/hour = $12.23 | e2-medium × $0.03350571/hour = $24.46 |
| Database compute, 730 hours. [Cloud SQL pricing](https://cloud.google.com/sql/pricing?hl=en) | db-f1-micro × $0.0105/hour = $7.67 | db-g1-small × $0.035/hour = $25.55 | 1 vCPU × $0.0413/hour + 3.75 GiB × $0.007/GiB-hour = $49.31/month |
| Database storage and backups, at $0.17/GiB-month for SSD and $0.08/GiB-month for backups. [Cloud SQL pricing](https://cloud.google.com/sql/pricing?hl=en) | 10 GiB SSD + 5 GiB backups = $2.10 | 10 GiB SSD + 5 GiB backups = $2.10 | 20 GiB SSD + 10 GiB backups = $4.20 |
| Task queue. Add one digest task per user per day to the crawl tasks, then count one create and one dispatch per task. Discovery, retries, and other API calls add operations. [Cloud Tasks pricing](https://cloud.google.com/tasks/pricing) | 288,600 operations = $0 within free allowance | 588,000 operations = $0 within free allowance | 750,000 operations = $0 within free allowance |
| Email (users × 30 days). Resend Free caps sending at 100/day and 3,000/month. Pro includes 50,000/month. [Resend pricing](https://resend.com/pricing) | Up to 300/month on Free = $0 | Up to 6,000/month on Pro = $20.00 | Up to 15,000/month on Pro = $20.00 |
| LLM, using the prototype's token and pricing assumptions. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-lite) | 100 calls = $0.04 | 1,000 calls = $0.40 | 5,000 calls = $2.00 |
| VM disk, public IP, and domain | $0.40 disk + $3.65 IPv4 + $1.25 domain = $5.30 | $0.40 disk + $3.65 IPv4 + $1.25 domain = $5.30 | $8.00 disk and IPv4 allowance + $1.25 domain = $9.25 |

The pilot and small launch use shared-core database instances, which are outside the Cloud SQL uptime SLA. The workloads are budgeting assumptions. At an average of 30 seconds per crawl, the tiers need at least 2, 4, and 5 concurrent crawls, respectively, to finish each batch within an hour. Measure crawl duration and queue delay to size workers and leave room for slow sites and retries. Estimates exclude taxes, staff time, paid search tools, usage-based networking and logging charges, and high availability.
