# How much extra work do retries create?

[Retry test](../distributed.py) · [Attempt counts](results.json)

Amplification equals total attempts divided by original tasks. The V6 in-memory dispatcher accepts 10,000 tasks per scenario and allows three attempts each. Deterministic, disjoint groups fail once or on every attempt.

| Fail once | Fail permanently | Attempts | Completed | Dead letters | Amplification |
|---:|---:|---:|---:|---:|---:|
| 0% | 0% | 10,000 | 10,000 | 0 | 1.00× |
| 20% | 0% | 12,000 | 10,000 | 0 | 1.20× |
| 20% | 5% | 13,000 | 9,500 | 500 | 1.30× |

In the mixed case, the 500 permanent failures consumed 1,500 attempts without completing. Classifying permanent errors early could save 1,000 retries if classification is reliable. The dispatcher models retry counts and dead letters locally. No cloud retry delay, billing or delivery guarantee is measured.
