# Connection pool exhaustion rate

In test_pool the application database helper uses a four-slot psycopg pool with a five-second acquisition timeout against local PostgreSQL. Eight concurrent probes each hold a connection for a 25 ms SQL sleep. The rate divides pool timeouts by probe attempts, excluding deliberately held connections.

| Held slots | Timeouts | Whole batch seconds |
|---|---|---|
| 0 | 0/8 | 0.065 |
| 3 | 0/8 | 0.215 |
| 4 | 8/8 | 5.001 |
| 0 after release | 0/8 | 0.056 |

With one free slot the batch took over three times as long before any timeout appeared. Record checkout wait times alongside timeouts. Budget connections across all instances and database pools before raising pool sizes. This measures client-side protection only. Cloud SQL server quotas and network latency are outside scope.

[Raw probe group results](results.json)
