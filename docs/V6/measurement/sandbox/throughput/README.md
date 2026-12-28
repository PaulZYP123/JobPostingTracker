# How fast did the workers commit work?

[Scale test](../distributed.py) · [Per-trial rates](results.json)

Divide verified completed runs or staged rows by elapsed wall time. Each trial times thread startup, dispatch, lease acquisition, payload creation, transactional staging, lease release and thread shutdown. Blueprint setup and verification queries fall outside the timer.

The same machine runs the Python threads and PostgreSQL. Each trial processes 200 companies through an eight-connection pool. Worker order rotates across three trials to reduce order bias. Compare medians and examine the spread before selecting concurrency. Staging excludes network crawling, model calls and final inventory reconciliation.
