# V6 · Distributed systems benchmarks

**Four workers increased staging throughput by 63% over one worker.** Doubling the worker count again added 11% throughput while nearly doubling p95 latency. Four workers are a reasonable starting point for sustained load testing.

The benchmarks ran on one host with a private PostgreSQL instance, synthetic job records and recorded HTML or JSON responses. Rates describe this local workload. Network crawling, Cloud Run startup and live email delivery are outside the measurements.

## Throughput and latency

[1,800 crawl runs](sandbox/volume/README.md) submitted **108,000 records** across nine trials. PostgreSQL retained **90,000 staged rows** after merging 18,000 repeated inputs by run ID and URL. Each trial reused the same 10,000 distinct URLs across 200 companies.

| Worker threads | Completed runs/s | Staged rows/s | p50 | p95 | p99 |
|---:|---:|---:|---:|---:|---:|
| 1 | 94.07 | 4,704 | 10.4 ms | 12.5 ms | 13.8 ms |
| 4 | 153.35 | 7,668 | 22.1 ms | 30.9 ms | 117.4 ms |
| 8 | 170.22 | 8,511 | 44.5 ms | 61.7 ms | 70.3 ms |

[Throughput](sandbox/throughput/README.md) and [latency](sandbox/tail_latency/README.md) are medians of three trials per worker count. Latency includes connection checkout, lease acquisition and staging through commit. It excludes queue wait. Four-worker p99 ranged from 29.9 to 195.9 ms, so the apparent p99 improvement at eight workers needs more samples.

## Backlog and retries

In a separate [100-task extraction replay](sandbox/backlog/README.md), four workers reduced median drain time from **1.469 s to 0.468 s**. When every fifth task failed once, drain time rose to **0.498 s**. Counting unique completions kept the 20 extra attempts from inflating throughput.

## Reliability and resource limits

| Experiment | Observation | Engineering implication |
|---|---|---|
| [Lease contention](sandbox/lease_contention/README.md) | 800 claims across 100 races, exactly 100 winners | Count rounds with conflicting owners separately from expected claim refusals. |
| [Checkpoint recovery](sandbox/checkpoint_recovery/README.md) | 50/50 recoveries, 50 stale writes rejected, 13.1 ms p95 after forced expiry | Real recovery time must also include detection, lease timeout and redelivery. |
| [Retry amplification](sandbox/retry_amplification/README.md) | 10,000 tasks required 13,000 attempts when 20% failed once and 5% failed permanently. 500 reached the dead-letter queue. | Separate permanent failures from transient ones to avoid spending retries on work that cannot succeed. |
| [Pool exhaustion](sandbox/pool_exhaustion/README.md) | Eight probes took 65 ms with four free slots and 215 ms with one. With none free, all timed out. All succeeded after release. | Watch checkout latency before timeouts appear. |
| [Rule reuse](sandbox/rule_reuse/README.md) | 6 of 8 crawls reused a saved rule without calling the simulated generator. | Measure reuse across representative sites before estimating model costs. |
| [Duplicate alerts](sandbox/duplicate_alerts/README.md) | No duplicate among two confirmed local messages. One interrupted mock SMTP delivery had unknown status. | Track uncertain deliveries separately. A skipped retry may also mean a missed alert. |

## Reproduction

<details>
<summary>Environment, commands and recorded results</summary>

Run from the repository root as a non-root user. Use the repository Python 3.12 virtual environment with the V6 test dependencies and PostgreSQL server tools (tested with PostgreSQL 16). The first run installs psycopg-pool 3.2.6 into ignored local .deps if missing. The measurement phase runs offline with an empty inherited application environment, dotenv disabled, a temporary home, mocked HTTP and a private socket-only PostgreSQL cluster from the V6 test fixture in backend/test/V6/conftest.py.

```sh
bash docs/V6/measurement/sandbox/run.sh
python3 docs/V6/measurement/sandbox/report.py
```

The [runner](sandbox/run.sh) executes ten checks across [workflow tests](sandbox/measure.py) and [load and recovery tests](sandbox/distributed.py). Run one copy at a time. The [report](sandbox/report.py) aggregates the six load and recovery metrics. Each metric folder contains its method and raw results. Rerunning replaces the JSON files. This summary preserves the recorded baseline.

</details>
