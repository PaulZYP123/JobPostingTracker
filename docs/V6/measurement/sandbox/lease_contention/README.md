# Can two workers own the same company?

[Race test](../distributed.py) · [Winners per round](results.json)

Eight threads start together at a barrier and claim the same company with different run IDs. The winning lease stays active until all claim attempts return. Each round uses a fresh company. A round passes only when exactly one claim succeeds and its completion commits.

All 100 rounds produced a single winner. Of 800 attempts, 700 were correctly declined. These are overlapping claims on a single PostgreSQL instance. This experiment does not cover a database failover or network partition.
