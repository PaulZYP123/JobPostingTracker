# What did a slow task experience?

[Scale test](../distributed.py) · [All 1,800 timings in milliseconds](results.json)

For each worker task, the timer starts when its thread begins execution and ends after the staging transaction commits. It includes connection checkout and excludes waiting in the executor queue. Each trial uses the nearest-rank percentile of 200 durations. The summary takes the median of the three trial percentiles for each worker count.

Compare p95 alongside throughput. Adding workers can increase completed work per second while individual operations take longer. With 200 observations, only two values sit above the p99 rank. Use a longer sustained run before setting a service objective.
