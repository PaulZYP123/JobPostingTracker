# Duplicate alert rate

Each test_delivery case runs the V6 notification service with a fresh test database state, one logical digest and ten retries. Count accepted messages beyond the first for each digest, divided by all confirmed acceptances. The file provider reports whether it suppressed a repeat. File counts independently check those receipts.

| Case | Provider calls | Confirmed messages | Duplicate rate |
|---|---|---|---|
| [Normal](normal.json) | 1 | 1 | 0% |
| [Crash after acceptance before recording](receipt.json) | 2 | 1 | 0% |
| [Interrupted mock SMTP](ambiguous.json) | 1 | Unknown | Undefined |

The file provider suppressed a second send using the stable digest ID. All ten retries after an ambiguous SMTP interruption skipped sending. This can prevent duplicates but may leave an undelivered alert. Monitor ambiguous outcomes separately and reconcile receipts before replaying. Two confirmed messages cannot establish a production reliability bound. No email left the sandbox.
