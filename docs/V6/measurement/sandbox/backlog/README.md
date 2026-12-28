# Backlog drain time and throughput

In test_backlog the timer starts after enqueue and stops when the last worker finishes, including retries. Throughput is 100 unique completions divided by median drain seconds over five runs. Each task uses the in-memory V6 dispatcher, a 10 ms simulated wait and the Greenhouse extractor on the same 129-job Mozilla snapshot. A failed attempt waits and then retries in the next batch. There are no new arrivals.

| Workers | Attempts | Median seconds | Tasks/s |
|---|---|---|---|
| 1 | 100 | 1.4693 | 68.06 |
| 4 | 100 | 0.4675 | 213.90 |
| 4 | 120 | 0.4984 | 200.64 |

Four threads gave 3.14× throughput. Failing every fifth task once added 6.6% to drain time. Track unique completions separately from attempts so retries cannot inflate throughput. Cloud Tasks backoff, cold starts, remote fetches and storage writes are outside this test.

[Five samples per configuration](results.json)
